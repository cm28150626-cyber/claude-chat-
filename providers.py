"""AI 供應商：Claude 與 Grok 共用同一套樓層資料、對話紀錄與容量管家額度。

環境變數：
  ANTHROPIC_API_KEY  Claude 金鑰
  CLAUDE_MODEL       預設 claude-haiku-5-5
  XAI_API_KEY        Grok（xAI）金鑰；沒設就不啟用 Grok
  GROK_MODEL         預設 grok-3-mini
  GROK_PRICE_IN / GROK_PRICE_OUT  Grok 每百萬 token 美元單價，
                     預設 3 / 15（刻意偏高估，寧可早擋；請依 xAI 官網實價調整）
  XAI_BASE_URL       預設 https://api.x.ai/v1
  DEFAULT_PROVIDER   claude 或 grok，預設 claude
"""
import json
import os
import urllib.error
import urllib.request
from types import SimpleNamespace

import anthropic

CLAUDE_MODEL = os.environ.get('CLAUDE_MODEL', 'claude-haiku-5-5')
GROK_MODEL = os.environ.get('GROK_MODEL', 'grok-3-mini')
XAI_BASE_URL = os.environ.get('XAI_BASE_URL', 'https://api.x.ai/v1').rstrip('/')

# Claude 省錢參數：只對確定接受的模型送，避免 400
CLAUDE_ECONOMY = {
    'claude-haiku-5-5': {'thinking': {'type': 'disabled'}, 'output_config': {'effort': 'low'}},
    'claude-sonnet-5-5': {'output_config': {'effort': 'low'}},
    'claude-opus-5-5': {'output_config': {'effort': 'low'}},
    'claude-sonnet-4-6': {'output_config': {'effort': 'low'}},
}


class ProviderError(Exception):
    """呼叫失敗。billed=False 代表確定沒送達、不計費。"""

    def __init__(self, msg, billed=False):
        super().__init__(msg)
        self.billed = billed


class Reply(SimpleNamespace):
    """統一格式：text、usage（input_tokens/output_tokens/cache_*）、truncated、model。"""


_claude = None


def _claude_client():
    global _claude
    if _claude is None:
        _claude = anthropic.Anthropic(api_key=os.environ.get('ANTHROPIC_API_KEY'))
    return _claude


def call_claude(system, messages, max_tokens):
    try:
        r = _claude_client().messages.create(
            model=CLAUDE_MODEL, max_tokens=max_tokens, system=system, messages=messages,
            **CLAUDE_ECONOMY.get(CLAUDE_MODEL, {}),
        )
    except anthropic.APIConnectionError as e:
        raise ProviderError(f'Claude 連線失敗：{e}') from e
    except anthropic.APIStatusError as e:
        raise ProviderError(f'Claude 錯誤（{e.status_code}）：{e.message}') from e
    text = ''.join(b.text for b in r.content if getattr(b, 'type', '') == 'text')
    return Reply(text=text, usage=r.usage, truncated=r.stop_reason == 'max_tokens', model=CLAUDE_MODEL)


def call_grok(system, messages, max_tokens):
    key = os.environ.get('XAI_API_KEY')
    if not key:
        raise ProviderError('未設定 XAI_API_KEY，Grok 未啟用')
    body = json.dumps({
        'model': GROK_MODEL,
        'max_tokens': max_tokens,
        'messages': [{'role': 'system', 'content': system}] + messages,
    }).encode('utf-8')
    req = urllib.request.Request(
        XAI_BASE_URL + '/chat/completions', data=body, method='POST',
        headers={'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'},
    )
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            data = json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        detail = e.read().decode('utf-8', 'replace')[:300]
        raise ProviderError(f'Grok 錯誤（{e.code}）：{detail}') from e
    except (urllib.error.URLError, TimeoutError) as e:
        raise ProviderError(f'Grok 連線失敗：{e}') from e
    try:
        choice = data['choices'][0]
        text = choice['message'].get('content') or ''
        u = data.get('usage') or {}
    except (KeyError, IndexError, TypeError) as e:
        raise ProviderError('Grok 回傳格式無法解析', billed=True) from e
    out = u.get('completion_tokens', 0) or 0
    # 推理 token 是否已含在 completion_tokens 內未確定，一律加計（寧可高估）
    out += ((u.get('completion_tokens_details') or {}).get('reasoning_tokens') or 0)
    usage = SimpleNamespace(input_tokens=u.get('prompt_tokens', 0) or 0, output_tokens=out,
                            cache_creation_input_tokens=0, cache_read_input_tokens=0)
    return Reply(text=text, usage=usage, truncated=choice.get('finish_reason') == 'length', model=GROK_MODEL)


PROVIDERS = {
    'claude': {'label': 'Claude', 'model': lambda: CLAUDE_MODEL, 'call': call_claude,
               'enabled': lambda: True},
    'grok': {'label': 'Grok', 'model': lambda: GROK_MODEL, 'call': call_grok,
             'enabled': lambda: bool(os.environ.get('XAI_API_KEY'))},
}


def available():
    return [k for k, p in PROVIDERS.items() if p['enabled']()]


def default_provider():
    d = os.environ.get('DEFAULT_PROVIDER', 'claude')
    return d if d in available() else 'claude'
