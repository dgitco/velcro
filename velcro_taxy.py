"""Send imported recordings to a taxy board. Python standard library only.

Off unless `taxy.url` is set. The device token is taxy's own (approved in the browser on
that taxy server); nothing here reads or changes the recordings server path (velcro-recordings).
Neither HTTP response bodies nor transport exceptions are displayed (they can contain secrets).
"""
import argparse
import base64
import contextlib
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

from velcro_crm import CRMError, NoRedirect, private_append, records, state_dir, configured_setting

MAX_BYTES = 500 * 1024 * 1024
MIME = {'wav': 'audio/wav', 'm4a': 'audio/mp4', 'mp3': 'audio/mpeg'}
RETRY_DELAYS = (1, 4, 16)
SERVICE = 'velcro-taxy'


class TaxyError(Exception):
    pass


class HTTPFailure(TaxyError):
    def __init__(self, status, body=None):
        self.status, self.body = status, body if isinstance(body, dict) else {}
        super().__init__({401: '다시 연결하세요(velcro taxy connect)'}.get(status, 'taxy 요청 실패. 다시 시도하세요.'))


def server_url(value):
    try:
        p = urllib.parse.urlsplit(value or '')
        p.port
    except ValueError:
        raise TaxyError('taxy.url 주소가 올바르지 않습니다.') from None
    # HTTP only for local test servers. The device token never crosses a redirect.
    if any(ord(c) <= 32 for c in value or '') or (p.scheme != 'https' and not (p.scheme == 'http' and p.hostname in ('127.0.0.1', 'localhost', '::1'))) \
            or not p.hostname or p.username or p.password or p.path not in ('', '/') or p.query or p.fragment:
        raise TaxyError('taxy.url 에 taxy 서버 주소(https://…)를 넣으세요.')
    return value.rstrip('/')


def configured_url():
    return configured_setting('taxy.url')


class TokenStore:
    """macOS Keychain (service velcro-taxy) or a private state file elsewhere."""
    def __init__(self, url, state=None):
        self.url = url
        self.path = Path(state or state_dir()) / ('taxy-token-' + hashlib.sha256(url.encode()).hexdigest())

    def get(self):
        if sys.platform == 'darwin':
            r = subprocess.run(['security', 'find-generic-password', '-s', SERVICE, '-a', self.url, '-w'], capture_output=True)
            if r.returncode == 44:
                return None
            if r.returncode:
                raise TaxyError('키체인 작업 실패. 키체인을 잠금 해제하고 다시 시도하세요.')
            value = r.stdout.decode('utf-8').strip()
            try:
                return base64.b64decode(value[4:], validate=True).decode() if value.startswith('b64:') else value or None
            except ValueError:
                return None
        try:
            return self.path.read_text(encoding='utf-8').strip() or None
        except FileNotFoundError:
            return None

    def set(self, token):
        if sys.platform == 'darwin':
            # stdin (security -i), never argv: argv is visible to other processes.
            line = f'add-generic-password -U -s {SERVICE} -a {self.url} -w b64:{base64.b64encode(token.encode()).decode()}\n'
            subprocess.run(['security', '-i'], input=line.encode(), capture_output=True)
            if self.get() != token:  # security -i does not report a failed command in its exit code
                raise TaxyError('키체인 작업 실패. 키체인을 잠금 해제하고 다시 시도하세요.')
            return
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(token)

    def delete(self):
        if sys.platform == 'darwin':
            subprocess.run(['security', 'delete-generic-password', '-s', SERVICE, '-a', self.url], capture_output=True)
        else:
            self.path.unlink(missing_ok=True)


def sha256_of(path):
    digest = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def upload_name(path, ext):
    # taxy refuses ':' and line breaks in media names and keeps 120 characters.
    stem = re.sub(r'[\x00-\x1f\x7f:"\\/]+', '_', path.stem).strip()[:100] or 'recording'
    return f'{stem}.{ext}'


class Client:
    def __init__(self, url, store=None, state=None, sleep=time.sleep, clock=time.monotonic):
        self.url = server_url(url)
        self.state = Path(state or state_dir())
        self.store = store if store is not None else TokenStore(self.url, self.state)
        self.sleep, self.clock = sleep, clock
        self.opener = urllib.request.build_opener(NoRedirect())

    def request(self, method, path, data=None, auth=True):
        # taxy.cc's edge refuses urllib's default User-Agent (Cloudflare error 1010).
        h = {'User-Agent': 'velcro-taxy'}
        if auth:
            token = self.store.get()
            if not token:
                raise HTTPFailure(401)
            h['Authorization'] = 'Bearer ' + token
        body = None
        if data is not None:
            body, h['Content-Type'] = json.dumps(data).encode('utf-8'), 'application/json'
        req = urllib.request.Request(self.url + path, data=body, headers=h, method=method)
        try:
            with self.opener.open(req, timeout=60) as response:
                raw = response.read()
                return response.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            try:
                parsed = json.loads(e.read(65536))
            except (ValueError, OSError):
                parsed = {}
            finally:
                e.close()
            raise HTTPFailure(e.code, parsed) from None
        except (OSError, ValueError, urllib.error.URLError):
            raise TaxyError('taxy 통신 실패. 연결을 확인하고 다시 시도하세요.') from None

    def put(self, url, headers, data):
        target = urllib.parse.urlsplit(url)
        if (target.scheme != 'https' and not (target.scheme == 'http' and target.hostname in ('localhost', '127.0.0.1', '::1'))) \
                or target.username or target.password or not target.hostname or not isinstance(headers, dict):
            raise TaxyError('taxy 올리기 주소가 올바르지 않습니다.')
        h = {str(k): str(v) for k, v in headers.items()}
        h['Content-Length'] = str(len(data))
        req = urllib.request.Request(url, data=data, headers=h, method='PUT')
        try:
            with self.opener.open(req, timeout=120) as response:
                etag = response.headers.get('etag')
        except urllib.error.HTTPError as e:
            e.close()
            raise HTTPFailure(e.code) from None
        except (OSError, urllib.error.URLError):
            raise TaxyError('taxy 통신 실패. 연결을 확인하고 다시 시도하세요.') from None
        if not etag:
            raise TaxyError('올리기 응답에 확인값이 없습니다.')
        return etag.strip('"')

    def _retry(self, action):
        for attempt in range(len(RETRY_DELAYS) + 1):
            try:
                return action()
            except HTTPFailure as e:
                if e.status < 500 and e.status not in (403, 408, 429):
                    raise
            except TaxyError:
                pass
            if attempt == len(RETRY_DELAYS):
                raise TaxyError('taxy 올리기 재시도 실패. 다시 시도하세요.')
            self.sleep(RETRY_DELAYS[attempt])

    def connect(self, name=None, output=print, browser=webbrowser.open):
        name = name or 'velcro (' + (socket.gethostname().split('.')[0] or 'Mac') + ')'
        if not isinstance(name, str) or not 1 <= len(name) <= 80:
            raise TaxyError('기기 이름은 1~80자로 넣으세요.')
        _, start = self.request('POST', '/api/device/code', {'name': name, 'tools': ['velcro']}, auth=False)
        try:
            code, user, verify = start['device_code'], start['user_code'], start['verify_url']
            interval, expires = float(start.get('interval', 3)), float(start.get('expires_in', 600))
            if not all(isinstance(x, str) and x for x in (code, user, verify)) or not urllib.parse.urlsplit(verify).scheme == urllib.parse.urlsplit(self.url).scheme:
                raise ValueError()
        except (KeyError, TypeError, ValueError):
            raise TaxyError('taxy 기기 승인 응답이 올바르지 않습니다.') from None
        output('승인 코드: ' + user)
        output('브라우저에서 이 기기를 허용하세요: ' + verify)
        try:
            browser(verify)
        except Exception:
            pass  # the printed address is enough
        deadline = self.clock() + expires
        while self.clock() < deadline:
            self.sleep(max(1.0, interval))
            try:
                _, result = self.request('POST', '/api/device/token', {'device_code': code}, auth=False)
            except HTTPFailure as e:
                if e.status == 403:
                    raise TaxyError('승인이 거절됐어요') from None
                if e.status == 410:
                    break
                raise
            if result.get('state') == 'pending':
                continue
            token = result.get('token')
            if result.get('state') != 'approved' or not isinstance(token, str) or not re.fullmatch(r'bxd_[A-Za-z0-9_-]{30,80}', token):
                raise TaxyError('taxy 기기 승인 응답이 올바르지 않습니다.')
            self.store.set(token)
            try:
                self.request('GET', '/api/device/me')
            except TaxyError:
                self.store.delete()
                raise
            output('taxy 연결 완료. 가져온 녹음이 이 보드로 갑니다.')
            return
        raise TaxyError('코드가 만료됐어요, 다시 연결하세요')

    def disconnect(self):
        self.store.delete()
        return '저장된 연결을 지웠습니다. 기기는 taxy 설정 › 기기에서 끊으세요.'

    def _media(self, action, body):
        return self.request('POST', '/api/device/media/' + action, body)[1]

    def upload(self, path, name, mime, size):
        session = self._retry(lambda: self._media('init', {'name': name, 'mime': mime, 'size': size}))
        if session.get('done'):
            return session
        try:
            sid, parts, part_size = session['id'], int(session['parts']), int(session['partSize'])
            if not isinstance(sid, str) or parts < 1 or part_size < 1:
                raise ValueError()
        except (KeyError, TypeError, ValueError):
            raise TaxyError('taxy 올리기 응답이 올바르지 않습니다.') from None
        done = []
        try:
            with path.open('rb') as f:
                for number in range(1, parts + 1):
                    f.seek((number - 1) * part_size)
                    chunk = f.read(part_size)
                    def send_part():
                        signed = self._media('part', {'id': sid, 'number': number})
                        return self.put(signed.get('url', ''), signed.get('headers', {}), chunk)
                    done.append({'partNumber': number, 'etag': self._retry(send_part)})
            return self._retry(lambda: self._media('complete', {'id': sid, 'parts': done}))
        except Exception:
            try:
                self._media('abort', {'id': sid})
            except TaxyError:
                pass
            raise

    def send(self, filename):
        path = Path(filename).expanduser()
        ext = path.suffix.lower().lstrip('.')
        if ext not in MIME:
            raise TaxyError('taxy 로는 wav · m4a · mp3 녹음만 보냅니다.')
        if not path.is_file():
            raise TaxyError('보낼 파일을 찾을 수 없습니다.')
        size = path.stat().st_size
        if not 0 < size <= MAX_BYTES:
            raise TaxyError('녹음은 하나 500 MiB 까지 보냅니다.')
        sha = sha256_of(path)
        log = self.state / 'taxy-sent.jsonl'
        uploaded = None
        for entry in records(log):
            if entry.get('url') == self.url and entry.get('sha256') == sha:
                if entry.get('thread'):
                    return dict(entry, already=True)
                uploaded = entry.get('fileId') or uploaded
        if not uploaded:
            done = self.upload(path, upload_name(path, ext), MIME[ext], size)
            uploaded = done.get('id')
            if not isinstance(uploaded, str) or not re.fullmatch(r'[0-9a-f-]{32,36}', uploaded):
                raise TaxyError('taxy 올리기 응답이 올바르지 않습니다.')
            # Kept so a failed thread step retries without uploading the recording again.
            private_append(log, {'url': self.url, 'sha256': sha, 'fileId': uploaded, 'at': now()})
        try:
            _, posted = self.request('POST', '/api/device/recording', {'file': uploaded, 'from': 'velcro'})
        except HTTPFailure as e:
            thread = e.body.get('thread')
            if not isinstance(thread, str) or not re.fullmatch(r'\d{10}\.\d{6}', thread):
                raise
            # The thread exists and says why transcription did not start; do not post it again.
            posted = {'thread': thread, 'ok': False}
        thread = posted.get('thread')
        if not isinstance(thread, str) or not re.fullmatch(r'\d{10}\.\d{6}', thread):
            raise TaxyError('taxy 스레드 응답이 올바르지 않습니다.')
        entry = {'url': self.url, 'sha256': sha, 'fileId': uploaded, 'thread': thread, 'transcribing': posted.get('ok') is True, 'at': now()}
        private_append(log, entry)
        return dict(entry, already=False)


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


@contextlib.contextmanager
def flocked(path, wait=None):
    """Yield True while holding the lock file; False at once if busy and wait is None,
    otherwise call wait() (to say so) and block until it is free."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(path, 'w') as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            got = True
        except OSError:
            got = False
        if not got and wait is not None:
            wait()
            fcntl.flock(f, fcntl.LOCK_EX)
            got = True
        yield got


def leave_import_group():
    """Without the app, launchd starts the import and, when it ends, kills its whole process group
    (the background `velcro taxy run` included). A new session takes this run out of that group.
    Skipped when typed in a terminal (stdin is a tty) so Ctrl-C still stops it; a process that already
    leads its group cannot start a session and is left as it is. No setsid (Windows): nothing to do."""
    if hasattr(os, 'setsid') and not os.isatty(0):
        try:
            os.setsid()
        except OSError:
            pass


class Pending:
    """Local waiting list filled by import. Adding never opens a network connection."""
    def __init__(self, url, state=None):
        self.url = server_url(url)
        self.state = Path(state or state_dir())
        self.path = self.state / 'taxy-pending.jsonl'
        self.send_lock = self.state / 'taxy-run.lock'  # one sender per Mac: `run` and a typed `send`
        self.list_lock = self.state / 'taxy-pending.lock'  # short: one change to the list at a time

    def _entries(self):
        latest = {}
        for item in records(self.path):
            if item.get('url') == self.url and 'sha256' in item:
                latest[item['sha256']] = item
        return latest

    def add(self, filename, sha, at, previous=None):
        filename = str(Path(filename).resolve())
        with flocked(self.list_lock, wait=lambda: None):
            item = self._entries().get(sha)
            if item is None:
                private_append(self.path, {'url': self.url, 'path': filename, 'sha256': sha, 'at': at, 'status': 'pending'})
            elif item.get('status') == 'pending' and item.get('path') != filename:
                private_append(self.path, dict(item, path=filename))  # moved from the import spool to import.dest

    def items(self):
        return [x for x in self._entries().values() if x.get('status') == 'pending']

    def finish(self, item):
        private_append(self.path, dict(item, status='sent'))

    def drop(self, item, why, log):
        """Take a recording that can never be sent off the list, saying so once."""
        with flocked(self.list_lock, wait=lambda: None):
            if self._entries().get(item['sha256']) != item:
                return  # moved (new path) or changed meanwhile: keep the newer entry
            private_append(self.path, dict(item, status='dropped', reason=why))
        log(f'taxy: {Path(item["path"]).name}: {why} — 대기 목록에서 뺐습니다')

    def sendable(self, item, log):
        """True to send now; False to skip (dropped, or its folder is not attached right now)."""
        path = Path(item['path'])
        if path.suffix.lower().lstrip('.') not in MIME:
            self.drop(item, '보낼 수 없는 형식', log)
            return False
        if path.is_file():
            return True
        if path.parent.is_dir():  # the folder is there but the file is gone
            self.drop(item, '파일이 없음', log)
        # else: a share or drive that is not mounted now; keep it for a later run
        return False

    def send(self, client, filename, waiting=None):
        """A typed `velcro taxy send`: waits for a running `run` so the two never upload at once."""
        with flocked(self.send_lock, wait=waiting or (lambda: None)):
            result = client.send(filename)
            for item in self.items():
                if item['sha256'] == result['sha256']:
                    self.finish(item)
            return result

    def run(self, client, log=print):
        """Send every waiting recording; one run at a time per Mac. A failure stays with its file."""
        with flocked(self.send_lock) as got:
            if not got:
                return 0  # another run or send is going; a run reads the list again before it ends
            sent = 0
            while True:
                todo = [x for x in self.items() if self.sendable(x, log)]
                if not todo:
                    return sent
                progress = False
                for item in todo:
                    name = Path(item['path']).name
                    try:
                        client.send(item['path'])
                        self.finish(item)
                    except TaxyError as e:
                        log(f'taxy: {name}: {e}')
                        continue
                    except (OSError, CRMError):
                        # Not interpolated: OS errors can carry paths or more. Kept for the next run.
                        log(f'taxy: {name}: 파일을 읽거나 기록하지 못했습니다. 다음에 다시 보냅니다.')
                        continue
                    sent += 1
                    progress = True
                if not progress:
                    return sent


def main(argv=None):
    parser = argparse.ArgumentParser(prog='velcro taxy', description='가져온 녹음을 taxy 보드 스레드로 보내기 (taxy.url 이 있을 때만)')
    parser.add_argument('--url', default=None)
    sub = parser.add_subparsers(dest='command', required=True)
    connect = sub.add_parser('connect')
    connect.add_argument('--name')
    sub.add_parser('disconnect')
    send = sub.add_parser('send')
    send.add_argument('file')
    enqueue = sub.add_parser('enqueue', help='가져온 녹음을 로컬 대기 목록에만 추가')
    enqueue.add_argument('file')
    enqueue.add_argument('--sha256', required=True)
    enqueue.add_argument('--at', required=True)
    enqueue.add_argument('--previous', help=argparse.SUPPRESS)
    sub.add_parser('pending')
    sub.add_parser('run')
    args = parser.parse_args(argv)
    try:
        url = server_url(args.url if args.url is not None else configured_url())
        if args.command == 'enqueue':
            Pending(url).add(args.file, args.sha256, args.at, previous=args.previous)
        elif args.command == 'pending':
            print(json.dumps(Pending(url).items(), ensure_ascii=False))
        elif args.command == 'run':
            leave_import_group()
            n = Pending(url).run(Client(url), log=lambda line: print(line, file=sys.stderr))
            print(f'taxy 로 보낸 녹음 {n}개')
        else:
            client = Client(url)
            if args.command == 'connect':
                client.connect(args.name)
            elif args.command == 'disconnect':
                print(client.disconnect())
            elif args.command == 'send':
                result = Pending(url).send(client, args.file, waiting=lambda: print('다른 보내기가 끝나기를 기다립니다…', file=sys.stderr))
                print('이미 보낸 녹음입니다.' if result['already'] else 'taxy 로 보냄 — 스레드 ' + result['thread'])
        return 0
    except TaxyError as e:
        print(str(e), file=sys.stderr)
    except Exception:
        # Do not interpolate exceptions: OS/HTTP/subprocess errors can hold credentials.
        print('taxy 작업 실패. 설정과 연결을 확인하세요.', file=sys.stderr)
    return 1
