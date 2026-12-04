"""taxy send: API contract with a fake taxy server, and the import hook staying opt-in.

Synthetic files and fake servers only; no real recording or account.
"""
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import wave

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import velcro_taxy as taxy

URL = 'http://127.0.0.1:9'
TOKEN = 'bxd_' + 'S' * 43  # synthetic, never a real device token
FILE_ID = 'a' * 32
THREAD = '1796300000.000042'


class FakeStore:
    def __init__(self, token=TOKEN):
        self.token = token

    def get(self):
        return self.token

    def set(self, token):
        self.token = token

    def delete(self):
        self.token = None


class FakeTaxy:
    """Answers the taxy routes the client uses, and records every call."""
    def __init__(self, parts=2, recording=(200, {'ok': True, 'job': 'j', 'thread': THREAD})):
        self.calls, self.puts, self.parts, self.recording = [], [], parts, recording
        self.token_replies = [{'state': 'pending'}, {'state': 'approved', 'token': TOKEN}]

    def request(self, method, path, data=None, auth=True):
        self.calls.append((method, path, data, auth))
        if path == '/api/device/code':
            return 200, {'device_code': 'D' * 43, 'user_code': 'ABCD-EFGH', 'verify_url': URL + '/device?code=ABCD-EFGH', 'expires_in': 600, 'interval': 3}
        if path == '/api/device/token':
            reply = self.token_replies.pop(0)
            if isinstance(reply, int):
                raise taxy.HTTPFailure(reply)
            return 200, reply
        if path == '/api/device/me':
            return 200, {'email': 'synthetic@example.com', 'scope': 'full'}
        if path == '/api/device/media/init':
            return 200, {'ok': True, 'id': 'session-1', 'size': data['size'], 'partSize': 4, 'parts': self.parts}
        if path == '/api/device/media/part':
            return 200, {'ok': True, 'url': 'https://r2.example.com/put?part=' + str(data['number']), 'headers': {'content-length': '4'}}
        if path == '/api/device/media/complete':
            return 200, {'ok': True, 'id': FILE_ID, 'name': 'call.wav', 'line': '🎙 call.wav: https://taxy.example/f/x'}
        if path == '/api/device/recording':
            status, body = self.recording
            if status >= 400:
                raise taxy.HTTPFailure(status, body)
            return status, body
        raise AssertionError('unplanned ' + path)

    def put(self, url, headers, data):
        self.puts.append((url, bytes(data)))
        return 'etag-' + url.rsplit('=', 1)[1]


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        env = {'HOME': str(self.root), 'XDG_CONFIG_HOME': str(self.root / 'config'), 'XDG_STATE_HOME': str(self.root / 'state')}
        patch = mock.patch.dict(os.environ, env)
        patch.start()
        self.addCleanup(patch.stop)
        self.file = self.root / 'call.wav'
        with wave.open(str(self.file), 'wb') as f:
            f.setnchannels(1); f.setsampwidth(1); f.setframerate(8000)
            f.writeframes(b'\x80' * 4)  # 48 bytes: two 4-byte parts would not cover it, so parts follow the server
        self.server = FakeTaxy(parts=-(-self.file.stat().st_size // 4))
        self.sleeps = []
        self.client = taxy.Client(URL, FakeStore(), self.root / 'state', sleep=self.sleeps.append, clock=lambda: len(self.sleeps))
        self.client.request, self.client.put = self.server.request, self.server.put

    def paths(self):
        return [c[1] for c in self.server.calls]


class SendTest(Base):
    def test_send_uploads_in_parts_then_opens_a_thread_with_transcription(self):
        result = self.client.send(self.file)
        self.assertEqual(result['thread'], THREAD)
        self.assertFalse(result['already'])
        init = next(c[2] for c in self.server.calls if c[1] == '/api/device/media/init')
        self.assertEqual(init, {'name': 'call.wav', 'mime': 'audio/wav', 'size': self.file.stat().st_size})
        self.assertEqual(b''.join(data for _, data in self.server.puts), self.file.read_bytes())
        complete = next(c[2] for c in self.server.calls if c[1] == '/api/device/media/complete')
        self.assertEqual([p['partNumber'] for p in complete['parts']], list(range(1, self.server.parts + 1)))
        self.assertEqual([c[2] for c in self.server.calls if c[1] == '/api/device/recording'], [{'file': FILE_ID, 'from': 'velcro'}])
        self.assertTrue(all(auth for _, _, _, auth in self.server.calls))
        # The same recording again: nothing is uploaded or posted twice.
        before = len(self.server.calls)
        self.assertTrue(self.client.send(self.file)['already'])
        self.assertEqual(len(self.server.calls), before)

    def test_thread_failure_retries_without_uploading_again(self):
        self.server.recording = (503, {'ok': False})
        with self.assertRaises(taxy.TaxyError):
            self.client.send(self.file)
        self.server.recording = (200, {'ok': True, 'thread': THREAD})
        before = self.paths().count('/api/device/media/init')
        self.assertEqual(self.client.send(self.file)['thread'], THREAD)
        self.assertEqual(self.paths().count('/api/device/media/init'), before)

    def test_refused_transcription_keeps_the_thread_and_is_not_posted_again(self):
        self.server.recording = (429, {'ok': False, 'error': 'limit', 'thread': THREAD})
        result = self.client.send(self.file)
        self.assertEqual((result['thread'], result['transcribing']), (THREAD, False))
        self.assertTrue(self.client.send(self.file)['already'])
        self.assertEqual(self.paths().count('/api/device/recording'), 1)

    def test_only_wav_m4a_mp3_and_no_network_otherwise(self):
        other = self.root / 'note.flac'
        other.write_bytes(b'synthetic')
        for path in (other, self.root / 'missing.wav'):
            with self.subTest(path=path.name), self.assertRaises(taxy.TaxyError):
                self.client.send(path)
        self.assertEqual(self.server.calls, [])

    def test_names_taxy_would_refuse_are_cleaned(self):
        self.assertEqual(taxy.upload_name(Path('/x/12:30 회의\n.m4a'), 'm4a'), '12_30 회의_.m4a')

    def test_no_token_means_no_request(self):
        client = taxy.Client(URL, FakeStore(None), self.root / 'state')
        with self.assertRaises(taxy.HTTPFailure) as e:
            client.request('POST', '/api/device/recording', {})
        self.assertEqual(e.exception.status, 401)

    def test_requests_name_velcro_not_urllib(self):
        # taxy.cc's edge answers urllib's default User-Agent with 403 (Cloudflare 1010).
        client = taxy.Client(URL, FakeStore(), self.root / 'state')
        seen = []
        class Reply(io.BytesIO):
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): return False
        def open_(req, timeout=None):
            seen.append(req)
            return Reply(b'{}')
        client.opener = mock.Mock(open=open_)
        client.request('GET', '/api/device/me')
        client.request('POST', '/api/device/code', {'name': 'x'}, auth=False)
        self.assertEqual([r.get_header('User-agent') for r in seen], ['velcro-taxy', 'velcro-taxy'])


class ConnectTest(Base):
    def test_connect_waits_for_approval_stores_token_and_never_prints_it(self):
        self.client.store = FakeStore(None)
        out, opened = [], []
        self.client.connect('velcro test', output=out.append, browser=opened.append)
        self.assertEqual(self.client.store.token, TOKEN)
        self.assertEqual(opened, [URL + '/device?code=ABCD-EFGH'])
        self.assertNotIn(TOKEN, '\n'.join(out))
        self.assertEqual(self.paths(), ['/api/device/code', '/api/device/token', '/api/device/token', '/api/device/me'])
        code = self.server.calls[0]
        self.assertEqual((code[2], code[3]), ({'name': 'velcro test', 'tools': ['velcro']}, False))

    def test_connect_denied_or_expired_stores_nothing(self):
        for status in (403, 410):
            with self.subTest(status=status):
                self.client.store = FakeStore(None)
                self.server.token_replies = [status]
                with self.assertRaises(taxy.TaxyError):
                    self.client.connect('velcro test', output=lambda _: None, browser=lambda _: None)
                self.assertIsNone(self.client.store.token)


class PendingTest(Base):
    def test_queue_follows_a_move_and_run_sends_each_once(self):
        pending = taxy.Pending(URL, self.root / 'state')
        spool = self.root / 'spool.wav'
        shutil.copy(self.file, spool)
        pending.add(spool, 'sha-1', '2026-12-03')
        pending.add(self.file, 'sha-1', '2026-12-03', previous=str(spool))
        item, = pending.items()
        self.assertEqual(item['path'], str(self.file.resolve()))
        self.assertEqual(pending.run(self.client, log=lambda _: None), 1)
        self.assertEqual(pending.items(), [])
        self.assertEqual(self.paths().count('/api/device/recording'), 1)

    def waiting(self, *names):
        pending = taxy.Pending(URL, self.root / 'state')
        for i, name in enumerate(names):
            pending.add(name, f'sha-{i}', '2026-12-03')
        return pending

    def test_one_failing_file_does_not_end_the_run(self):
        other = self.root / 'other.wav'
        shutil.copy(self.file, other)
        pending = self.waiting(self.file, other)
        real_send, logs = self.client.send, []
        for error in (OSError('/secret/path'), taxy.CRMError('x')):
            with self.subTest(error=type(error).__name__):
                def send(path, error=error):
                    if Path(path).name == 'call.wav':
                        raise error
                    return real_send(path)
                self.client.send = send
                self.assertEqual(pending.run(self.client, log=logs.append), 1 if isinstance(error, OSError) else 0)
                # The failing file stays for the next run; the other one went.
                self.assertEqual([Path(x['path']).name for x in pending.items()], ['call.wav'])
        self.assertTrue(logs and all(line.startswith('taxy: call.wav: ') for line in logs))
        self.assertNotIn('/secret/path', '\n'.join(logs))

    def test_unsendable_items_leave_the_list_once_and_unmounted_ones_wait(self):
        flac = self.root / 'note.flac'
        flac.write_bytes(b'synthetic')
        gone = self.root / 'gone.wav'  # its folder is here, the file is not
        unmounted = self.root / 'Volumes' / 'home' / 'rec.wav'  # its share is not mounted now
        pending = self.waiting(flac, gone, unmounted)
        logs = []
        for _ in range(2):
            self.assertEqual(pending.run(self.client, log=logs.append), 0)
        self.assertEqual([Path(x['path']).name for x in pending.items()], ['rec.wav'])
        self.assertEqual(sorted(line.split(':')[1].strip() for line in logs), ['gone.wav', 'note.flac'])
        self.assertEqual(self.server.calls, [])

    def test_a_dropped_entry_never_hides_a_newer_path(self):
        pending = self.waiting(self.root / 'spool' / 'gone.wav')
        (self.root / 'spool').mkdir()
        stale, = pending.items()
        pending.add(self.file, 'sha-0', '2026-12-03', previous=stale['path'])  # moved to import.dest
        pending.drop(stale, '파일이 없음', log=lambda _: None)
        item, = pending.items()
        self.assertEqual(item['path'], str(self.file.resolve()))

    def test_typed_send_and_run_use_one_lock(self):
        pending = taxy.Pending(URL, self.root / 'state')
        pending.add(self.file, taxy.sha256_of(self.file), '2026-12-03')
        real_send, seen = self.client.send, []
        def send(path):
            # While a typed send uploads, a run (another process) must find the lock taken.
            seen.append(taxy.Pending(URL, self.root / 'state').run(self.client))
            return real_send(path)
        self.client.send = send
        result = pending.send(self.client, self.file)
        self.assertEqual((seen, result['thread'], pending.items()), ([0], THREAD, []))
        self.assertEqual(self.paths().count('/api/device/recording'), 1)

    def test_urls_have_no_default_and_no_remote_plain_http(self):
        for url in ('', 'http://taxy.example', 'https://u:p@taxy.example', 'https://taxy.example/x', 'https://taxy.example?k=1'):
            with self.subTest(url=url), self.assertRaises(taxy.TaxyError):
                taxy.server_url(url)
        self.assertEqual(taxy.server_url('https://taxy.example/'), 'https://taxy.example')


@unittest.skipIf(shutil.which('zsh') is None, 'needs zsh (the Mac/Linux command)')
class ImportHookTest(Base):
    def import_once(self, settings):
        """manifest_add exactly as an import calls it; returns the manifest bytes."""
        dest = self.root / ('Recordings-' + str(len(settings)))
        dest.mkdir()
        (dest / 'silence.wav').write_bytes(b'synthetic')
        config = self.root / 'config' / 'velcro'
        config.mkdir(parents=True, exist_ok=True)
        (config / 'settings').write_text(settings)
        stub = self.root / 'bin'
        stub.mkdir(exist_ok=True)
        (stub / 'security').write_text('#!/bin/sh\nexit 44\n')  # no keychain entry: the background run stops before any network
        (stub / 'security').chmod(0o755)
        script = '\n'.join(['source "$1" version >/dev/null',
                            'manifest_add "$2" silence.wav silence.wav 9 synthetic-hash 2026-01-01T00:00:00Z "Synthetic recorder" "" 1 test-import',
                            'wait'])
        env = dict(os.environ, PATH=str(stub) + os.pathsep + os.environ['PATH'])
        result = subprocess.run(['zsh', '-c', script, 'taxy-test', str(ROOT / 'velcro'), str(dest)], capture_output=True, text=True, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return (dest / '.velcro-import.jsonl').read_bytes(), dest

    def test_recordings_server_path_is_unchanged_and_taxy_is_opt_in(self):
        state = Path(taxy.state_dir())
        off, _ = self.import_once('')
        self.assertFalse((state / 'taxy-pending.jsonl').exists())
        on, dest = self.import_once('taxy.url = ' + URL + '\n')
        # The manifest velcro-recordings reads on the server is byte-for-byte the same with taxy on.
        self.assertEqual(off, on)
        self.assertNotIn(b'taxy', on)
        item, = taxy.Pending(URL, state).items()
        self.assertEqual(item['path'], str((dest / 'silence.wav').resolve()))


if __name__ == '__main__':
    unittest.main()
