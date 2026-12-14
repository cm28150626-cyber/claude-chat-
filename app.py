from flask import Flask, request, jsonify
import json
import os
import re
import threading
from datetime import datetime, timezone, timedelta

from floors import FLOORS, FLOOR_MAP, BOSS_ID, BRIDGE_PROTOCOL, floor_system_prompt, boss_system_prompt
from guard import Guard, Blocked
import providers
from providers import PROVIDERS, ProviderError
from store import GitHubStore

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get('DATA_DIR', os.path.join(BASE_DIR, 'data'))
LOG_FILE = os.path.join(DATA_DIR, 'floor_logs.json')
MODEL = providers.CLAUDE_MODEL
MAX_LOG_PER_FLOOR = int(os.environ.get('MAX_LOG_PER_FLOOR', 300))
TW = timezone(timedelta(hours=8))

app = Flask(__name__, static_folder=os.path.join(BASE_DIR, 'static'))
_lock = threading.Lock()
store = GitHubStore(DATA_DIR, ['floor_logs.json', 'usage.json']).start()  # 先從 GitHub 還原資料
guard = Guard(DATA_DIR, MODEL)
guard.on_save = store.mark
LOG_RE = re.compile(r'^\s*<<LOG\s*(\{.*?\})\s*>>\s*$', re.M)
ANY_LOG_RE = re.compile(r'<<\s*LOG\s*(\{.*?\})\s*>>')
STATUSES = {'進行中', '完成', '異常', '待辦'}


def load_logs():
    if not os.path.exists(LOG_FILE):
        return {}
    try:
        with open(LOG_FILE, encoding='utf-8') as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_logs(logs):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = LOG_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as fh:
        json.dump(logs, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, LOG_FILE)
    store.mark(LOG_FILE)


def clean_entry(raw, source):
    item = str(raw.get('item') or '').strip()[:60]
    if not item:
        return None
    prog = raw.get('progress')
    try:
        prog = None if prog in (None, '', 'null') else max(0, min(100, int(float(prog))))
    except (TypeError, ValueError):
        prog = None
    status = raw.get('status') if raw.get('status') in STATUSES else '進行中'
    return {
        'time': datetime.now(TW).strftime('%Y-%m-%d %H:%M'),
        'item': item,
        'progress': prog,
        'status': status,
        'note': str(raw.get('note') or '').strip()[:300],
        'source': source,
    }


def add_entry(floor_id, entry):
    with _lock:
        logs = load_logs()
        fl = logs.setdefault(floor_id, [])
        fl.append(entry)
        del fl[:-MAX_LOG_PER_FLOOR]  # 每層只留最新 N 筆，控制容量
        save_logs(logs)


@app.route('/')
def index():
    return app.send_static_file('index.html')


@app.route('/healthz')
def healthz():
    # Render 健康檢查：不呼叫 AI、不花錢
    return jsonify({'ok': True, 'data_dir_writable': os.access(DATA_DIR, os.W_OK) or not os.path.exists(DATA_DIR)})


@app.route('/floors')
def floors():
    logs = load_logs()
    out = []
    for f in FLOORS:
        fl = logs.get(f['id'], [])
        last = fl[-1] if fl else None
        out.append({
            'id': f['id'], 'name': f['name'], 'label': f['label'],
            'last': last, 'count': len(fl),
            'issues': sum(1 for e in fl if e.get('status') == '異常'),
        })
    return jsonify({'floors': out})


@app.route('/floors/<floor_id>/log', methods=['GET', 'POST'])
def floor_log(floor_id):
    if floor_id not in FLOOR_MAP:
        return jsonify({'error': '查無此樓層'}), 404
    if request.method == 'POST':
        entry = clean_entry(request.json or {}, 'manual')
        if not entry:
            return jsonify({'error': '請填寫工項'}), 400
        add_entry(floor_id, entry)
    return jsonify({'log': load_logs().get(floor_id, [])})


@app.route('/floors/<floor_id>/log/<int:idx>', methods=['DELETE'])
def delete_log(floor_id, idx):
    with _lock:
        logs = load_logs()
        fl = logs.get(floor_id, [])
        if not 0 <= idx < len(fl):
            return jsonify({'error': '查無此筆'}), 404
        fl.pop(idx)
        save_logs(logs)
    return jsonify({'log': fl})


@app.route('/chat', methods=['POST'])
def chat():
    data = request.json or {}
    messages = data.get('messages', [])
    floor_id = data.get('floor') or BOSS_ID
    logs = load_logs()
    if floor_id == BOSS_ID:
        system = boss_system_prompt(logs)
    elif floor_id in FLOOR_MAP:
        system = floor_system_prompt(floor_id, logs.get(floor_id, []))
    else:
        return jsonify({'error': '查無此樓層'}), 404
    want = data.get('provider') or providers.default_provider()
    if want not in providers.available():
        return jsonify({'error': f'{want} 未啟用（未設定金鑰）'}), 400
    # 先用選定的 AI，連線失敗再換另一個（同一份額度，每次都重新檢查）
    order = [want] + [p for p in providers.available() if p != want]
    errors, rep, used = [], None, None
    for pid in order:
        model = PROVIDERS[pid]['model']()
        try:
            reserved, msgs = guard.check(system, messages, model)
        except Blocked as b:
            return jsonify({'error': str(b), 'blocked': True, 'usage': guard.status()}), 429
        try:
            rep = PROVIDERS[pid]['call'](system, msgs, guard.max_output)
        except ProviderError as e:
            guard.record(reserved, floor_id, None)
            errors.append(str(e))
            continue
        used = pid
        cost = guard.record(reserved, floor_id, rep.usage, model, pid)
        break
    if rep is None:
        return jsonify({'error': '；'.join(errors)}), 502
    text = rep.text
    if rep.truncated:
        text += '\n\n（回覆已達字數上限截斷，以節省額度）'

    logged = []
    if floor_id != BOSS_ID:
        for m in LOG_RE.finditer(text):
            try:
                entry = clean_entry(json.loads(m.group(1)), 'bot')
            except ValueError:
                entry = None
            if entry:
                add_entry(floor_id, entry)
                logged.append(entry)
    reply = LOG_RE.sub('', text).strip()
    st = guard.status()
    return jsonify({'reply': reply, 'logged': logged, 'cost': cost, 'provider': used,
                    'fallback': errors[0] if errors else None,
                    'usage': {'today': st['today'].get('usd', 0), 'daily': st['limits']['daily_usd']}})


@app.route('/usage', methods=['GET', 'POST'])
def usage():
    if request.method == 'POST':
        try:
            guard.admin(request.json or {})
        except PermissionError as e:
            return jsonify({'error': str(e)}), 403
        except (TypeError, ValueError) as e:
            return jsonify({'error': f'數值錯誤：{e}'}), 400
    st = guard.status(extra_files=(LOG_FILE,), models={k: PROVIDERS[k]['model']() for k in PROVIDERS})
    st['providers'] = {k: {'label': PROVIDERS[k]['label'], 'enabled': k in providers.available()} for k in PROVIDERS}
    st['default_provider'] = providers.default_provider()
    st['backup'] = store.status()
    return jsonify(st)


@app.route('/export')
def export():
    """匯出樓層資料與日誌（Markdown），可貼到 Grok／任何 AI 對話使用。不呼叫 AI、不花錢。"""
    from floors import COMMON, PROJECT
    want = request.args.get('floor')
    logs = load_logs()
    targets = [FLOOR_MAP[want]] if want in FLOOR_MAP else FLOORS
    out = [f'# {PROJECT}', '', f'匯出時間：{datetime.now(TW).strftime("%Y-%m-%d %H:%M")}', '', COMMON]
    for f in targets:
        out += ['', f'## {f["name"]}（{f["label"]}）', f['info'].strip(), '', '| 時間 | 工項 | 進度 | 狀態 | 說明 |', '|---|---|---|---|---|']
        fl = logs.get(f['id'], [])[-50:]
        if not fl:
            out.append('| - | 尚無日誌 | | | |')
        for e in fl:
            p = f"{e['progress']}%" if e.get('progress') is not None else '-'
            out.append(f"| {e['time']} | {e['item']} | {p} | {e['status']} | {e.get('note', '')} |")
    out += ['', '---', BRIDGE_PROTOCOL]
    return app.response_class('\n'.join(out), mimetype='text/markdown; charset=utf-8')


@app.route('/bridge')
def bridge():
    """互通公式本身（純文字），可直接貼給 Grok。"""
    return app.response_class(BRIDGE_PROTOCOL, mimetype='text/plain; charset=utf-8')


def norm_floor(v, default=None):
    s = str(v or '').strip().upper().replace('樓', 'F').replace(' ', '')
    if s in ('筏基', '基礎', 'FS', 'FSF'):
        return 'FS' if 'FS' in FLOOR_MAP else default
    if re.fullmatch(r'\d+', s):
        s += 'F'
    m = re.fullmatch(r'([BR])(\d)F?', s) or re.fullmatch(r'([BR])F(\d)', s)
    if m:
        s = m.group(1) + m.group(2)
    return s if s in FLOOR_MAP else default


@app.route('/import', methods=['POST'])
def import_text():
    """把 Grok（或任何 AI）的回覆貼回來：擷取 <<LOG ...>> 行寫入日誌。不呼叫 AI、不花錢。"""
    body = request.json or {}
    text = str(body.get('text') or '')[:20000]
    default = norm_floor(body.get('floor'))
    added, skipped = [], []
    for m in ANY_LOG_RE.finditer(text):
        try:
            raw = json.loads(m.group(1))
        except ValueError:
            skipped.append('JSON 格式錯誤：' + m.group(1)[:40])
            continue
        fid = norm_floor(raw['floor']) if raw.get('floor') else default  # 有寫樓層但不存在 → 略過
        entry = clean_entry(raw, 'grok') if fid else None
        if not entry:
            skipped.append(('樓層不明：' if not fid else '缺工項：') + m.group(1)[:40])
            continue
        add_entry(fid, entry)
        added.append({'floor': fid, **entry})
    return jsonify({'added': added, 'skipped': skipped})


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port)
