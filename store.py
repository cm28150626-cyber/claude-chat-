"""把日誌與用量資料存到 GitHub「私人」repo：免費、永久、有版本紀錄，取代 Render 付費 Disk。

環境變數：
  GITHUB_DATA_REPO    存資料的 repo，例如 yourname/suqing-data（必須是 private）
  GITHUB_TOKEN        Fine-grained token，只給該 repo 的 Contents: Read and write
  GITHUB_DATA_BRANCH  預設 main
  GITHUB_SYNC_SECONDS 多久同步一次，預設 30 秒（期間多次寫入合併成一次 commit）
  GITHUB_API_URL      預設 https://api.github.com

安全：啟動時會確認 repo 是 private，若是公開 repo 一律不同步，避免工地資料外洩。
"""
import atexit
import base64
import json
import os
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone, timedelta

TW = timezone(timedelta(hours=8))


class GitHubStore:
    def __init__(self, data_dir, files):
        self.data_dir = data_dir
        self.files = list(files)                       # 要同步的檔名
        self.repo = os.environ.get('GITHUB_DATA_REPO', '').strip()
        self.token = os.environ.get('GITHUB_TOKEN', '').strip()
        self.branch = os.environ.get('GITHUB_DATA_BRANCH', 'main')
        self.api = os.environ.get('GITHUB_API_URL', 'https://api.github.com').rstrip('/')
        self.interval = max(5, int(os.environ.get('GITHUB_SYNC_SECONDS', 30) or 30))
        self.enabled = bool(self.repo and self.token)
        self.state = 'disabled' if not self.enabled else 'starting'
        self.error = ''
        self.last_sync = None
        self.dirty = set()
        self.shas = {}
        self.lock = threading.Lock()
        self._stop = threading.Event()

    # ---------- HTTP ----------
    def _req(self, method, path, body=None):
        req = urllib.request.Request(
            f'{self.api}/repos/{self.repo}{path}', method=method,
            data=json.dumps(body).encode('utf-8') if body is not None else None,
            headers={'Authorization': 'Bearer ' + self.token, 'Accept': 'application/vnd.github+json',
                     'X-GitHub-Api-Version': '2022-11-28', 'User-Agent': 'suqing-floor-bots',
                     'Content-Type': 'application/json'},
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read().decode('utf-8') or 'null')
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read().decode('utf-8') or 'null')
            except ValueError:
                return e.code, None

    # ---------- 啟動：檢查並拉回資料 ----------
    def start(self):
        if not self.enabled:
            return self
        try:
            code, info = self._req('GET', '')
            if code != 200:
                raise RuntimeError(f'讀不到 repo {self.repo}（{code}），請確認名稱與 token 權限')
            if not info.get('private'):
                raise RuntimeError(f'{self.repo} 是公開 repo，為保護工地資料已拒絕同步，請改成 private')
            os.makedirs(self.data_dir, exist_ok=True)
            for name in self.files:
                code, f = self._req('GET', f'/contents/data/{name}?ref={self.branch}')
                if code == 200:
                    self.shas[name] = f['sha']
                    local = os.path.join(self.data_dir, name)
                    if not os.path.exists(local):            # 新容器（重開機）才從 GitHub 還原
                        with open(local, 'wb') as fh:
                            fh.write(base64.b64decode(f['content']))
                elif code != 404:
                    raise RuntimeError(f'讀取 data/{name} 失敗（{code}）')
                elif os.path.exists(os.path.join(self.data_dir, name)):
                    self.dirty.add(name)                     # GitHub 上沒有、本機有 → 上傳
            self.state = 'ok'
        except Exception as e:  # 同步失敗不影響 app 運作，只是不備份
            self.state, self.error = 'error', str(e)
            return self
        threading.Thread(target=self._loop, daemon=True).start()
        atexit.register(self.flush)
        return self

    # ---------- 寫入：標記後定時批次上傳 ----------
    def mark(self, path):
        name = os.path.basename(path)
        if self.state == 'ok' and name in self.files:
            with self.lock:
                self.dirty.add(name)

    def _loop(self):
        while not self._stop.wait(self.interval):
            self.flush()

    def flush(self):
        if self.state != 'ok':
            return
        with self.lock:
            todo, self.dirty = self.dirty, set()
        for name in sorted(todo):
            if not self._put(name):
                with self.lock:
                    self.dirty.add(name)                     # 失敗下次再試

    def _put(self, name):
        try:
            with open(os.path.join(self.data_dir, name), 'rb') as fh:
                content = base64.b64encode(fh.read()).decode('ascii')
        except OSError:
            return True
        now = datetime.now(TW).strftime('%Y-%m-%d %H:%M')
        for _ in range(2):
            body = {'message': f'資料同步 {name} {now}', 'content': content, 'branch': self.branch}
            if name in self.shas:
                body['sha'] = self.shas[name]
            code, res = self._req('PUT', f'/contents/data/{name}', body)
            if code in (200, 201):
                self.shas[name] = res['content']['sha']
                self.last_sync, self.error = now, ''
                return True
            if code in (409, 422):                           # sha 過期：重抓再試一次
                c2, f = self._req('GET', f'/contents/data/{name}?ref={self.branch}')
                if c2 == 200:
                    self.shas[name] = f['sha']
                else:
                    self.shas.pop(name, None)
                continue
            break
        self.error = f'上傳 {name} 失敗（{code}）'
        return False

    def status(self):
        return {'enabled': self.enabled, 'state': self.state, 'repo': self.repo or None,
                'last_sync': self.last_sync, 'error': self.error, 'pending': sorted(self.dirty),
                'interval': self.interval}
