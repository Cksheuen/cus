"""Antigravity accounts for cus: agy CLI (sagyc) and Antigravity.app (sagy).

agy and the app's language server keep the Google login in one fixed keychain item (service gemini, account
antigravity) and offer no option to move it. Each extra account therefore runs under its own HOME: a mirror of the
real HOME with a private .gemini and a keychain search list that holds only that account's keychain. The official
client logs in and stores the token itself; cus never reads or writes that item. The real login keychain is left out
of the account's search list on purpose: with it present, agy's update-or-add write and logout would reach the
main account's item.
"""
import fcntl
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys

NATIVE = 'agy-native'
APP = Path('/Applications/Antigravity.app')
KEYCHAIN = 'cus-agy.keychain-db'
SECRET_SERVICE = 'subswitch-agy'  # each account keychain's random unlock password, kept in the real login keychain
SECURITY = '/usr/bin/security'
# Not linked from the real HOME: 'dir' is an own empty directory, 'file' is left to its owner to create,
# a dict is an own directory mirrored entry by entry except its keys.
PRIVATE = {'.gemini': 'dir', 'Library': {'Keychains': 'dir', 'Logs': 'dir', 'Preferences': {'com.apple.security.plist': 'file'}}}


def catalog(core):
    result = {NATIVE: {}}
    for key, value in core.read(core.ROOT / 'agy-providers.json', {}).items():
        core.valid_id(key)
        if key == NATIVE or not isinstance(value, dict):
            raise ValueError('Invalid Antigravity account entry: ' + key)
        result[key] = value
    return result


def selected(core):
    return core.read(core.ROOT / 'selection.json', {}).get('agy', NATIVE)


def select(core, pid):
    selection = core.read(core.ROOT / 'selection.json', {})
    selection['agy'] = pid
    core.write(core.ROOT / 'selection.json', selection)


def profile_dir(core, pid):
    return core.ROOT / 'agy' / pid


def home(core, pid):
    return core.HOME if pid == NATIVE else profile_dir(core, pid) / 'home'


def rows(core, providers):
    from cus_serve import agy_email
    current = selected(core)
    result = []
    for pid in providers:
        email = agy_email(home(core, pid))
        result.append({'id': pid, 'selected': pid == current, 'email': email,
                       'home': str(home(core, pid)), 'detail': email or '未登录或尚未启动'})
    return result


def mirror(real, fake, private):
    """Link every entry of real into fake except the private ones; drop links whose target disappeared."""
    fake.mkdir(parents=True, exist_ok=True, mode=0o700)
    for name, inner in private.items():
        path = fake / name
        if path.is_symlink():
            raise ValueError('Private path must not be a link: ' + str(path))
        if inner != 'file':
            path.mkdir(exist_ok=True, mode=0o700)
        if isinstance(inner, dict):
            mirror(real / name, path, inner)
    try:
        entries = list(real.iterdir())
    except OSError:
        entries = []
    for target in entries:
        link = fake / target.name
        if target.name not in private and not link.exists() and not link.is_symlink():
            link.symlink_to(target)
    for link in fake.iterdir():
        if link.is_symlink() and Path(os.readlink(link)) == real / link.name and not (real / link.name).exists():
            link.unlink()


def security(args, env=None, stdin=None):
    """Run /usr/bin/security; secrets go through stdin (interactive mode), never argv."""
    done = subprocess.run([SECURITY, *args], env=env, input=stdin, capture_output=True, text=True)
    if done.returncode != 0 or (stdin is not None and done.stderr.strip()):
        raise ValueError(f'security {args[0] if args else "-i"} failed for the Antigravity account keychain.')
    return done.stdout


def keychain(core, pid, fake):
    """Create on first use, then unlock and pin the account's keychain as the only user keychain under fake HOME."""
    env = {**os.environ, 'HOME': str(fake)}
    path = fake / 'Library/Keychains' / KEYCHAIN
    try:
        password = security(['find-generic-password', '-s', SECRET_SERVICE, '-a', pid, '-w'], env={**os.environ, 'HOME': str(core.HOME)}).strip()
    except ValueError:
        password = None
    if not path.exists():
        if not password:
            password = secrets.token_urlsafe(32)
            security(['-i'], env={**os.environ, 'HOME': str(core.HOME)},
                     stdin=f'add-generic-password -U -s {SECRET_SERVICE} -a {pid} -w "{password}"\n')
        security(['-i'], env=env, stdin=f'create-keychain -p "{password}" "{path}"\n')
        security(['set-keychain-settings', str(path)], env=env)  # no auto-lock timeout
    elif not password:
        raise ValueError(f'Unlock password for {pid} is missing from the login keychain ({SECRET_SERVICE}); the account keychain cannot be opened.')
    security(['-i'], env=env, stdin=f'unlock-keychain -p "{password}" "{path}"\n')
    security(['list-keychains', '-d', 'user', '-s', str(path)], env=env)
    security(['default-keychain', '-d', 'user', '-s', str(path)], env=env)


def prepare(core, pid):
    """Environment for this account's agy / app processes."""
    if pid == NATIVE:
        return {**os.environ, 'HOME': str(core.HOME)}
    fake = home(core, pid)
    with open(core.ROOT / 'provider-create.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        mirror(core.HOME, fake, PRIVATE)
        keychain(core, pid, fake)
    return {**os.environ, 'HOME': str(fake)}


def create(core, name=None):
    core.ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(core.ROOT / 'provider-create.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        providers = catalog(core)
        if name:
            pid = core.valid_id(name)
            if pid == 'new':
                raise ValueError('new is an action, not an account ID.')
        else:
            number = 1
            while f'agy-{number}' in providers or profile_dir(core, f'agy-{number}').exists():
                number += 1
            pid = f'agy-{number}'
        if pid in providers or profile_dir(core, pid).exists():
            raise ValueError('Antigravity account ID or directory already exists: ' + pid)
        profile_dir(core, pid).mkdir(parents=True, mode=0o700)
        extra = core.read(core.ROOT / 'agy-providers.json', {})
        extra[pid] = {}
        core.write(core.ROOT / 'agy-providers.json', extra)
        select(core, pid)
    return pid


def binary(core):
    found = shutil.which('agy') or (str(core.HOME / '.local/bin/agy') if (core.HOME / '.local/bin/agy').exists() else None)
    if not found:
        raise ValueError('agy executable not found on PATH.')
    return found


def run_cli(core, pid, args):
    command = [binary(core), *args]
    env = prepare(core, pid)
    return core.call(command, env)


def open_app(core, pid, args):
    if not APP.exists():
        raise ValueError('Antigravity.app not found in /Applications.')
    if pid == NATIVE:
        command = ['open', '-a', str(APP), *(['--args', *args] if args else [])]
    else:
        env = prepare(core, pid)
        data = profile_dir(core, pid) / 'app'
        data.mkdir(exist_ok=True, mode=0o700)
        # -n: a separate instance; Electron's single-instance lock is per --user-data-dir, so reopening focuses it.
        command = ['open', '-n', '-a', str(APP), '--env', 'HOME=' + env['HOME'], '--args', '--user-data-dir=' + str(data), *args]
    return subprocess.call(command)


def command(core, args, tail):
    """cus <list|use|run|app|login> -agy."""
    providers = catalog(core)
    if args.command not in ('list', 'use', 'run', 'app', 'login'):
        raise ValueError(f'{args.command} is not supported for -agy (list, use, run, app, login).')
    if tail and args.command not in ('run', 'app'):
        raise ValueError('Arguments after -- are supported only by run and app.')
    if args.command == 'list':
        table = rows(core, providers)
        if args.json:
            import json
            print(json.dumps(table, indent=2, ensure_ascii=False))
        else:
            for row in table:
                print(f"{'*' if row['selected'] else ' '} {row['id']:22} {row['detail']}")
        return 0
    pid = args.action or args.provider
    if args.command == 'use' and not pid:
        if not sys.stdin.isatty() or not sys.stdout.isatty() or os.environ.get('TERM', '') in ('', 'dumb'):
            raise ValueError('Noninteractive use requires --provider ID.')
        from cus_ui import select_provider
        pid = select_provider([dict(row, usage={'status': 'unsupported', 'windows': []}) for row in rows(core, providers)],
                              new_label='＋ new — 添加 Antigravity 账号')
        if pid is None:
            return 0
    if args.command == 'use' and pid == 'new':
        pid = create(core, args.name)
        prepare(core, pid)
        print(f'已创建并选中 {pid}。用 sagyc 或 sagy 启动后在 Antigravity 内完成 Google 登录；CLI 与 App 共用该账号的登录。')
        if sys.stdin.isatty() and sys.stdout.isatty():
            return run_cli(core, pid, [])
        return 0
    if args.command == 'login' and not pid:
        raise ValueError('--provider is required.')
    pid = pid or selected(core)
    if pid not in providers:
        raise ValueError('Unknown Antigravity account: ' + pid)
    if args.command == 'use':
        select(core, pid)
        print(f'Selected {pid} for new sagy / sagyc sessions. Running sessions are unchanged.')
        return 0
    if args.command == 'app':
        return open_app(core, pid, tail)
    if args.command == 'login':
        print(f'启动 {pid} 的 agy；未登录时 agy 会给出 Google 登录链接。登录完成后可直接退出。', flush=True)
    return run_cli(core, pid, tail)
