"""容量管家：Claude 與 Grok 共用同一份額度，管控 AI 用量，超過上限立即擋下，不送出就不花錢。

所有上限都可用環境變數調整（單位 USD）：
  DAILY_BUDGET_USD    每日上限，預設 0.10
  MONTHLY_BUDGET_USD  每月上限，預設 2.00
  DAILY_CALL_LIMIT    每日呼叫次數上限，預設 150
  PER_MINUTE_LIMIT    每分鐘呼叫次數上限，預設 6
  MAX_OUTPUT_TOKENS   每次回覆字數上限（token），預設 800
  MAX_HISTORY         每次只帶最近幾則對話，預設 10
  MAX_INPUT_CHARS     單則訊息字數上限，預設 1500
  ADMIN_PIN           設定後，暫停／恢復／改上限都要輸入此密碼
"""
import json
import math
import os
import threading
import time
from datetime import datetime, timezone, timedelta

TW = timezone(timedelta(hours=8))

# 每百萬 token 美元單價（Anthropic 官方 2026-11 價目）：(輸入, 輸出)
PRICES = {
    'claude-haiku-5-5': (0.10, 0.50),
    'claude-haiku-4-5': (1.00, 5.00),
    'claude-sonnet-5-5': (2.00, 10.00),
    'claude-sonnet-5': (2.00, 10.00),
    'claude-sonnet-4-6': (3.00, 15.00),
    'claude-opus-5-5': (4.00, 20.00),
    'claude-opus-5': (5.00, 25.00),
}
UNKNOWN_PRICE = (10.00, 50.00)  # 不認得的模型一律用高價估，寧可早擋


def _grok_price():
    return (_env_float('GROK_PRICE_IN', 3.00), _env_float('GROK_PRICE_OUT', 15.00))

def _env_float(k, d):
    try:
        return float(os.environ.get(k, d))
    except ValueError:
        return d


def _env_int(k, d):
    try:
        return int(os.environ.get(k, d))
    except ValueError:
        return d


class Blocked(Exception):
    """被容量管家擋下（未呼叫 API，未花錢）。"""


class Guard:
    def __init__(self, data_dir, model):
        self.file = os.path.join(data_dir, 'usage.json')
        self.data_dir = data_dir
        self.model = model
        self.lock = threading.Lock()
        self.recent = []          # 最近 60 秒的呼叫時間
        self.reserved = 0.0       # 進行中呼叫的預留金額
        self.max_output = _env_int('MAX_OUTPUT_TOKENS', 800)
        self.max_history = _env_int('MAX_HISTORY', 10)
        self.max_chars = _env_int('MAX_INPUT_CHARS', 1500)
        self.per_minute = _env_int('PER_MINUTE_LIMIT', 6)
        self.pin = os.environ.get('ADMIN_PIN', '')
        self.on_save = None       # 存檔後通知（GitHub 備份用）

    # ---------- 儲存 ----------
    def _load(self):
        try:
            with open(self.file, encoding='utf-8') as fh:
                d = json.load(fh)
        except (OSError, ValueError):
            d = {}
        d.setdefault('days', {})
        d.setdefault('months', {})
        d.setdefault('paused', False)
        d.setdefault('limits', {})
        return d

    def _save(self, d):
        os.makedirs(self.data_dir, exist_ok=True)
        # 只留最近 62 天、24 個月，檔案不會無限長大
        for key, keep in (('days', 62), ('months', 24)):
            for k in sorted(d[key])[:-keep]:
                del d[key][k]
        tmp = self.file + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(d, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, self.file)
        if self.on_save:
            self.on_save(self.file)

    def limits(self, d=None):
        d = d or self._load()
        lim = {
            'daily_usd': _env_float('DAILY_BUDGET_USD', 0.10),
            'monthly_usd': _env_float('MONTHLY_BUDGET_USD', 2.00),
            'daily_calls': _env_int('DAILY_CALL_LIMIT', 150),
        }
        lim.update({k: v for k, v in d['limits'].items() if k in lim})  # 後台調整值優先
        return lim

    # ---------- 計價 ----------
    def price(self, model=None):
        model = model or self.model
        if model.startswith('grok'):
            return _grok_price()
        return PRICES.get(model, UNKNOWN_PRICE)

    def cost(self, usage, model=None):
        pin, pout = self.price(model)
        inp = getattr(usage, 'input_tokens', 0) or 0
        out = getattr(usage, 'output_tokens', 0) or 0
        cw = getattr(usage, 'cache_creation_input_tokens', 0) or 0
        cr = getattr(usage, 'cache_read_input_tokens', 0) or 0
        return (inp * pin + cw * pin * 1.25 + cr * pin * 0.1 + out * pout) / 1e6, inp + cw + cr, out

    def estimate(self, system, messages, model=None):
        """最壞情況估價：中文約 1 字 1 token，再乘 1.3 保守係數；輸出以上限計。"""
        chars = len(system) + sum(len(str(m.get('content', ''))) for m in messages)
        pin, pout = self.price(model)
        return (math.ceil(chars * 1.3) * pin + self.max_output * pout) / 1e6

    # ---------- 對話瘦身 ----------
    def trim(self, messages):
        msgs = [{'role': m['role'], 'content': m['content']} for m in messages
                if isinstance(m, dict) and m.get('role') in ('user', 'assistant') and isinstance(m.get('content'), str)]
        msgs = msgs[-self.max_history:]
        while msgs and msgs[0]['role'] != 'user':
            msgs.pop(0)
        if not msgs or msgs[-1]['role'] != 'user':
            raise Blocked('對話格式不正確，請重新整理頁面')
        if len(msgs[-1]['content']) > self.max_chars:
            raise Blocked(f'單則訊息超過 {self.max_chars} 字，請精簡後再送（容量管家限制）')
        return msgs

    # ---------- 送出前檢查 ----------
    def check(self, system, messages, model=None):
        """通過則回傳 (預留金額, 精簡後訊息)；不通過丟 Blocked，完全不呼叫 API。"""
        msgs = self.trim(messages)
        est = self.estimate(system, msgs, model)
        now = datetime.now(TW)
        with self.lock:
            d = self._load()
            lim = self.limits(d)
            if d['paused']:
                raise Blocked('容量管家已暫停所有 AI 對話（老闆手動暫停）。到「💰 容量」頁按恢復即可。')
            day = d['days'].get(now.strftime('%Y-%m-%d'), {})
            mon = d['months'].get(now.strftime('%Y-%m'), {})
            t = time.time()
            self.recent = [x for x in self.recent if t - x < 60]
            if len(self.recent) >= self.per_minute:
                raise Blocked(f'每分鐘最多 {self.per_minute} 則，請稍候再問（防止連續洗額度）')
            if day.get('calls', 0) >= lim['daily_calls']:
                raise Blocked(f'今日已達 {lim["daily_calls"]} 次上限，明天自動恢復')
            if day.get('usd', 0) + self.reserved + est > lim['daily_usd']:
                raise Blocked(f'今日額度將超過 US${lim["daily_usd"]:g} 上限，已擋下未送出，明天自動恢復')
            if mon.get('usd', 0) + self.reserved + est > lim['monthly_usd']:
                raise Blocked(f'本月額度將超過 US${lim["monthly_usd"]:g} 上限，已擋下未送出，下個月自動恢復')
            self.recent.append(t)
            self.reserved += est
        return est, msgs

    def record(self, reserved, floor_id, usage, model=None, provider='claude'):
        """呼叫完成後記實際花費；usage 為 None 代表呼叫失敗（未計費）。"""
        now = datetime.now(TW)
        with self.lock:
            self.reserved = max(0.0, self.reserved - reserved)
            if usage is None:
                return 0.0
            usd, tin, tout = self.cost(usage, model)
            d = self._load()
            for bucket in (d['days'].setdefault(now.strftime('%Y-%m-%d'), {}),
                           d['months'].setdefault(now.strftime('%Y-%m'), {})):
                bucket['usd'] = round(bucket.get('usd', 0) + usd, 6)
                bucket['calls'] = bucket.get('calls', 0) + 1
                bucket['in'] = bucket.get('in', 0) + tin
                bucket['out'] = bucket.get('out', 0) + tout
                fl = bucket.setdefault('floors', {})
                fl[floor_id] = round(fl.get(floor_id, 0) + usd, 6)
                pv = bucket.setdefault('providers', {}).setdefault(provider, {'usd': 0, 'calls': 0})
                pv['usd'] = round(pv['usd'] + usd, 6)
                pv['calls'] += 1
            self._save(d)
            return usd

    # ---------- 後台 ----------
    def status(self, extra_files=(), models=None):
        now = datetime.now(TW)
        d = self._load()
        lim = self.limits(d)
        day = d['days'].get(now.strftime('%Y-%m-%d'), {})
        mon = d['months'].get(now.strftime('%Y-%m'), {})
        files = {}
        for p in (self.file, *extra_files):
            try:
                files[os.path.basename(p)] = os.path.getsize(p)
            except OSError:
                files[os.path.basename(p)] = 0
        return {
            'model': self.model, 'price': self.price(), 'paused': d['paused'],
            'models': {k: {'model': m, 'price': self.price(m)} for k, m in (models or {}).items()},
            'limits': lim, 'per_minute': self.per_minute, 'max_output': self.max_output,
            'max_history': self.max_history, 'max_chars': self.max_chars,
            'today': day, 'month': mon,
            'history': [{'date': k, **{x: v.get(x, 0) for x in ('usd', 'calls')}} for k, v in sorted(d['days'].items())[-14:]],
            'files': files, 'pin_required': bool(self.pin),
        }

    def admin(self, body):
        if self.pin and str(body.get('pin', '')) != self.pin:
            raise PermissionError('密碼錯誤')
        with self.lock:
            d = self._load()
            if 'paused' in body:
                d['paused'] = bool(body['paused'])
            for k in ('daily_usd', 'monthly_usd', 'daily_calls'):
                if body.get(k) not in (None, ''):
                    v = float(body[k])
                    if v < 0:
                        raise ValueError('上限不可為負數')
                    d['limits'][k] = int(v) if k == 'daily_calls' else v
            self._save(d)
