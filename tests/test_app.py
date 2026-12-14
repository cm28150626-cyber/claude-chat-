"""自動測試：全部用假的 AI 與假的 GitHub，不連網、不花錢。執行：pytest -q"""
import base64
import json
import os
import shutil
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
DATA = tempfile.mkdtemp(prefix='suqing-test-')


# ---------- 假 xAI（Grok）伺服器 ----------
class FakeXAI(BaseHTTPRequestHandler):
    last = {}

    def do_POST(self):
        FakeXAI.last = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        out = json.dumps({'choices': [{'message': {'content': 'Grok收到\n<<LOG {"item":"梯廳地磚","progress":30,"status":"進行中","note":""}>>'},
                                       'finish_reason': 'stop'}],
                          'usage': {'prompt_tokens': 1000, 'completion_tokens': 200}}).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


def _serve(handler):
    srv = HTTPServer(('127.0.0.1', 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


XAI = _serve(FakeXAI)
os.environ.update(DATA_DIR=DATA, XAI_API_KEY='xai-test', XAI_BASE_URL=f'http://127.0.0.1:{XAI.server_port}/v1',
                  DAILY_BUDGET_USD='5', MONTHLY_BUDGET_USD='50', PER_MINUTE_LIMIT='1000', ADMIN_PIN='1234')
os.environ.pop('GITHUB_DATA_REPO', None)

import anthropic  # noqa: E402
import app as A  # noqa: E402
import providers as P  # noqa: E402
from guard import Guard, Blocked  # noqa: E402


class _U:
    input_tokens, output_tokens = 1000, 200
    cache_creation_input_tokens = cache_read_input_tokens = 0


class FakeClaude:
    fail = False
    text = '收到。\n<<LOG {"item":"A戶主浴廁壁磚","progress":60,"status":"進行中","note":"C戶待貼"}>>'
    last = {}

    class messages:
        @staticmethod
        def create(**kw):
            FakeClaude.last = kw
            if FakeClaude.fail:
                raise anthropic.APIConnectionError(request=None)
            return type('R', (), {'content': [type('B', (), {'type': 'text', 'text': FakeClaude.text})()],
                                  'usage': _U(), 'stop_reason': 'end_turn'})()


P._claude = FakeClaude


@pytest.fixture(autouse=True)
def clean():
    shutil.rmtree(DATA, ignore_errors=True)
    os.makedirs(DATA)
    FakeClaude.fail = False
    A.guard.recent = []
    A.guard.reserved = 0.0
    yield


@pytest.fixture
def c():
    return A.app.test_client()


def ask(c, text, floor='5F', provider='claude', hist=None):
    msgs = (hist or []) + [{'role': 'user', 'content': text}]
    return c.post('/chat', json={'floor': floor, 'provider': provider, 'messages': msgs})


# ---------- 樓層 bot ----------
def test_floors_listed(c):
    ids = [f['id'] for f in c.get('/floors').get_json()['floors']]
    assert ids[:3] == ['FS', 'B3', 'B2'] and '12F' in ids and ids[-1] == 'R3' and len(ids) == 19


def test_floor_bot_autologs_and_hides_tag(c):
    r = ask(c, '5F A戶主浴壁磚貼6成').get_json()
    assert '<<LOG' not in r['reply'] and r['logged'][0]['progress'] == 60
    assert '5F 樓層管家' in FakeClaude.last['system']
    assert c.get('/floors/5F/log').get_json()['log'][0]['item'] == 'A戶主浴廁壁磚'


def test_boss_sees_all_floors(c):
    ask(c, '回報')
    ask(c, '全棟狀況', floor='ALL')
    assert '全棟總管' in FakeClaude.last['system'] and '5F：最新' in FakeClaude.last['system']


def test_manual_log_and_delete(c):
    c.post('/floors/3F/log', json={'item': '防水試水', 'status': '異常', 'note': '滲水'})
    f = {x['id']: x for x in c.get('/floors').get_json()['floors']}
    assert f['3F']['issues'] == 1
    assert c.delete('/floors/3F/log/0').status_code == 200
    assert c.get('/floors/XX/log').status_code == 404


# ---------- 容量管家 ----------
def test_history_trimmed_and_sanitized(c):
    hist = [{'role': 'user', 'content': 'a'}, {'role': 'assistant', 'content': 'b', 'by': 'grok'}] * 20
    ask(c, 'q', hist=hist)
    msgs = FakeClaude.last['messages']
    assert len(msgs) <= A.guard.max_history and msgs[0]['role'] == 'user'
    assert all(set(m) == {'role', 'content'} for m in msgs)


def test_budget_blocks_without_calling_api(c):
    c.post('/usage', json={'pin': '1234', 'daily_usd': '0.0005'})
    FakeClaude.last = {}
    r = ask(c, 'hi')
    assert r.status_code == 429 and r.get_json()['blocked'] and FakeClaude.last == {}


def test_pause_requires_pin(c):
    assert c.post('/usage', json={'paused': True, 'pin': 'x'}).status_code == 403
    c.post('/usage', json={'paused': True, 'pin': '1234'})
    assert ask(c, 'hi').status_code == 429
    c.post('/usage', json={'paused': False, 'pin': '1234'})
    assert ask(c, 'hi').status_code == 200


def test_long_message_blocked(c):
    assert ask(c, 'x' * 5000).status_code == 429


def test_per_minute_limit():
    g = Guard(DATA, 'claude-haiku-5-5')
    g.per_minute = 2
    for _ in range(2):
        g.check('', [{'role': 'user', 'content': 'a'}])
    with pytest.raises(Blocked):
        g.check('', [{'role': 'user', 'content': 'a'}])


def test_economy_params_for_haiku(c):
    ask(c, 'hi')
    assert FakeClaude.last['thinking'] == {'type': 'disabled'} and FakeClaude.last['max_tokens'] == A.guard.max_output


# ---------- Grok 共用 ----------
def test_grok_shares_data_and_budget(c):
    r = ask(c, '梯廳地磚三成', provider='grok').get_json()
    assert r['provider'] == 'grok' and r['logged'][0]['item'] == '梯廳地磚'
    assert '5F 樓層管家' in FakeXAI.last['messages'][0]['content']
    u = c.get('/usage').get_json()
    assert u['month']['providers']['grok']['calls'] == 1 and u['today']['usd'] > 0


def test_fallback_to_grok_when_claude_down(c):
    FakeClaude.fail = True
    r = ask(c, 'hi').get_json()
    assert r['provider'] == 'grok' and r['fallback']


# ---------- 互通公式 ----------
def test_bridge_and_import(c):
    assert '互通公式' in c.get('/bridge').get_data(as_text=True)
    assert '互通公式' in c.get('/export?floor=5F').get_data(as_text=True)
    text = ('```\n<<LOG {"floor":"5樓","item":"梯廳地磚","progress":30,"status":"進行中","note":""}>>\n```\n'
            '<<LOG {"floor":"b2","item":"集水井","status":"異常"}>>\n'
            '<<LOG {"item":"用預設樓層","status":"待辦"}>>\n'
            '<<LOG {"floor":"99F","item":"錯樓層"}>>\n<<LOG {bad}>>')
    r = c.post('/import', json={'text': text, 'floor': '7F'}).get_json()
    assert [(e['floor'], e['source']) for e in r['added']] == [('5F', 'grok'), ('B2', 'grok'), ('7F', 'grok')]
    assert len(r['skipped']) == 2
    r = c.post('/import', json={'text': '<<LOG {"floor":"筏基","item":"FG綁筋"}>><<LOG {"floor":"B3F","item":"集水井"}>>'}).get_json()
    assert [e['floor'] for e in r['added']] == ['FS', 'B3']


def test_healthz(c):
    assert c.get('/healthz').get_json()['ok']


# ---------- GitHub 備份 ----------
class FakeGitHub(BaseHTTPRequestHandler):
    files, private, puts = {}, True, 0

    def _send(self, code, obj):
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps(obj).encode())

    def do_GET(self):
        path = self.path.split('?')[0]
        if path.endswith('/repos/o/data'):
            return self._send(200, {'private': FakeGitHub.private})
        name = path.rsplit('/', 1)[-1]
        if name in FakeGitHub.files:
            return self._send(200, {'sha': 's1', 'content': base64.b64encode(FakeGitHub.files[name]).decode()})
        self._send(404, {})

    def do_PUT(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        FakeGitHub.files[self.path.rsplit('/', 1)[-1]] = base64.b64decode(body['content'])
        FakeGitHub.puts += 1
        self._send(200, {'content': {'sha': 's2'}})

    def log_message(self, *a):
        pass


def _store(monkeypatch):
    from store import GitHubStore
    srv = _serve(FakeGitHub)
    monkeypatch.setenv('GITHUB_DATA_REPO', 'o/data')
    monkeypatch.setenv('GITHUB_TOKEN', 't')
    monkeypatch.setenv('GITHUB_API_URL', f'http://127.0.0.1:{srv.server_port}')
    return GitHubStore(DATA, ['floor_logs.json'])


def test_github_restore_and_upload(monkeypatch):
    FakeGitHub.files, FakeGitHub.private, FakeGitHub.puts = {'floor_logs.json': b'{"5F": []}'}, True, 0
    s = _store(monkeypatch).start()
    assert s.state == 'ok'
    with open(os.path.join(DATA, 'floor_logs.json'), encoding='utf-8') as fh:
        assert fh.read() == '{"5F": []}'                     # 新容器從 GitHub 還原
    with open(os.path.join(DATA, 'floor_logs.json'), 'w', encoding='utf-8') as fh:
        fh.write('{"6F": []}')
    s.mark(os.path.join(DATA, 'floor_logs.json'))
    s.flush()
    assert FakeGitHub.puts == 1 and FakeGitHub.files['floor_logs.json'] == b'{"6F": []}'


def test_github_refuses_public_repo(monkeypatch):
    FakeGitHub.files, FakeGitHub.private, FakeGitHub.puts = {}, False, 0
    s = _store(monkeypatch).start()
    assert s.state == 'error' and '公開' in s.error
    s.mark(os.path.join(DATA, 'floor_logs.json'))
    s.flush()
    assert FakeGitHub.puts == 0
