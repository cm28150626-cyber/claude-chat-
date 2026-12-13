from flask import Flask, request, jsonify
import anthropic
import json
import os
import re
import threading
from datetime import datetime, timezone, timedelta

from floors import FLOORS, FLOOR_MAP, BOSS_ID, floor_system_prompt, boss_system_prompt
from guard import Guard, Blocked

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get('DATA_DIR', os.path.join(BASE_DIR, 'data'))
LOG_FILE = os.path.join(DATA_DIR, 'floor_logs.json')
MODEL = os.environ.get('CLAUDE_MODEL', 'claude-haiku-5-5')  # 最便宜的現行模型
MAX_LOG_PER_FLOOR = int(os.environ.get('MAX_LOG_PER_FLOOR', 300))
TW = timezone(timedelta(hours=8))

app = Flask(__name__, static_folder=os.path.join(BASE_DIR, 'static'))
_client = None
_lock = threading.Lock()
guard = Guard(DATA_DIR, MODEL)
LOG_RE = re.compile(r'^\s*<<LOG\s*(\{.*?\})\s*>>\s*$', re.M)
STATUSES = {'進行中', '完成', '異常', '待辦'}


def client():
    global _client
    if _client is None:
        _client = anthropic.Anthropic(api_key=os.environ.get('ANTHROPIC_API_KEY'))
    return _client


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
    try:
        reserved, messages = guard.check(system, messages)
    except Blocked as b:
        return jsonify({'error': str(b), 'blocked': True, 'usage': guard.status()}), 429
    try:
        response = client().messages.create(
            model=MODEL, max_tokens=guard.max_output, system=system, messages=messages,
            **guard.kwargs(),
        )
    except Exception as e:
        guard.record(reserved, floor_id, None)
        return jsonify({'error': str(e)}), 500
    cost = guard.record(reserved, floor_id, response.usage)
    text = ''.join(b.text for b in response.content if getattr(b, 'type', '') == 'text')
    if response.stop_reason == 'max_tokens':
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
    return jsonify({'reply': reply, 'logged': logged, 'cost': cost,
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
    return jsonify(guard.status(extra_files=(LOG_FILE,)))


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port)
