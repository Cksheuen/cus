import contextlib
import importlib.util
import io
import json
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tempfile
import unittest
from unittest.mock import patch

import cus_agy as a

spec = importlib.util.spec_from_file_location('subswitch', Path(__file__).resolve().parents[1] / 'subswitch.py')
s = importlib.util.module_from_spec(spec)
spec.loader.exec_module(s)


class AgyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name) / 'home'
        self.home.mkdir()
        for p in (patch.object(s, 'HOME', self.home), patch.object(s, 'ROOT', self.home / '.config/subswitch'), patch.dict(sys.modules, {'subswitch': s})):
            p.start(); self.addCleanup(p.stop)
        self.calls = []
        def security(args, env=None, stdin=None):
            self.calls.append((args, env and env['HOME'], stdin))
            if args[0] == 'find-generic-password':
                raise ValueError('missing')
            if stdin and 'create-keychain' in stdin:
                Path(stdin.split('"')[3]).write_text('keychain')
            return ''
        p = patch.object(a, 'security', side_effect=security)
        p.start(); self.addCleanup(p.stop)

    def main(self, *argv):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            result = s.main(list(argv))
        return result, out.getvalue()

    def test_use_new_creates_selects_and_keeps_cc_selection(self):
        s.write(s.ROOT / 'selection.json', {'cc': 'claude-native'})
        with patch.object(sys.stdin, 'isatty', return_value=False):
            self.assertEqual(self.main('use', 'new', '-agy')[0], 0)
            self.assertEqual(self.main('use', 'new', '-agy', '--name', 'agy-work')[0], 0)
        self.assertEqual(s.read(s.ROOT / 'selection.json'), {'cc': 'claude-native', 'agy': 'agy-work'})
        self.assertEqual(set(a.catalog(s)), {'agy-native', 'agy-1', 'agy-work'})
        with self.assertRaises(ValueError):
            a.create(s, 'agy-work')
        self.assertEqual(self.main('use', '-agy', '--provider', 'agy-native')[0], 0)
        self.assertEqual(a.selected(s), 'agy-native')
        rows = json.loads(self.main('list', '-agy', '--json')[1])
        self.assertEqual([r['id'] for r in rows if r['selected']], ['agy-native'])

    def test_mirror_links_real_home_but_keeps_private_paths(self):
        (self.home / '.gitconfig').write_text('x')
        (self.home / '.gemini/antigravity-cli').mkdir(parents=True)
        for d in ('Library/Keychains', 'Library/Logs', 'Library/Preferences', 'Library/Caches'):
            (self.home / d).mkdir(parents=True)
        (self.home / 'Library/Preferences/com.apple.security.plist').write_text('real')
        (self.home / 'Library/Preferences/com.example.plist').write_text('pref')
        fake = Path(self.home.parent / 'fake')
        a.mirror(self.home, fake, a.PRIVATE)
        self.assertEqual((fake / '.gitconfig').resolve(), (self.home / '.gitconfig').resolve())
        for private in ('.gemini', 'Library', 'Library/Keychains', 'Library/Logs', 'Library/Preferences'):
            self.assertTrue((fake / private).is_dir() and not (fake / private).is_symlink(), private)
        self.assertFalse((fake / '.gemini/antigravity-cli').exists())
        self.assertTrue((fake / 'Library/Caches').is_symlink())
        self.assertTrue((fake / 'Library/Preferences/com.example.plist').is_symlink())
        self.assertFalse((fake / 'Library/Preferences/com.apple.security.plist').exists())
        (self.home / '.gitconfig').unlink()
        (self.home / '.newrc').write_text('y')
        a.mirror(self.home, fake, a.PRIVATE)
        self.assertFalse((fake / '.gitconfig').is_symlink())
        self.assertTrue((fake / '.newrc').is_symlink())

    def test_prepare_keychain_secrets_only_on_stdin_and_login_keychain_left_out(self):
        pid = a.create(s, 'agy-1')
        env = a.prepare(s, pid)
        fake = a.home(s, pid)
        self.assertEqual(env['HOME'], str(fake))
        path = str(fake / 'Library/Keychains' / a.KEYCHAIN)
        password = next(c[2] for c in self.calls if c[2] and 'add-generic-password' in c[2]).split('"')[1]
        for args, _home, _stdin in self.calls:
            self.assertNotIn(password, ' '.join(args))
        store = next(c for c in self.calls if c[2] and 'add-generic-password' in c[2])
        self.assertEqual(store[1], str(self.home))  # unlock password lives in the real login keychain
        self.assertNotIn('gemini', store[2])
        searched = next(c for c in self.calls if c[0][0] == 'list-keychains')
        self.assertEqual((searched[0][-1], searched[1]), (path, str(fake)))
        self.assertEqual([c[0][0] for c in self.calls if c[2] is None][-2:], ['list-keychains', 'default-keychain'])
        self.assertTrue(any(c[2] and c[2].startswith('unlock-keychain') for c in self.calls))
        self.assertEqual(a.prepare(s, 'agy-native')['HOME'], str(self.home))

    def test_existing_keychain_without_password_refuses(self):
        pid = a.create(s, 'agy-1')
        keychains = a.home(s, pid) / 'Library/Keychains'
        keychains.mkdir(parents=True)
        (keychains / a.KEYCHAIN).write_text('keychain')
        with self.assertRaisesRegex(ValueError, 'missing'):
            a.prepare(s, pid)

    def test_run_passes_args_and_home(self):
        a.create(s, 'agy-1')
        with patch.object(a, 'binary', return_value='/bin/agy'), patch.object(s, 'call', return_value=0) as call:
            self.assertEqual(s.main(['run', '-agy', '--', '--resume', 'x']), 0)
        command, env = call.call_args.args
        self.assertEqual(command, ['/bin/agy', '--resume', 'x'])
        self.assertEqual(env['HOME'], str(a.home(s, 'agy-1')))

    def test_app_native_and_profile_commands(self):
        with patch.object(a, 'APP', self.home), patch.object(a.subprocess, 'call', return_value=0) as call:
            s.write(s.ROOT / 'selection.json', {'agy': 'agy-native'})
            s.main(['app', '-agy'])
            self.assertEqual(call.call_args.args[0], ['open', '-a', str(self.home)])
            a.create(s, 'agy-2')
            s.main(['app', '-agy', '--', '.'])
        command = call.call_args.args[0]
        self.assertEqual(command[:3], ['open', '-n', '-a'])
        self.assertIn('HOME=' + str(a.home(s, 'agy-2')), command)
        self.assertEqual(command[-2:], ['--user-data-dir=' + str(a.profile_dir(s, 'agy-2') / 'app'), '.'])

    def test_rejected_combinations(self):
        for argv in (['usage', '-agy'], ['list', '-agy', '-cc'], ['app'], ['run', '-agy', '--provider', 'nope'], ['list', '-agy', '--', 'x']):
            with self.assertRaises(ValueError, msg=argv):
                s.main(argv)
        (s.ROOT).mkdir(parents=True, exist_ok=True)
        s.write(s.ROOT / 'agy-providers.json', {'agy-native': {}})
        with self.assertRaises(ValueError):
            a.catalog(s)


if __name__ == '__main__':
    unittest.main()
