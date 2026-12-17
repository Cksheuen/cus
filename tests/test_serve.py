import contextlib
import io
import json
import plistlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch, MagicMock
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import cus_serve as serve
import subswitch as s

FETCHED = 1795527800.0  # 2026-11-24 21:43 Asia/Shanghai (13:43Z)


def window(name, percent, reset=None):
    return {'name': name, 'used_percent': percent, 'reset_text': reset}


class ServeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        for p in (patch.object(s, 'HOME', self.home), patch.object(s, 'ROOT', self.home / 'switch')):
            p.start(); self.addCleanup(p.stop)
        s.write(s.ROOT / 'providers.json', {'claude-1': {'kind': 'official', 'login_state': 'login_succeeded'},
                                            'claude-2': {'kind': 'official', 'login_state': 'login_incomplete'}})
        self.cache = {
            'claude-native': {'status': 'cached', 'fetched_at': FETCHED, 'windows': [
                window('Current session', 30, 'resets 11pm (Asia/Shanghai)'),
                window('Current week (all models)', 40, 'resets Nov 30 at 1am (Asia/Shanghai)'),
                window('Current week (Sonnet only)', 12.5, 'resets odd text')]},
            'claude-1': {'status': 'cached', 'fetched_at': FETCHED, 'windows': [
                window('Current session', 20, 'resets 10pm (Asia/Shanghai)'),
                window('Current week (all models)', 50)]}}
        p = patch.object(s, 'cached_usage', side_effect=lambda pid, provider: dict(self.cache.get(pid, {'status': 'missing', 'windows': [], 'fetched_at': None})))
        p.start(); self.addCleanup(p.stop)
        self.now = FETCHED + 10

    def service(self, interval=300):
        return serve.UsageService(s, interval, clock=lambda: self.now)

    def by_id(self, payload):
        return {a['id']: a for a in payload['accounts']}

    def test_account_format_mapping(self):
        accounts = self.by_id(self.service().build())
        self.assertEqual(list(accounts), ['cus-claude-native', 'cus-claude-1'])  # claude-2 not logged in
        native = accounts['cus-claude-native']
        self.assertEqual((native['provider'], native['name'], native['sampled_at']), ('claude', 'Claude claude-native', '2026-11-24T13:43:20Z'))
        self.assertEqual(native['windows'], [
            {'label': '5h', 'window_minutes': 300, 'used_percent': 30, 'resets_at': '2026-11-24T15:00:00Z'},
            {'label': '7d', 'window_minutes': 10080, 'used_percent': 40, 'resets_at': '2026-11-29T17:00:00Z'},
            {'label': '7d', 'window_minutes': 10080, 'model': 'sonnet', 'used_percent': 12.5}])  # unparsed reset omitted
        self.assertIsInstance(native['windows'][0]['used_percent'], int)
        self.assertNotIn('stale', native)
        self.assertNotIn('resets_at', accounts['cus-claude-1']['windows'][1])

    def test_stale_on_old_data_failure_or_missing(self):
        self.now = FETCHED + 601  # older than two intervals
        accounts = self.by_id(self.service().build())
        self.assertTrue(accounts['cus-claude-native']['stale'])
        self.now = FETCHED + 10
        del self.cache['claude-1']
        accounts = self.by_id(self.service().build())
        self.assertEqual((accounts['cus-claude-1']['windows'], accounts['cus-claude-1']['stale']), ([], True))
        self.assertNotIn('sampled_at', accounts['cus-claude-1'])
        service = self.service()
        service.failures['claude-native'], service.retry_at['claude-native'] = 1, self.now + 300
        self.assertTrue(self.by_id(service.build())['cus-claude-native']['stale'])

    def test_http_requests_never_query(self):
        service = self.service()
        server = ThreadingHTTPServer(('127.0.0.1', 0), serve.handler(service))
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        url = f'http://127.0.0.1:{server.server_address[1]}'
        with patch.object(s, 'provider_usage') as live, patch.object(s, 'refresh_rows') as rows, \
             patch('subprocess.run') as run:
            bodies = [json.loads(urllib.request.urlopen(url + path, timeout=5).read()) for path in ('/usage', '/', '/usage')]
        live.assert_not_called(); rows.assert_not_called(); run.assert_not_called()
        self.assertEqual(bodies[0]['accounts'], bodies[2]['accounts'])
        self.assertEqual(bodies[0]['cus']['query_rounds'], 0)
        with self.assertRaises(urllib.error.HTTPError):
            urllib.request.urlopen(url + '/other', timeout=5)

    def fake_rows(self, statuses, calls=None, gate=None):
        def run(rows, providers, refresh, timeout=None):
            self.assertEqual(timeout, serve.QUERY_TIMEOUT)
            if calls is not None:
                calls.append(sorted(providers))
            if gate:
                gate.wait(5)
            for row in rows:
                row['usage'] = {'status': statuses.get(row['id'], 'fresh'), 'windows': [], 'fetched_at': None, 'error': 'timeout'}
        return run

    def test_single_flight_in_process_and_across_processes(self):
        service, gate, calls, results = self.service(), threading.Event(), [], []
        with patch.object(s, 'refresh_rows', side_effect=self.fake_rows({}, calls, gate)):
            first = threading.Thread(target=lambda: results.append(service.refresh()))
            first.start()
            while not calls:
                time.sleep(0.01)
            self.assertEqual(service.refresh(), 'busy')            # same process: one round at a time
            with s.query_round(0) as skipped:                      # another cus process waits on the file lock
                self.assertEqual(skipped, 'busy')
            gate.set(); first.join()
        self.assertEqual((results, len(calls)), (['ok'], 1))
        (s.ROOT / 'usage-refresh.json').unlink()
        with s.query_round(0) as skipped, patch.object(s, 'refresh_rows') as rows:   # manual round holds the lock
            self.assertIsNone(skipped)
            self.assertEqual(self.service().refresh(), 'busy')
            rows.assert_not_called()

    def test_min_interval_between_background_rounds(self):
        service, calls = self.service(), []
        with patch.object(s, 'refresh_rows', side_effect=self.fake_rows({}, calls)):
            self.assertEqual(service.refresh(), 'ok')
            self.assertEqual(service.refresh(), 'recent')
            self.assertEqual(self.service().refresh(), 'recent')   # restarted process (launchd KeepAlive) also waits
        self.assertEqual(len(calls), 1)
        self.assertGreater(service.next_wait(), 290)
        with self.assertRaises(ValueError):
            serve.UsageService(s, 59)

    def test_failure_backoff_and_recovery(self):
        service, calls = self.service(), []
        statuses = {'claude-1': 'error'}
        waits = []
        with patch.object(s, 'refresh_rows', side_effect=self.fake_rows(statuses, calls)):
            for _ in range(6):
                (s.ROOT / 'usage-refresh.json').unlink(missing_ok=True)  # only test per-account backoff here
                self.assertEqual(service.refresh(), 'ok')
                waits.append(service.retry_at['claude-1'] - self.now)
                self.now = service.retry_at['claude-1']
            self.assertEqual(waits, [300, 600, 1200, 2400, 3600, 3600])
            self.now -= 1
            (s.ROOT / 'usage-refresh.json').unlink()
            calls.clear()
            service.refresh()
            self.assertEqual(calls, [['claude-native']])            # account in backoff is skipped
            self.now += 1
            statuses.clear()
            (s.ROOT / 'usage-refresh.json').unlink()
            service.refresh()
        self.assertEqual(calls[-1], ['claude-1', 'claude-native'])
        self.assertEqual((service.failures, service.retry_at), ({}, {}))

    def test_manual_refresh_minimum_interval(self):
        live = MagicMock(return_value={'status': 'fresh', 'windows': [window('Current session', 1)], 'fetched_at': FETCHED})
        with patch.object(s, 'provider_usage', live):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
                s.main(['usage', '--refresh', '--json'])
                first = live.call_count
                s.main(['usage', '--refresh', '--json'])
                s.main(['list', '--refresh', '--json'])
        self.assertEqual((first, live.call_count), (2, 2))
        self.assertEqual(err.getvalue().count('不足 60 秒'), 2)
        with patch.object(s, 'REFRESH_MIN_INTERVAL', 0), patch.object(s, 'provider_usage', live), \
             contextlib.redirect_stdout(io.StringIO()):
            s.main(['usage', '--refresh', '--json'])
        self.assertEqual(live.call_count, 4)

    def test_only_loopback_binding(self):
        for host in ('127.0.0.1', '::1'):
            self.assertEqual(serve.check_host(host), host)
        for host in ('0.0.0.0', '::', '192.168.1.5', 'localhost', ''):
            with self.assertRaises(ValueError):
                serve.check_host(host)
            with self.assertRaises(ValueError), patch.object(serve, 'serve') as started:
                s.main(['serve-usage', '--host', host])
            started.assert_not_called()
        with self.assertRaises(ValueError):
            s.main(['serve-usage', '--min-interval', '30'])

    def test_install_writes_keepalive_agent(self):
        run = MagicMock(side_effect=lambda cmd, **_: MagicMock(returncode=1 if cmd[1] == 'print' else 0, stderr=''))
        with contextlib.redirect_stdout(io.StringIO()):
            serve.install(s, '127.0.0.1', 18671, 300, run=run)
        plist = plistlib.loads(serve.plist_path(self.home).read_bytes())
        self.assertEqual((plist['Label'], plist['KeepAlive'], plist['RunAtLoad']), ('com.subswitch.cus-usage', True, True))
        self.assertTrue(plist['ProgramArguments'][0].endswith('.venv/bin/python'))
        self.assertEqual(plist['ProgramArguments'][2:], ['serve-usage', '--host', '127.0.0.1', '--port', '18671', '--min-interval', '300'])
        self.assertTrue(plist['StandardErrorPath'].startswith(str(s.ROOT / 'logs')))
        self.assertEqual(run.call_args_list[-1].args[0][:2], ['launchctl', 'bootstrap'])
        with contextlib.redirect_stdout(io.StringIO()):
            serve.uninstall(s, run=run)
        self.assertFalse(serve.plist_path(self.home).exists())

    def test_log_rotation_caps_size(self):
        logs = s.ROOT / 'logs'
        logs.mkdir(parents=True)
        (logs / 'serve-usage.launchd.log').write_text('x' * (serve.LOG_BYTES + 1))
        serve.setup_logging(s.ROOT)
        self.addCleanup(lambda: [serve.log.removeHandler(h) for h in list(serve.log.handlers)])
        self.assertEqual((logs / 'serve-usage.launchd.log').stat().st_size, 0)
        handler = serve.log.handlers[-1]
        self.assertEqual((handler.maxBytes, handler.backupCount), (serve.LOG_BYTES, 3))



AGY_DATA = {'groups': [
    {'name': 'Gemini Models', 'buckets': [
        {'id': 'gemini-weekly', 'window': 'weekly', 'remaining_fraction': 0.9998565912246704, 'reset_time': '2026-12-01T12:25:58Z'},
        {'id': 'gemini-5h', 'window': '5h', 'remaining_fraction': 0.42, 'reset_time': '2026-11-24T17:25:58Z'}]},
    {'name': 'Claude and GPT models', 'buckets': [
        {'id': '3p-weekly', 'window': 'weekly', 'remaining_fraction': 1, 'reset_time': '2026-12-01T14:56:11Z'},
        {'id': '3p-5h', 'window': '5h', 'remaining_fraction': -0.2, 'reset_time': '2026-11-24T19:56:11Z'}]}]}


def agy_output(status='SUCCESS', turns=0, tokens=0, data=AGY_DATA):
    return json.dumps({'status': status, 'num_turns': turns, 'usage': {'total_tokens': tokens},
                       'command': {'name': 'usage', 'data': data}})


class AgyServeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        for p in (patch.object(s, 'HOME', self.home), patch.object(s, 'ROOT', self.home / 'switch')):
            p.start(); self.addCleanup(p.stop)
        log = self.home / '.gemini/antigravity-cli/log'
        log.mkdir(parents=True)
        (log / 'cli-1.log').write_text('I1124 applyAuthResult: email=me@example.com, tier=x\n')
        self.now = FETCHED
        self.calls, self.outputs = [], []
        self.binary = '/fake/agy'
        p = patch.object(serve.AgyService, 'binary', lambda _self: self.binary)
        p.start(); self.addCleanup(p.stop)

    def run_agy(self, cmd, **kwargs):
        self.calls.append((cmd, kwargs))
        out = self.outputs.pop(0) if self.outputs else (1, agy_output())
        if isinstance(out, Exception):
            raise out
        return MagicMock(returncode=out[0], stdout=out[1], stderr='')

    def service(self, interval=300):
        return serve.AgyService(s, interval, clock=lambda: self.now, run=self.run_agy)

    def fresh_round(self):
        (s.ROOT / 'agy-refresh.json').unlink(missing_ok=True)

    def test_mapping_and_success_despite_exit_1(self):
        service = self.service()
        self.assertEqual(service.refresh(), 'ok')                  # fake agy exits 1 with a SUCCESS body
        cmd, kwargs = self.calls[0]
        self.assertEqual(cmd, ['/fake/agy', '-p', '/quota', '--output-format', 'json', '--print-timeout', '40s'])
        self.assertLessEqual(kwargs['timeout'], 45)
        self.assertTrue(Path(kwargs['cwd']).name.startswith('cus-agy-'))
        self.assertFalse(Path(kwargs['cwd']).exists())               # temporary empty workdir removed
        payload = service.snapshot()
        self.assertEqual(payload['accounts'], [
            {'id': 'agy-gemini', 'provider': 'antigravity', 'name': 'Antigravity Gemini · me@example.com', 'windows': [
                {'label': '7d', 'window_minutes': 10080, 'used_percent': 0, 'resets_at': '2026-12-01T12:25:58Z'},
                {'label': '5h', 'window_minutes': 300, 'used_percent': 58, 'resets_at': '2026-11-24T17:25:58Z'}],
             'sampled_at': '2026-11-24T13:43:20Z'},
            {'id': 'agy-claude-gpt', 'provider': 'antigravity', 'name': 'Antigravity Claude/GPT · me@example.com', 'windows': [
                {'label': '7d', 'window_minutes': 10080, 'used_percent': 0, 'resets_at': '2026-12-01T14:56:11Z'},
                {'label': '5h', 'window_minutes': 300, 'used_percent': 100, 'resets_at': '2026-11-24T19:56:11Z'}],  # clamped
             'sampled_at': '2026-11-24T13:43:20Z'}])
        self.assertEqual(payload['generated_at'], '2026-11-24T13:43:20Z')
        self.assertEqual(serve.agy_group('Some New models'), ('some-new', 'Some New'))
        logs = self.home / '.gemini/antigravity-cli/log'
        (logs / 'cli-1.log').unlink()
        self.assertIsNone(serve.agy_email(self.home))                # no email -> name without it
        self.assertEqual(serve.agy_accounts({'fetched_at': FETCHED, 'groups': AGY_DATA['groups']}, False)[0]['name'], 'Antigravity Gemini')

    def test_success_requires_status_zero_turns_zero_tokens(self):
        self.assertEqual(serve.agy_parse('noise\n' + agy_output()), AGY_DATA['groups'])
        for bad in (agy_output(status='ERROR'), agy_output(turns=1), agy_output(tokens=12), agy_output(data={}),
                    'not json', ''):
            with self.assertRaises(ValueError):
                serve.agy_parse(bad)

    def test_failure_marks_stale_and_backs_off(self):
        service = self.service()
        self.outputs = [(0, agy_output())]
        service.refresh()
        waits = []
        self.outputs = [(1, agy_output(turns=1)), subprocess.TimeoutExpired('agy', 45), (0, 'garbage'), (1, ''), (0, agy_output(status='X')), (1, '')]
        for _ in range(6):
            self.fresh_round()
            self.now = max(self.now, service.retry_at)
            self.assertEqual(service.refresh(), 'ok')
            waits.append(service.retry_at - self.now)
        self.assertEqual(waits, [300, 600, 1200, 2400, 3600, 3600])
        accounts = service.snapshot()['accounts']
        self.assertEqual(len(accounts), 2)                           # last good data kept, marked stale
        self.assertTrue(all(a['stale'] for a in accounts))
        self.fresh_round()
        self.now = service.retry_at - 1
        self.assertEqual(service.refresh(), 'backoff')
        self.assertEqual(len(self.calls), 7)
        self.now += 1
        service.refresh()                                            # recovers on success
        self.assertEqual((service.failures, service.retry_at), (0, 0))
        self.assertNotIn('stale', service.build()['accounts'][0])
        self.now += 601                                              # older than two intervals
        self.assertTrue(service.build()['accounts'][0]['stale'])

    def test_min_interval_and_single_flight(self):
        service = self.service()
        self.assertEqual(service.refresh(), 'ok')
        self.assertEqual(service.refresh(), 'recent')
        self.assertEqual(self.service().refresh(), 'recent')         # restarted process waits too
        self.assertEqual(len(self.calls), 1)
        self.assertGreater(service.next_wait(), 290)
        self.fresh_round()
        with s.query_round(0, 'agy') as skipped:                     # another process holds the agy lock
            self.assertIsNone(skipped)
            self.assertEqual(service.refresh(), 'busy')
        gate, started = threading.Event(), threading.Event()
        def slow(cmd, **kwargs):
            started.set(); gate.wait(5)
            return MagicMock(returncode=0, stdout=agy_output())
        service.run = slow
        self.fresh_round()
        first = threading.Thread(target=service.refresh); first.start()
        started.wait(5)
        self.assertEqual(service.refresh(), 'busy')
        gate.set(); first.join()
        self.assertEqual(s.last_query_round(), 0)                    # Claude /usage timestamp untouched

    def test_not_installed_returns_empty_and_never_runs(self):
        self.binary = None
        service = self.service()
        for _ in range(3):
            self.assertEqual(service.refresh(), 'missing')
        self.assertEqual(self.calls, [])
        self.assertEqual(service.next_wait(), 300)
        payload = service.snapshot()
        self.assertEqual((payload['accounts'], payload['cus']['agy_installed']), ([], False))

    def test_http_agy_usage_never_queries(self):
        agy = self.service()
        self.outputs = [(0, agy_output())]
        agy.refresh()
        self.calls.clear()
        usage = serve.UsageService(s, 300, clock=lambda: self.now)
        server = ThreadingHTTPServer(('127.0.0.1', 0), serve.handler(usage, agy))
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        url = f'http://127.0.0.1:{server.server_address[1]}'
        with patch('subprocess.run') as run, patch.object(s, 'refresh_rows') as rows:
            bodies = [json.loads(urllib.request.urlopen(url + '/agy-usage', timeout=5).read()) for _ in range(3)]
            claude = json.loads(urllib.request.urlopen(url + '/usage', timeout=5).read())
        run.assert_not_called(); rows.assert_not_called()
        self.assertEqual(self.calls, [])
        self.assertEqual([b['cus']['query_rounds'] for b in bodies], [1, 1, 1])
        self.assertEqual([a['id'] for a in bodies[0]['accounts']], ['agy-gemini', 'agy-claude-gpt'])
        self.assertTrue(all(a['provider'] == 'claude' for a in claude['accounts']))

if __name__ == '__main__':
    unittest.main()
