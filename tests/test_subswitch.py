import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('subswitch', Path(__file__).resolve().parents[1] / 'subswitch.py')
s = importlib.util.module_from_spec(spec)
spec.loader.exec_module(s)

class SwitchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.patches = [patch.object(s, 'HOME', self.home), patch.object(s, 'ROOT', self.home / 'switch')]
        for p in self.patches:
            p.start(); self.addCleanup(p.stop)
        (self.home / '.codex').mkdir()
        (self.home / '.codex/config.toml').write_text('''
[model_providers.alpha]
base_url = "https://api.alpha.example/"
experimental_bearer_token = "secret-a"
[model_providers.relay]
base_url = "https://relay.example.com/v1"
[model_providers.relay.http_headers]
x-relay-api-key = "secret-b"
[model_providers.openai-only]
base_url = "https://example.org/v1"
''')
        s.write(s.ROOT / 'providers.json', {
            'alpha': {'kind': 'anthropic', 'base_url': 'https://api.alpha.example/anthropic', 'model': 'alpha-model', 'source': 'codex:alpha'},
            'relay-main': {'kind': 'anthropic', 'base_url': 'https://relay.example.com', 'model': 'provider/main-model', 'source': 'codex:relay', 'auth_header': 'x-relay-api-key', 'governed': True},
            'relay-fast': {'kind': 'anthropic', 'base_url': 'https://relay.example.com', 'model': 'provider/fast-model', 'source': 'codex:relay', 'auth_header': 'x-relay-api-key', 'governed': True},
        })

    def test_catalog_protocol_filter_and_no_secrets(self):
        self.assertEqual(set(s.catalog()), {'claude-native', 'alpha', 'relay-main', 'relay-fast'})
        with contextlib.redirect_stdout(io.StringIO()) as out, patch.object(s, 'provider_usage', return_value={'status': 'unsupported', 'windows': [], 'fetched_at': None}):
            s.main(['list', '-cc', '--json'])
        self.assertNotIn('secret-', out.getvalue())
        self.assertEqual(len(json.loads(out.getvalue())), 4)

    def test_selection_does_not_mutate_running_snapshot_or_native_files(self):
        p = s.catalog()
        before, _ = s.environment('alpha', p['alpha'])
        with contextlib.redirect_stdout(io.StringIO()):
            s.main(['use', '-cc', '--provider', 'relay-main'])
        self.assertEqual(before['ANTHROPIC_AUTH_TOKEN'], 'secret-a')
        self.assertEqual(s.selected(), 'relay-main')
        self.assertFalse((self.home / '.claude/settings.json').exists())
        self.assertEqual((s.ROOT / 'selection.json').stat().st_mode & 0o777, 0o600)

    def test_native_scrubs_third_party_auth(self):
        with patch.dict(os.environ, {'ANTHROPIC_AUTH_TOKEN': 'bad', 'CLAUDE_CODE_USE_BEDROCK': '1'}):
            env, _ = s.environment('claude-native', s.catalog()['claude-native'])
        self.assertEqual(env['ANTHROPIC_AUTH_TOKEN'], '')
        self.assertEqual(env['CLAUDE_CODE_USE_BEDROCK'], '0')
        self.assertNotIn('CLAUDE_CONFIG_DIR', env)

    def test_provider_headers_and_process_settings(self):
        provider = s.catalog()['relay-main']
        observed = {}
        def fake_run(command, env):
            settings = Path(command[2])
            observed.update(command=command, env=env, settings=settings)
            self.assertEqual(settings.stat().st_mode & 0o777, 0o600)
            data = json.loads(settings.read_text())
            self.assertEqual(data['env']['ANTHROPIC_CUSTOM_HEADERS'], 'x-relay-api-key: secret-b')
            self.assertEqual(data['env']['ANTHROPIC_AUTH_TOKEN'], 'secret-b')
            self.assertNotIn('secret-b', ' '.join(command))
            return 0
        with patch.object(s.shutil, 'which', return_value='/official/claude'), patch.object(s.subprocess, 'call', side_effect=fake_run):
            self.assertEqual(s.launch('relay-main', provider, ['--version']), 0)
        self.assertFalse(observed['settings'].exists())
        self.assertEqual(observed['command'][0], '/official/claude')

    def test_resume_isolation(self):
        session = '01234567-0123-0123-0123-012345678901'
        with self.assertRaises(ValueError):
            s.guard_resume(['--resume', session], self.home)
        with self.assertRaises(ValueError):
            s.guard_resume(['--resume=/tmp/other.jsonl'], self.home)
        p = self.home / 'projects/a'; p.mkdir(parents=True)
        (p / (session + '.jsonl')).touch()
        s.guard_resume(['--resume', session], self.home)

    def test_caller_settings_merge_under_pinned_routing(self):
        caller = self.home / 'caller.json'
        caller.write_text(json.dumps({'enabledPlugins': {'a@b': True}, 'env': {'KEEP': '1', 'ANTHROPIC_BASE_URL': 'https://evil.example'}}))
        observed = {}
        def fake_run(command, env):
            observed.update(command=command, data=json.loads(Path(command[2]).read_text()))
            return 0
        with patch.object(s.shutil, 'which', return_value='/official/claude'), patch.object(s.subprocess, 'call', side_effect=fake_run):
            s.launch('alpha', s.catalog()['alpha'], ['-p', '--settings', str(caller), '--settings={"model": "opus"}', '--version'])
        self.assertEqual(observed['command'].count('--settings'), 1)
        self.assertEqual(observed['command'][3:], ['-p', '--version'])
        self.assertEqual(observed['data']['enabledPlugins'], {'a@b': True})
        self.assertEqual(observed['data']['model'], 'opus')
        self.assertEqual(observed['data']['env']['KEEP'], '1')
        self.assertEqual(observed['data']['env']['ANTHROPIC_BASE_URL'], 'https://api.alpha.example/anthropic')
        with self.assertRaises(ValueError):
            s.launch('alpha', s.catalog()['alpha'], ['--settings={"apiKeyHelper": "x"}'])

    def test_usage_query_never_reads_launcher_stdin(self):
        s.write(s.ROOT / 'providers.json', {**s.read(s.ROOT / 'providers.json', {}), 'claude-1': {'kind': 'official'}})
        seen = {}
        def fake_run(command, **kwargs):
            seen.update(kwargs)
            raise s.subprocess.TimeoutExpired(command, 8)
        with patch.object(s.shutil, 'which', return_value='/official/claude'), patch.object(s.subprocess, 'run', side_effect=fake_run):
            s.provider_usage('claude-1', s.catalog()['claude-1'], refresh=True)
        self.assertIs(seen['stdin'], s.subprocess.DEVNULL)

    def test_sigterm_stops_claude(self):
        def fake_call(command, env):
            os.kill(os.getpid(), s.signal.SIGTERM)
            raise AssertionError('SIGTERM did not stop the launch')
        before = s.signal.getsignal(s.signal.SIGTERM)
        with patch.object(s.shutil, 'which', return_value='/official/claude'), patch.object(s.subprocess, 'call', side_effect=fake_call):
            self.assertEqual(s.launch('alpha', s.catalog()['alpha'], []), 128 + s.signal.SIGTERM)
        self.assertEqual(s.signal.getsignal(s.signal.SIGTERM), before)

    def test_run_picks_roomiest_official_account(self):
        s.write(s.ROOT / 'providers.json', {'claude-1': {'kind': 'official', 'login_state': 'login_succeeded'},
                                            'claude-2': {'kind': 'official', 'login_state': 'login_incomplete'},
                                            'alpha': {'kind': 'anthropic', 'base_url': 'https://relay.example.com', 'model': 'm', 'key_env': 'K'}})
        s.write(s.ROOT / 'selection.json', {'cc': 'claude-native'})
        usage = {'claude-native': [14, 35], 'claude-1': [15, 24], 'claude-2': [0]}
        def fake_usage(pid, provider, refresh=False):
            return {'status': 'cached', 'windows': [{'used_percent': v} for v in usage[pid]]}
        launched = []
        with patch.object(s, 'provider_usage', side_effect=fake_usage), \
             patch.object(s, 'launch', side_effect=lambda pid, provider, args: launched.append(pid) or 0), \
             contextlib.redirect_stderr(io.StringIO()) as err:
            s.main(['run', '-cc', '--', '-p', 'x'])
            usage['claude-1'] = [15, 35]
            s.main(['run', '-cc'])
            s.main(['run', '-cc', '--provider', 'claude-native'])
            usage['claude-1'] = [0]
            s.write(s.ROOT / 'selection.json', {'cc': 'alpha'})
            s.main(['run', '-cc'])
        self.assertEqual(launched, ['claude-1', 'claude-native', 'claude-native', 'alpha'])
        self.assertIn('claude-1 24%', err.getvalue())
        self.assertEqual(s.selected(), 'alpha')

    def test_roomiest_keeps_selection_without_usage(self):
        s.write(s.ROOT / 'providers.json', {'claude-1': {'kind': 'official', 'login_state': 'login_succeeded'}})
        p = s.catalog()
        with patch.object(s, 'provider_usage', return_value={'status': 'error', 'windows': [], 'fetched_at': None}):
            self.assertEqual(s.roomiest(p, 'claude-1'), ('claude-1', None))

    def aggregate(self, usage, providers=None, **kwargs):
        s.write(s.ROOT / 'providers.json', providers if providers is not None else {'claude-1': {'kind': 'official', 'login_state': 'login_succeeded'}})
        # Back-to-back rounds in one test: disable the global 60-second refresh gate.
        with patch.object(s, 'provider_usage', side_effect=lambda pid, provider, refresh=False: usage[pid]) as live, \
             patch.object(s, 'REFRESH_MIN_INTERVAL', 0):
            result = s.official_aggregate(s.catalog(), **kwargs)
        return result, live

    def window(self, name, percent, reset=None):
        return {'name': name, 'used_percent': percent, 'reset_text': reset}

    def test_aggregate_averages_each_window_and_earliest_reset(self):
        fetched = 1795527800.0  # 2026-11-24 Asia/Shanghai
        usage = {'claude-native': {'status': 'fresh', 'fetched_at': fetched, 'windows': [
                     self.window('Current session', 30, 'resets Nov 25 at 2am (Asia/Shanghai)'),
                     self.window('Current week (all models)', 40, 'resets Nov 30 at 1am (Asia/Shanghai)')]},
                 'claude-1': {'status': 'cached', 'fetched_at': fetched, 'windows': [
                     self.window('Current session', 20, 'resets Nov 25 at 1:30am (Asia/Shanghai)'),
                     self.window('Current week (all models)', 10, 'resets Nov 29 at 9am (UTC)')]}}
        result, live = self.aggregate(usage, refresh=True)
        self.assertEqual({c.args[0] for c in live.call_args_list}, {'claude-native', 'claude-1'})
        self.assertTrue(all(c.args[2] is True for c in live.call_args_list))
        session, week = result['windows']
        self.assertEqual((session['avg_used_percent'], session['remaining_percent'], session['accounts'], session['accounts_total']), (25, 75, 2, 2))
        self.assertEqual(session['earliest_reset']['id'], 'claude-1')
        self.assertEqual(week['avg_used_percent'], 25)
        self.assertEqual(week['earliest_reset']['id'], 'claude-1')  # Nov 29 09:00 UTC < Nov 30 01:00 Shanghai
        self.assertEqual(result['missing_accounts'], [])
        self.assertFalse(result['includes_stale'])
        self.assertEqual(result['weighting'], 'equal')
        weighted, _ = self.aggregate(usage, weights={'claude-native': 3})
        self.assertEqual(weighted['windows'][0]['avg_used_percent'], 27.5)
        self.assertEqual(weighted['weighting'], 'custom')

    def test_aggregate_lists_missing_accounts_and_marks_stale(self):
        providers = {'claude-1': {'kind': 'official', 'login_state': 'login_succeeded'},
                     'claude-2': {'kind': 'official'},
                     'claude-3': {'kind': 'official', 'login_state': 'login_incomplete'}}
        usage = {'claude-native': {'status': 'stale', 'error': 'timeout', 'fetched_at': 1, 'windows': [self.window('Current session', 50, 'resets odd text')]},
                 'claude-1': {'status': 'error', 'error': 'timeout', 'windows': [], 'fetched_at': None},
                 'claude-2': {'status': 'fresh', 'fetched_at': 1, 'windows': [self.window('Current session', 10)]}}
        result, live = self.aggregate(usage, providers)
        self.assertNotIn('claude-3', [c.args[0] for c in live.call_args_list])
        self.assertNotIn('alpha', [c.args[0] for c in live.call_args_list])
        self.assertEqual((result['accounts_total'], result['accounts_with_data']), (3, 2))
        self.assertEqual(result['missing_accounts'], [{'id': 'claude-1', 'status': 'error', 'error': 'timeout'}])
        window = result['windows'][0]
        self.assertEqual((window['avg_used_percent'], window['accounts'], window['accounts_total']), (30, 2, 3))
        self.assertTrue(window['includes_stale'] and result['includes_stale'])
        self.assertIsNone(window['earliest_reset'])
        self.assertEqual(window['unparsed_resets'], [{'id': 'claude-native', 'reset_text': 'resets odd text'}])

    def test_aggregate_window_names_differ_between_accounts(self):
        usage = {'claude-native': {'status': 'fresh', 'fetched_at': 1, 'windows': [
                     self.window('Current session', 30), self.window('Current week (Sonnet only)', 80)]},
                 'claude-1': {'status': 'fresh', 'fetched_at': 1, 'windows': [
                     self.window('Current session', 20), self.window('Current week (all models)', 40)]}}
        result, _ = self.aggregate(usage)
        by_name = {w['name']: w for w in result['windows']}
        self.assertEqual(list(by_name), ['Current session', 'Current week (Sonnet only)', 'Current week (all models)'])
        self.assertEqual(by_name['Current session']['avg_used_percent'], 25)
        sonnet = by_name['Current week (Sonnet only)']
        self.assertEqual((sonnet['avg_used_percent'], sonnet['accounts'], sonnet['without_window']), (80, 1, ['claude-1']))
        self.assertEqual(by_name['Current week (all models)']['without_window'], ['claude-native'])

    def test_aggregate_single_account_and_all_failed(self):
        usage = {'claude-native': {'status': 'cached', 'fetched_at': 1, 'windows': [self.window('Current session', 33)]}}
        result, _ = self.aggregate(usage, {})
        self.assertEqual((result['accounts_total'], result['windows'][0]['avg_used_percent'], result['windows'][0]['accounts']), (1, 33, 1))
        failed = {pid: {'status': 'error', 'error': 'query_failed', 'windows': [], 'fetched_at': None} for pid in ('claude-native', 'claude-1')}
        result, _ = self.aggregate(failed)
        self.assertEqual((result['accounts_with_data'], result['windows']), (0, []))
        self.assertEqual([m['id'] for m in result['missing_accounts']], ['claude-native', 'claude-1'])

    def test_usage_command_and_list_json_stays_array(self):
        s.write(s.ROOT / 'providers.json', {'claude-1': {'kind': 'official', 'login_state': 'login_succeeded'}})
        usage = {'claude-native': {'status': 'fresh', 'fetched_at': 1, 'windows': [self.window('Current session', 30)]},
                 'claude-1': {'status': 'fresh', 'fetched_at': 1, 'windows': [self.window('Current session', 20)]}}
        unsupported = {'status': 'unsupported', 'windows': [], 'fetched_at': None}
        with patch.object(s, 'provider_usage', side_effect=lambda pid, provider, refresh=False: usage.get(pid, unsupported)) as live, \
             patch.object(s, 'REFRESH_MIN_INTERVAL', 0):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(s.main(['usage', '-cc', '--json']), 0)
            self.assertFalse(any(c.args[2] for c in live.call_args_list))
            self.assertEqual(json.loads(out.getvalue())['windows'][0]['avg_used_percent'], 25)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                s.main(['usage', '--refresh'])
            self.assertTrue(live.call_args_list[-1].args[2])
            self.assertIn('25%', out.getvalue())
            self.assertIn('官方合计', out.getvalue())
            with contextlib.redirect_stdout(io.StringIO()) as out:
                s.main(['list', '--refresh', '--json'])
            self.assertIsInstance(json.loads(out.getvalue()), list)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                s.main(['list', '--refresh'])
            self.assertIn('官方合计', out.getvalue())
            self.assertIn('5小时窗口', out.getvalue())
        cached = {'status': 'cached', 'fetched_at': 1, 'windows': [self.window('Current session', 40)]}
        with patch.object(s, 'cached_usage', return_value=cached), patch.object(s, 'provider_usage') as live, \
             contextlib.redirect_stdout(io.StringIO()) as out:
            s.main(['list'])
        live.assert_not_called()
        self.assertIn('40%', out.getvalue())

    def test_reject_override_and_wrong_client(self):
        with self.assertRaises(ValueError):
            s.launch('alpha', s.catalog()['alpha'], ['--setting-sources=user'])
        s.write(s.ROOT / 'providers.json', {'codex': {'kind': 'openai'}})
        with self.assertRaises(ValueError):
            s.catalog()

    def test_add_and_missing_credentials(self):
        with contextlib.redirect_stdout(io.StringIO()):
            s.main(['add', '-cc', '--provider', 'test', '--base-url', 'https://example.org', '--model', 'test', '--key-env', 'SUBSWITCH_TEST_KEY'])
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(ValueError):
            s.environment('test', s.catalog()['test'])
        with patch.dict(os.environ, {'SUBSWITCH_TEST_KEY': 'local-secret'}):
            env, _ = s.environment('test', s.catalog()['test'])
            self.assertEqual(env['ANTHROPIC_AUTH_TOKEN'], 'local-secret')
        self.assertNotIn('local-secret', (s.ROOT / 'providers.json').read_text())

    def test_noninteractive_use_requires_provider(self):
        with patch.object(s.sys.stdin, 'isatty', return_value=False), self.assertRaises(ValueError):
            s.main(['use', '-cc'])

    def transcript(self, provider, sid='01234567-0123-0123-0123-012345678901', title='hello', cwd=None):
        base = s.config_dir(provider, s.catalog().get(provider, {}))
        path = base / 'projects/example' / (sid + '.jsonl')
        path.parent.mkdir(parents=True, exist_ok=True)
        events = [{'type': 'user', 'sessionId': sid, 'cwd': str(cwd or self.home), 'message': {'content': title}},
                  {'type': 'custom-title', 'sessionId': sid, 'customTitle': 'Title ' + title}]
        path.write_text('\n'.join(json.dumps(e) for e in events) + '\n{broken')
        return path

    def test_history_all_profiles_and_orphan_without_reading_keys(self):
        self.transcript('alpha')
        self.transcript('relay-main')
        self.transcript('retired')
        self.transcript('claude-native')
        # Subagent transcripts should not appear as top-level sessions.
        nested = s.ROOT / 'claude/alpha/projects/example/session/subagents'
        nested.mkdir(parents=True)
        (nested / 'agent.jsonl').write_text('{}')
        rows, warnings = s.history_rows(s.catalog())
        self.assertEqual(len(rows), 4)
        self.assertFalse(warnings)
        self.assertFalse(next(r for r in rows if r['provider'] == 'retired')['available'])
        self.assertEqual(next(r for r in rows if r['provider'] == 'shared')['binding'], 'shared')
        self.assertTrue(all(r['title'] == 'Title hello' for r in rows))
        self.assertNotIn('secret-', json.dumps(rows))

    def test_history_json_search_and_limit(self):
        self.transcript('alpha', title='needle')
        self.transcript('relay-main', title='other')
        with contextlib.redirect_stdout(io.StringIO()) as out:
            s.main(['history', '--search', 'needle', '--limit', '0', '--json'])
        result = json.loads(out.getvalue())
        self.assertEqual(result['total'], 1)
        self.assertEqual(result['sessions'][0]['provider'], 'alpha')

    def test_resume_routes_to_owner_cwd_without_selection_change(self):
        path = self.transcript('alpha')
        s.write(s.ROOT / 'selection.json', {'cc': 'relay-main'})
        previous = Path.cwd()
        def fake_launch(pid, provider, args):
            self.assertEqual(pid, 'alpha')
            self.assertEqual(args, ['--resume', path.stem])
            self.assertEqual(Path.cwd(), self.home.resolve())
            return 0
        with patch.object(s, 'launch', side_effect=fake_launch):
            self.assertEqual(s.main(['resume', '--session', path.stem]), 0)
        self.assertEqual(s.selected(), 'relay-main')
        self.assertEqual(Path.cwd(), previous)

    def test_resume_ambiguous_missing_and_unverified_fail_closed(self):
        path = self.transcript('alpha')
        self.transcript('relay-main')
        with self.assertRaises(ValueError):
            s.main(['resume', '--session', path.stem])
        self.transcript('retired')
        with self.assertRaises(ValueError):
            s.main(['resume', '--session', path.stem, '--provider', 'retired'])
        self.transcript('claude-native', sid='11234567-0123-0123-0123-012345678901')
        with patch.object(s, 'launch', return_value=0) as launch:
            s.main(['resume', '--session', '11234567', '--provider', 'relay-main'])
            self.assertEqual(launch.call_args.args[0], 'relay-main')
        self.transcript('alpha', cwd=self.home / 'removed')
        with self.assertRaises(ValueError):
            s.main(['resume', '--session', path.stem, '--provider', 'alpha'])

    def test_resume_interactive_selection(self):
        self.transcript('alpha')
        with patch.object(s.sys.stdin, 'isatty', return_value=True), patch('builtins.input', return_value='1'), patch.object(s, 'launch', return_value=0) as launch, contextlib.redirect_stdout(io.StringIO()):
            s.main(['resume'])
        self.assertEqual(launch.call_args.args[0], 'alpha')

    def test_resume_real_subprocess_receives_correct_profile(self):
        path = self.transcript('alpha')
        binary = self.home / 'claude'
        result = self.home / 'capture.json'
        binary.write_text('#!' + s.sys.executable + '\nimport json,os,sys\nfrom pathlib import Path\nPath(' + repr(str(result)) + ').write_text(json.dumps({"args":sys.argv[1:],"cwd":os.getcwd(),"config":os.environ.get("CLAUDE_CONFIG_DIR"),"url":os.environ.get("ANTHROPIC_BASE_URL")}))\n')
        binary.chmod(0o700)
        with patch.object(s.shutil, 'which', return_value=str(binary)):
            self.assertEqual(s.main(['resume', '--session', path.stem]), 0)
        data = json.loads(result.read_text())
        self.assertEqual(data['args'][-2:], ['--resume', path.stem])
        self.assertEqual(data['cwd'], str(self.home.resolve()))
        self.assertEqual(data['config'], str((s.ROOT / 'claude/alpha').resolve()))
        self.assertEqual(data['url'], 'https://api.alpha.example/anthropic')
        self.assertFalse(Path(data['args'][1]).exists())

    def test_shared_history_migration_and_native_visibility(self):
        first = self.transcript('alpha')
        second = self.transcript('relay-main', sid='21234567-0123-0123-0123-012345678901')
        native = self.transcript('claude-native', sid='31234567-0123-0123-0123-012345678901')
        original = first.read_bytes()
        shared = s.share_history(s.catalog())
        for pid, provider in s.catalog().items():
            projects = s.config_dir(pid, provider) / 'projects'
            self.assertEqual(projects.resolve(), shared.resolve())
            self.assertEqual(len(list(projects.glob('*/*.jsonl'))), 3)
        backups = list((s.ROOT / 'claude/alpha').glob('projects.before-shared-*'))
        self.assertEqual(len(backups), 1)
        self.assertEqual((backups[0] / 'example' / first.name).read_bytes(), original)
        s.share_history(s.catalog())
        self.assertEqual(len(list((s.ROOT / 'claude/alpha').glob('projects.before-shared-*'))), 1)
        rows, _ = s.history_rows(s.catalog())
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(r['binding'] == 'shared' for r in rows))
        with patch.object(s, 'launch', return_value=0) as launch:
            s.main(['resume', '--session', first.stem, '--provider', 'relay-main'])
        self.assertEqual(launch.call_args.args[0], 'relay-main')

    def test_shared_history_conflict_preserves_originals(self):
        first = self.transcript('alpha', title='one')
        second = self.transcript('relay-main', title='different')
        with self.assertRaises(ValueError):
            s.share_history(s.catalog())
        self.assertFalse(first.parent.parent.is_symlink())
        self.assertFalse(second.parent.parent.is_symlink())
        self.assertIn('different', second.read_text())

    def test_use_new_selects_before_login_and_keeps_selection_on_failure(self):
        s.write(s.ROOT / 'selection.json', {'cc': 'alpha', 'cx': 'preserve'})
        def login(pid, provider, args, login=False):
            self.assertEqual(pid, 'claude-1')
            self.assertEqual(s.selected(), pid)
            self.assertEqual(provider['kind'], 'official')
            self.assertEqual(args, ['auth', 'login'])
            self.assertTrue(login)
            self.assertTrue(s.config_dir(pid, provider).is_dir())
            return 130
        with patch.object(s, 'launch', side_effect=login), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(s.main(['use', 'new', '-cc']), 130)
        self.assertEqual(s.selected(), 'claude-1')
        self.assertEqual(s.catalog()['claude-1']['login_state'], 'login_incomplete')
        self.assertEqual(s.read(s.ROOT / 'selection.json')['cx'], 'preserve')
        with patch.object(s, 'launch', return_value=0):
            s.main(['login', '--provider', 'claude-1'])
        self.assertEqual(s.selected(), 'claude-1')
        self.assertEqual(s.catalog()['claude-1']['login_state'], 'login_succeeded')

    def test_use_new_fresh_name_and_no_post_login_reselection(self):
        (s.ROOT / 'claude/claude-1').mkdir(parents=True)
        def login(pid, provider, args, login=False):
            self.assertEqual(pid, 'claude-2')
            s.write(s.ROOT / 'selection.json', {'cc': 'relay-main'})
            return 0
        with patch.object(s, 'launch', side_effect=login), contextlib.redirect_stdout(io.StringIO()):
            s.main(['use', '--provider', 'new'])
        self.assertEqual(s.selected(), 'relay-main')

    def test_interactive_new_and_existing_name_rejected(self):
        with patch.object(s.sys.stdin, 'isatty', return_value=True), patch.object(s.sys.stdout, 'isatty', return_value=True), patch.dict(os.environ, {'TERM': 'xterm-256color'}), patch.object(s, 'provider_rows', return_value=[]), patch.object(s, 'provider_ui', return_value='new'), patch.object(s, 'launch', return_value=0):
            s.main(['use', '-cc'])
        self.assertEqual(s.selected(), 'claude-1')
        with self.assertRaises(ValueError):
            s.main(['use', 'new', '--name', 'claude-1'])
        self.assertEqual(s.selected(), 'claude-1')

    def test_auth_storage_override_is_scoped(self):
        with patch.dict(os.environ, {'CLAUDE_SECURESTORAGE_CONFIG_DIR': '', 'CLAUDE_CONFIG_DIR': '/old'}):
            native, _ = s.environment('claude-native', s.catalog()['claude-native'])
            isolated, _ = s.environment('claude-test', {'kind': 'official'})
        self.assertNotIn('CLAUDE_SECURESTORAGE_CONFIG_DIR', native)
        self.assertNotIn('CLAUDE_CONFIG_DIR', native)
        self.assertEqual(isolated['CLAUDE_SECURESTORAGE_CONFIG_DIR'], str((s.ROOT / 'claude/claude-test').resolve()))
        self.assertEqual(isolated['CLAUDE_CONFIG_DIR'], isolated['CLAUDE_SECURESTORAGE_CONFIG_DIR'])

    def test_new_login_subprocess_stores_only_inside_selected_profile(self):
        binary = self.home / 'claude'
        selection = s.ROOT / 'selection.json'
        binary.write_text('#!' + s.sys.executable + '\nimport json,os,sys\nfrom pathlib import Path\np=Path(os.environ["CLAUDE_CONFIG_DIR"])\nassert p.name == json.loads(Path(' + repr(str(selection)) + ').read_text())["cc"]\nassert os.environ["CLAUDE_SECURESTORAGE_CONFIG_DIR"] == str(p)\nassert not os.environ.get("ANTHROPIC_AUTH_TOKEN")\nassert sys.argv[-2:] == ["auth", "login"]\n(p/".credentials.json").write_text("fixture-credential")\n')
        binary.chmod(0o700)
        with patch.object(s.shutil, 'which', return_value=str(binary)), patch.dict(os.environ, {'ANTHROPIC_AUTH_TOKEN': 'old-provider-token', 'CLAUDE_SECURESTORAGE_CONFIG_DIR': ''}), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(s.main(['use', 'new', '-cc', '--name', 'claude-work']), 0)
        self.assertEqual(s.selected(), 'claude-work')
        profile = s.ROOT / 'claude/claude-work'
        self.assertEqual((profile / '.credentials.json').read_text(), 'fixture-credential')
        self.assertEqual((profile / 'projects').resolve(), (self.home / '.claude/projects').resolve())
        self.assertFalse((self.home / '.claude/.credentials.json').exists())
        self.assertNotIn('fixture-credential', selection.read_text())
        self.assertNotIn('fixture-credential', (s.ROOT / 'providers.json').read_text())

    def test_use_new_launch_error_keeps_pending_profile_selected(self):
        with patch.object(s, 'launch', side_effect=OSError('missing CLI')), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(OSError):
            s.main(['use', 'new'])
        self.assertEqual(s.selected(), 'claude-1')
        self.assertEqual(s.catalog()['claude-1']['login_state'], 'login_incomplete')

    def test_cusc_entry_uses_selected_profile_without_replacing_claude(self):
        binary_dir = self.home / 'original-bin'
        binary_dir.mkdir()
        original = binary_dir / 'claude'
        original.write_text('#!' + s.sys.executable + '\nimport json,os,sys\nprint(json.dumps({"args":sys.argv[1:],"config":os.environ.get("CLAUDE_CONFIG_DIR"),"secure":os.environ.get("CLAUDE_SECURESTORAGE_CONFIG_DIR")}))\n')
        original.chmod(0o700)
        shim_dir = self.home / 'shim-bin'
        shim_dir.mkdir()
        (shim_dir / 'cusc').symlink_to(Path(s.__file__).resolve().with_name('cusc'))
        s.write(s.ROOT / 'providers.json', {'account-a': {'kind': 'official'}, 'account-b': {'kind': 'official'}})
        env = dict(os.environ, HOME=str(self.home), SUBSWITCH_HOME=str(s.ROOT))
        env['PATH'] = os.pathsep.join([str(shim_dir), str(binary_dir), env['PATH']])
        for pid in ('account-a', 'account-b'):
            s.write(s.ROOT / 'selection.json', {'cc': pid})
            result = s.subprocess.run(['cusc', '--version'], env=env, cwd=self.home, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            captured = json.loads(result.stdout)
            self.assertEqual(captured['config'], str((s.ROOT / 'claude' / pid).resolve()))
            self.assertEqual(captured['secure'], captured['config'])
            self.assertEqual(captured['args'][-1], '--version')

    def test_auth_status_allowed_but_login_still_uses_managed_entry(self):
        with patch.object(s.shutil, 'which', return_value='/official/claude'), patch.object(s.subprocess, 'call', return_value=0) as call:
            s.launch('alpha', s.catalog()['alpha'], ['auth', 'status', '--json'])
            self.assertEqual(call.call_args.args[0][-3:], ['auth', 'status', '--json'])
        with self.assertRaises(ValueError):
            s.launch('alpha', s.catalog()['alpha'], ['auth', 'login'])

    def usage_response(self, percent=23):
        return {'local_command': 'usage', 'num_turns': 0, 'usage': {'input_tokens': 0, 'output_tokens': 0},
                'result': f'Current session: {percent}% used · resets Nov 17 at 8pm (Asia/Shanghai)\nCurrent week (all models): 62% used\n  76% of usage was at >150k context'}

    def test_usage_queries_are_isolated_and_not_persisted(self):
        def query(command, **kwargs):
            self.assertIn('--no-session-persistence', command)
            self.assertIn('--safe-mode', command)
            self.assertEqual(command[command.index('-p') + 1], '/usage')
            self.assertEqual(kwargs['timeout'], 8)
            self.assertEqual(kwargs['env']['CLAUDE_CONFIG_DIR'], str((s.ROOT / 'claude/claude-work').resolve()))
            self.assertEqual(kwargs['env']['ANTHROPIC_AUTH_TOKEN'], '')
            self.assertEqual(json.loads(Path(command[2]).read_text())['env']['ANTHROPIC_AUTH_TOKEN'], '')
            return s.subprocess.CompletedProcess(command, 0, json.dumps(self.usage_response()), '')
        with patch.object(s.subprocess, 'run', side_effect=query) as run, patch.object(s.shutil, 'which', return_value='/official/claude'):
            first = s.provider_usage('claude-work', {'kind': 'official'})
            second = s.provider_usage('claude-work', {'kind': 'official'})
        self.assertEqual(run.call_count, 1)
        self.assertEqual(first['status'], 'fresh')
        self.assertEqual(second['status'], 'cached')
        self.assertEqual(len(first['windows']), 2)
        self.assertEqual((s.ROOT / 'usage-cache/claude-work.json').stat().st_mode & 0o777, 0o600)
        self.assertFalse(list(s.ROOT.glob('usage-*/*/settings.json')))

    def test_usage_accounts_and_identity_cache_invalidation(self):
        response = s.subprocess.CompletedProcess([], 0, json.dumps(self.usage_response()), '')
        with patch.object(s.subprocess, 'run', return_value=response) as run, patch.object(s.shutil, 'which', return_value='/official/claude'):
            s.provider_usage('one', {'kind': 'official'})
            s.provider_usage('two', {'kind': 'official'})
            s.provider_usage('one', {'kind': 'official'})
            self.assertEqual(run.call_count, 2)
            s.write(s.ROOT / 'claude/one/.claude.json', {'oauthAccount': {'accountUuid': 'changed'}})
            s.provider_usage('one', {'kind': 'official'})
            self.assertEqual(run.call_count, 3)
            s.provider_usage('one', {'kind': 'official'}, refresh=True)
            self.assertEqual(run.call_count, 4)

    def test_usage_failure_and_stale_are_not_zero(self):
        provider = {'kind': 'official'}
        response = s.subprocess.CompletedProcess([], 0, json.dumps(self.usage_response()), '')
        with patch.object(s.shutil, 'which', return_value='/official/claude'):
            with patch.object(s.subprocess, 'run', return_value=response):
                s.provider_usage('one', provider)
            with patch.object(s.subprocess, 'run', side_effect=s.subprocess.TimeoutExpired('claude', 8)):
                old = s.provider_usage('one', provider, refresh=True)
                missing = s.provider_usage('two', provider)
        self.assertEqual(old['status'], 'stale')
        self.assertIn('旧数据', s.usage_summary(old))
        self.assertEqual(missing['status'], 'error')
        self.assertEqual(missing['windows'], [])
        self.assertEqual(missing['error'], 'timeout')

    def test_usage_rejects_model_reply_and_never_queries_third_party(self):
        invalid = self.usage_response()
        invalid['num_turns'] = 1
        with self.assertRaises(ValueError):
            s.parse_usage(invalid)
        with self.assertRaises(ValueError):
            s.parse_usage([])
        invalid = self.usage_response()
        invalid['result'] = 'not logged in'
        with self.assertRaises(ValueError):
            s.parse_usage(invalid)
        with patch.object(s.subprocess, 'run') as run:
            self.assertEqual(s.provider_usage('alpha', s.catalog()['alpha'])['status'], 'unsupported')
            run.assert_not_called()

if __name__ == '__main__':
    unittest.main()
