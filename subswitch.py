#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Select a provider, then launch the original Claude Code with fixed routing."""
import os
from pathlib import Path
import sys


def _ensure_venv():
    venv_py = Path(__file__).resolve().parent / '.venv' / 'bin' / 'python'
    if venv_py.exists() and Path(sys.executable).resolve() != venv_py.resolve() and not os.environ.get('CUS_NO_VENV_REEXEC'):
        os.environ['CUS_NO_VENV_REEXEC'] = '1'
        os.execv(str(venv_py), [str(venv_py), *sys.argv])


if __name__ == '__main__':
    _ensure_venv()

import argparse
import contextlib
import fcntl
import json
import re
import shutil
import signal
import subprocess
import tempfile
try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python <3.11 fallback
    tomllib = None
from urllib.parse import urlparse


HOME = Path.home()
ROOT = Path(os.environ.get('SUBSWITCH_HOME', HOME / '.config/subswitch'))
ROUTING = ('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_BASE_URL',
           'ANTHROPIC_CUSTOM_HEADERS', 'ANTHROPIC_MODEL', 'ANTHROPIC_SMALL_FAST_MODEL',
           'ANTHROPIC_DEFAULT_OPUS_MODEL', 'ANTHROPIC_DEFAULT_SONNET_MODEL',
           'ANTHROPIC_DEFAULT_HAIKU_MODEL', 'CLAUDE_CODE_SUBAGENT_MODEL',
           'CLAUDE_CODE_OAUTH_TOKEN', 'CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR',
           'CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR', 'CLAUDE_CODE_USE_BEDROCK',
           'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY',
           'ANTHROPIC_FOUNDRY_BASE_URL', 'ANTHROPIC_VERTEX_PROJECT_ID')


def read(path, default=None):
    return json.loads(path.read_text()) if path.exists() else default


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(data, f, indent=2)
            f.write('\n')
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def valid_id(value):
    if not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,63}', value):
        raise ValueError('Provider ID must contain lowercase letters, digits, _ or -.')
    return value


def catalog():
    result = {'claude-native': {'kind': 'official', 'config_dir': str(HOME / '.claude')}}
    for key, value in read(ROOT / 'providers.json', {}).items():
        valid_id(key)
        if key in result:
            raise ValueError('Custom provider shadows a built-in provider: ' + key)
        if value.get('kind') not in ('official', 'anthropic'):
            raise ValueError('Only Claude official or Anthropic-compatible providers are allowed.')
        result[key] = value
    return result


def selected():
    return read(ROOT / 'selection.json', {}).get('cc', 'claude-native')


def config_dir(pid, provider):
    return Path(provider.get('config_dir', ROOT / 'claude' / pid)).expanduser().resolve()


def governor_url_if_healthy(port=18672, timeout=0.05):
    """Return the loopback governor URL only when its health endpoint answers correctly."""
    if os.environ.get('CUS_GOVERNOR', '').strip().lower() in ('0', 'off', 'false'):
        return None
    import http.client
    connection = None
    try:
        port = int(port)
        if not 1 <= port <= 65535:
            return None
        connection = http.client.HTTPConnection('127.0.0.1', port, timeout=timeout)
        connection.request('GET', '/governor/health')
        response = connection.getresponse()
        payload = json.loads(response.read(4096))
        if response.status == 200 and isinstance(payload, dict) and payload.get('ok') is True and payload.get('service') == 'cus-governor':
            return f'http://127.0.0.1:{port}'
    except (OSError, ValueError, http.client.HTTPException):
        return None
    finally:
        if connection is not None:
            connection.close()
    return None


def environment(pid, provider):
    pinned = dict.fromkeys(ROUTING, '')
    pinned.update({k: '0' for k in ROUTING if k.startswith('CLAUDE_CODE_USE_')})
    if provider['kind'] == 'anthropic':
        url = provider['base_url']
        if urlparse(url).scheme != 'https' or urlparse(url).username or urlparse(url).password:
            raise ValueError('Provider must use an HTTPS URL without embedded credentials.')
        model = provider['model']
        headers = {}
        token = None
        auth_header = (provider.get('auth_header') or '').strip()
        source = provider.get('source', '')
        if source.startswith('codex:'):
            codex_section = source[6:]
            data = tomllib.loads((HOME / '.codex/config.toml').read_text())['model_providers'][codex_section]
            codex_headers = dict(data.get('http_headers', {}) or {})
            if auth_header:
                headers = codex_headers
                token = headers.get(auth_header)
                if not token:
                    raise ValueError(f'Missing {codex_section} {auth_header}.')
            elif codex_headers:
                headers = codex_headers
                token = next(iter(headers.values()), None)
            else:
                token = data.get('experimental_bearer_token') or os.environ.get(data.get('env_key', ''))
        elif provider.get('key_file'):
            key_path = Path(provider['key_file']).expanduser()
            token = key_path.read_text().strip() if key_path.exists() else ''
            if auth_header and token:
                headers[auth_header] = token
        else:
            token = os.environ.get(provider.get('key_env', ''))
            if auth_header and token:
                headers[auth_header] = token
        if not token and not headers:
            raise ValueError('Missing provider credential; configure its key environment variable, key file, or Codex source.')
        if any('\n' in str(v) or '\r' in str(v) for v in [token or '', *headers.keys(), *headers.values()]):
            raise ValueError('Invalid credential/header value.')
        if provider.get('governed'):
            governor_url = governor_url_if_healthy()
            if governor_url:
                valid_id(pid)
                url = governor_url
                headers['x-cus-provider'] = pid
        pinned.update(ANTHROPIC_BASE_URL=url, ANTHROPIC_AUTH_TOKEN=token or '',
                      ANTHROPIC_CUSTOM_HEADERS='\n'.join(f'{k}: {v}' for k, v in headers.items()),
                      ANTHROPIC_MODEL=model, ANTHROPIC_DEFAULT_OPUS_MODEL=model,
                      ANTHROPIC_DEFAULT_SONNET_MODEL=model, ANTHROPIC_DEFAULT_HAIKU_MODEL=model,
                      CLAUDE_CODE_SUBAGENT_MODEL=model)
    env = dict(os.environ)
    env.update(pinned)
    if pid == 'claude-native':
        env.pop('CLAUDE_CONFIG_DIR', None)
        env.pop('CLAUDE_SECURESTORAGE_CONFIG_DIR', None)
    else:
        env['CLAUDE_CONFIG_DIR'] = str(config_dir(pid, provider))
        env['CLAUDE_SECURESTORAGE_CONFIG_DIR'] = env['CLAUDE_CONFIG_DIR']
    return env, pinned


def share_history(providers):
    """Share only transcript storage. Keep auth, settings and plugins private."""
    import filecmp
    from datetime import datetime
    shared = HOME / '.claude/projects'
    shared.mkdir(parents=True, exist_ok=True, mode=0o700)
    ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(ROOT / 'history-migration.lock', 'a') as migration, contextlib.ExitStack() as locks:
        fcntl.flock(migration, fcntl.LOCK_EX)
        pending = []
        for pid, provider in providers.items():
            path = config_dir(pid, provider) / 'projects'
            if path.resolve() == shared.resolve():
                continue
            if path.is_symlink():
                raise ValueError('Unexpected history symlink; leaving it untouched: ' + str(path))
            lock = locks.enter_context(open(ROOT / (pid + '.lock'), 'a'))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError('Exit running cus sessions before sharing history: ' + pid)
            pending.append(path)
        # Preflight every collision before changing any profile directory.
        files = {}
        for path in pending:
            if path.exists() and not path.is_dir():
                raise ValueError('History path is not a directory: ' + str(path))
            for source in path.rglob('*') if path.exists() else []:
                if source.is_symlink():
                    raise ValueError('History contains a symlink; leaving it untouched: ' + str(source))
                target = shared / source.relative_to(path)
                if source.is_dir():
                    if target.exists() and not target.is_dir():
                        raise ValueError('History directory conflict: ' + str(target))
                    continue
                existing = files.get(target, target if target.exists() else None)
                if existing and (not existing.is_file() or not filecmp.cmp(source, existing, shallow=False)):
                    raise ValueError('Different history files share a path; no files overwritten: ' + str(target))
                files[target] = source
        for target, source in files.items():
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                shutil.copy2(source, target)
        for path in pending:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if path.exists():
                backup = path.with_name('projects.before-shared-' + datetime.now().strftime('%Y%m%d%H%M%S%f'))
                path.rename(backup)
            path.symlink_to(shared, target_is_directory=True)
    return shared


def guard_resume(args, directory):
    # Every managed profile points at the same native transcript directory.
    for i, arg in enumerate(args):
        if arg.startswith(('--resume=', '--session-id=')):
            value = arg.split('=', 1)[1]
        elif arg in ('--resume', '-r', '--session-id') and i + 1 < len(args) and not args[i+1].startswith('-'):
            value = args[i+1]
        else:
            continue
        if '/' in value or '\\' in value:
            raise ValueError('Resume by file path is disabled; use a session UUID from shared history.')
        if arg.startswith('--session-id'):
            continue
        if re.fullmatch(r'[0-9a-fA-F-]{36}', value) and not list((directory / 'projects').glob(f'**/{value}.jsonl')):
            raise ValueError('That session was not found in shared history.')


class Stopped(Exception):
    pass


def stopped(signum, _frame):
    raise Stopped(signum)


def caller_settings(args):
    """Take a caller's --settings (file or inline JSON) out of args; cus merges it under the pinned routing."""
    rest, extra = [], {}
    i = 0
    while i < len(args):
        if args[i] != '--settings' and not args[i].startswith('--settings='):
            rest.append(args[i])
            i += 1
            continue
        if args[i] == '--settings':
            if i + 1 >= len(args):
                raise ValueError('--settings requires a file or JSON object.')
            value, i = args[i+1], i + 2
        else:
            value, i = args[i].split('=', 1)[1], i + 1
        data = json.loads(value if value.lstrip().startswith('{') else Path(value).expanduser().read_text())
        if not isinstance(data, dict) or not isinstance(data.get('env', {}), dict):
            raise ValueError('--settings must be a JSON object.')
        extra = {**extra, **data, 'env': {**extra.get('env', {}), **data.get('env', {})}}
    if extra.get('apiKeyHelper'):
        raise ValueError('apiKeyHelper conflicts with fixed authentication: --settings')
    return rest, extra


def launch(pid, provider, args, login=False):
    args, extra = caller_settings(args)
    for arg in args:
        if arg.split('=')[0] in ('--setting-sources', '--bare', '--desktop', '--cloud', '--teleport', '--remote-control', '--bg', '--background'):
            raise ValueError('This option bypasses local provider pinning and is unsupported: ' + arg.split('=')[0])
    if args and args[0] in ('auth', 'setup-token', 'gateway', 'respawn', 'attach') and not login and args[:2] != ['auth', 'status']:
        raise ValueError('Use cus login for authentication; this command is not a pinned local session.')
    env, pinned = environment(pid, provider)
    directory = config_dir(pid, provider)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    share_history({**catalog(), pid: provider})
    guard_resume(args, directory)
    # Mutable helpers can silently substitute credentials. Never invoke one.
    for path in [directory / 'settings.json', Path.cwd() / '.claude/settings.json', Path.cwd() / '.claude/settings.local.json']:
        if read(path, {}).get('apiKeyHelper'):
            raise ValueError('apiKeyHelper conflicts with fixed authentication: ' + str(path))
    binary = shutil.which('claude')
    if not binary:
        raise ValueError('Official claude executable not found on PATH.')
    ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = ROOT / (pid + '.lock')
    with open(lock_path, 'a') as lock:
        try:
            fcntl.flock(lock, (fcntl.LOCK_EX if login else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('Login is blocked while this profile has active sessions (and vice versa).')
        with tempfile.TemporaryDirectory(prefix='launch-', dir=ROOT) as temp:
            settings = Path(temp) / 'settings.json'
            write(settings, {**extra, 'env': {**extra.get('env', {}), **pinned}})
            return call([binary, '--settings', str(settings), *args], env)


def call(command, env):
    # A launcher stopping cus (SIGTERM / SIGHUP) must stop the child too: subprocess.call kills it on the way out.
    previous = {sig: signal.signal(sig, stopped) for sig in (signal.SIGTERM, signal.SIGHUP)}
    try:
        return subprocess.call(command, env=env)
    except KeyboardInterrupt:
        return 130
    except Stopped as stop:
        return 128 + stop.args[0]
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def history_rows(providers):
    """Read only transcript metadata; never copy transcripts or change credentials."""
    sources = {pid: config_dir(pid, provider) for pid, provider in providers.items()}
    for directory in (ROOT / 'claude').glob('*'):
        if directory.is_dir() and re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,63}', directory.name):
            sources.setdefault(directory.name, directory)
    rows, warnings, seen = [], [], set()
    shared = (HOME / '.claude/projects').resolve()
    for pid, directory in sources.items():
        for path in (directory / 'projects').glob('*/*.jsonl'):
            if path.resolve() in seen:
                continue
            seen.add(path.resolve())
            is_shared = (directory / 'projects').resolve() == shared
            if not re.fullmatch(r'[0-9a-fA-F-]{36}', path.stem):
                continue
            try:
                stat = path.stat()
                with path.open('rb') as stream:
                    head = stream.read(262144)
                    # Only complete lines from bounded head/tail reads.
                    chunks = [head if len(head) == stat.st_size else head.rsplit(b'\n', 1)[0]]
                    if stat.st_size > len(head):
                        stream.seek(max(len(head), stat.st_size - 65536))
                        chunks.append(stream.read().split(b'\n', 1)[-1])
                title, first_prompt, cwd = '', '', ''
                for chunk in chunks:
                    for line in chunk.splitlines():
                        try:
                            event = json.loads(line)
                        except (ValueError, UnicodeError):
                            continue
                        if not isinstance(event, dict) or event.get('isSidechain'):
                            continue
                        if event.get('sessionId') not in (None, path.stem):
                            continue
                        if not cwd and isinstance(event.get('cwd'), str):
                            cwd = event['cwd']
                        if event.get('type') == 'custom-title' and isinstance(event.get('customTitle'), str):
                            title = event['customTitle']
                        if event.get('type') == 'user' and not event.get('isMeta') and not first_prompt:
                            message = event.get('message', {})
                            content = message.get('content', '') if isinstance(message, dict) else ''
                            if isinstance(content, list):
                                content = ' '.join(b.get('text', '') for b in content if isinstance(b, dict) and b.get('type') == 'text' and isinstance(b.get('text'), str))
                            if isinstance(content, str) and not content.lstrip().startswith(('<', '[Request interrupted')):
                                first_prompt = content
                rows.append({'session_id': path.stem, 'provider': 'shared' if is_shared else pid,
                             'title': clean_text(title or first_prompt or '(无标题)')[:160],
                             'cwd': cwd, 'updated_at': stat.st_mtime,
                             'available': pid in providers,
                             'binding': 'shared' if is_shared else ('unverified' if pid not in providers else 'profile-directory'),
                             'path': str(path)})
            except OSError:
                warnings.append(f'无法读取历史：{path}')
    return sorted(rows, key=lambda row: (-row['updated_at'], row['provider'], row['session_id'])), warnings


def clean_text(value):
    return ' '.join(''.join(c if c.isprintable() else ' ' for c in value).split())


def print_history(rows):
    from datetime import datetime
    for index, row in enumerate(rows, 1):
        state = '配置缺失' if not row['available'] else ('共享历史' if row['binding'] == 'shared' else ('归属未验证' if row['binding'] == 'unverified' else '旧目录'))
        date = datetime.fromtimestamp(row['updated_at']).strftime('%m-%d %H:%M')
        print(f"{index:3}. {date}  {row['provider']:18} {row['session_id']}  [{state}]")
        print(f"     {row['title']}\n     {clean_text(row['cwd']) or '(项目路径未知)'}")


def history_command(args, providers):
    rows, warnings = history_rows(providers)
    for warning in warnings:
        print(warning, file=sys.stderr)
    if args.provider:
        rows = [row for row in rows if row['provider'] == args.provider or row['binding'] == 'shared']
    if args.search:
        query = args.search.casefold()
        rows = [row for row in rows if query in ' '.join(str(row[k]) for k in ('title', 'cwd', 'provider', 'session_id')).casefold()]
    if args.command == 'history':
        visible = rows[:args.limit] if args.limit else rows
        if args.json:
            print(json.dumps({'total': len(rows), 'sessions': visible, 'warnings': warnings}, ensure_ascii=False, indent=2))
        else:
            print_history(visible)
            print(f'显示 {len(visible)} / {len(rows)} 条；--limit 0 显示全部；cus resume -cc 选择恢复。')
        return 0
    if args.session:
        matches = [row for row in rows if row['session_id'].startswith(args.session)]
        if len(matches) != 1:
            raise ValueError('Session not found or ambiguous; use full --session and --provider to disambiguate.')
        row = matches[0]
    else:
        if not sys.stdin.isatty():
            raise ValueError('Noninteractive resume requires --session ID.')
        visible = rows[:args.limit] if args.limit else rows
        if not visible:
            print('没有匹配的历史会话。')
            return 0
        print_history(visible)
        print(f'显示 {len(visible)} / {len(rows)} 条；可用 --search / --limit 0 调整范围。')
        choice = input('选择序号恢复（空输入取消）：').strip()
        if not choice:
            return 0
        if not choice.isdigit() or not 1 <= int(choice) <= len(visible):
            raise ValueError('Invalid session selection.')
        row = visible[int(choice) - 1]
    if not row['available']:
        raise ValueError('Provider configuration is missing; restore it before resuming. History is preserved.')
    if row['binding'] == 'unverified' and args.provider != row['provider']:
        raise ValueError('原生历史无法证明原订阅归属；确认使用当前原生账号后，加 --provider claude-native 恢复。')
    cwd = Path(row['cwd'])
    if not row['cwd'] or not cwd.is_absolute() or not cwd.is_dir():
        raise ValueError('Original project directory is missing or unknown; restore it before resuming.')
    previous = Path.cwd()
    try:
        os.chdir(cwd)
        pid = (args.provider or selected()) if row['binding'] == 'shared' else row['provider']
        if pid not in providers:
            raise ValueError('Unknown provider: ' + pid)
        return launch(pid, providers[pid], ['--resume', row['session_id']])
    finally:
        os.chdir(previous)


def login_official(pid, provider):
    # Authentication is written by the official client, not by cus.
    try:
        result = launch(pid, provider, ['auth', 'login'], login=True)
    except (KeyboardInterrupt, ValueError, OSError):
        print(f'登录未完成；当前选择不变。可执行 cus login -cc --provider {pid} 重试。', file=sys.stderr)
        raise
    with open(ROOT / 'provider-create.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        extra = read(ROOT / 'providers.json', {})
        if pid in extra:
            extra[pid]['login_state'] = 'login_succeeded' if result == 0 else 'login_incomplete'
            write(ROOT / 'providers.json', extra)
    if result != 0:
        print(f'登录未完成；当前选择不变。可执行 cus login -cc --provider {pid} 重试。', file=sys.stderr)
    return result


def use_new(name=None):
    ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(ROOT / 'provider-create.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        providers = catalog()
        if name:
            pid = valid_id(name)
            if pid == 'new':
                raise ValueError('new is an action, not a Provider ID.')
        else:
            number = 1
            while f'claude-{number}' in providers or (ROOT / 'claude' / f'claude-{number}').exists():
                number += 1
            pid = f'claude-{number}'
        directory = config_dir(pid, {})
        if pid in providers or directory.exists():
            raise ValueError('Provider ID or directory already exists: ' + pid)
        # Claim a fresh directory before selecting it. Never reuse old credentials.
        directory.mkdir(parents=True, mode=0o700)
        provider = {'kind': 'official', 'login_state': 'login_incomplete'}
        extra = read(ROOT / 'providers.json', {})
        extra[pid] = provider
        write(ROOT / 'providers.json', extra)
        selection = read(ROOT / 'selection.json', {})
        selection['cc'] = pid
        write(ROOT / 'selection.json', selection)
    print(f'已创建并选中 {pid}，现在启动官方登录。取消或失败仍保持选中该 Provider。', flush=True)
    return login_official(pid, provider)


def usage_identity(pid, provider):
    import hashlib
    directory = config_dir(pid, provider)
    account_file = HOME / '.claude.json' if pid == 'claude-native' else directory / '.claude.json'
    account = read(account_file, {}).get('oauthAccount')
    credential = directory / '.credentials.json'
    stamp = credential.stat().st_mtime_ns if credential.exists() else None
    return hashlib.sha256(json.dumps([str(directory), account, stamp, provider.get('login_state')], sort_keys=True).encode()).hexdigest()


def parse_usage(result):
    if not isinstance(result, dict) or result.get('local_command') != 'usage' or result.get('num_turns') != 0 or result.get('is_error'):
        raise ValueError('unsupported_response')
    usage = result.get('usage', {})
    if not isinstance(usage, dict) or not isinstance(result.get('result'), str):
        raise ValueError('parse_error')
    if any(usage.get(key, 0) for key in ('input_tokens', 'output_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens')):
        raise ValueError('unsupported_response')
    windows = []
    for line in result.get('result', '').splitlines():
        match = re.fullmatch(r'([^:]+):\s*(\d+(?:\.\d+)?)% used(?:\s*[·•]\s*(.*))?', line.strip())
        if match:
            percent = float(match[2])
            if not 0 <= percent <= 100:
                raise ValueError('parse_error')
            windows.append({'name': match[1], 'used_percent': percent, 'reset_text': match[3] or None})
    if not windows:
        raise ValueError('parse_error')
    return windows


def provider_usage(pid, provider, refresh=False, timeout=8):
    import time
    if provider['kind'] != 'official':
        return {'status': 'unsupported', 'windows': [], 'fetched_at': None}
    cache_path = ROOT / 'usage-cache' / (pid + '.json')
    try:
        fingerprint = usage_identity(pid, provider)
    except (ValueError, OSError, AttributeError):
        return {'status': 'error', 'windows': [], 'fetched_at': None, 'error': 'query_failed'}
    try:
        cached = read(cache_path, {})
    except (ValueError, OSError):
        cached = {}
    if cached.get('identity') != fingerprint:
        cached = {}
    now = time.time()
    if not refresh and cached and 0 <= now - cached.get('fetched_at', 0) < 60:
        return {k: v for k, v in dict(cached, status='cached').items() if k != 'identity'}
    error = None
    try:
        binary = shutil.which('claude')
        if not binary:
            raise ValueError('cli_missing')
        env, pinned = environment(pid, provider)
        ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(ROOT / (pid + '.lock'), 'a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError('login_in_progress')
            with tempfile.TemporaryDirectory(prefix='usage-', dir=ROOT) as temp:
                settings = Path(temp) / 'settings.json'
                write(settings, {'env': pinned})
                completed = subprocess.run(
                    [binary, '--settings', str(settings), '-p', '/usage', '--safe-mode',
                     '--tools', '', '--max-turns', '1', '--no-session-persistence',
                     '--output-format', 'json'],
                    env=env, cwd=temp, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
                if completed.returncode != 0:
                    raise ValueError('query_failed')
                try:
                    result = json.loads(completed.stdout)
                except ValueError:
                    raise ValueError('parse_error')
                windows = parse_usage(result)
        fetched = {'status': 'fresh', 'windows': windows, 'fetched_at': time.time(),
                   'source': 'claude-cli:/usage'}
        # Do not associate a result with a different account after an external login.
        if usage_identity(pid, provider) != fingerprint:
            raise ValueError('account_changed')
        write(cache_path, dict(fetched, identity=fingerprint))
        return fetched
    except subprocess.TimeoutExpired:
        error = 'timeout'
    except ValueError as exc:
        error = str(exc) if str(exc) in ('cli_missing', 'login_in_progress', 'query_failed', 'parse_error', 'unsupported_response', 'account_changed') else 'query_failed'
    except OSError:
        error = 'query_failed'
    if cached and error != 'account_changed':
        return {k: v for k, v in dict(cached, status='stale', error=error).items() if k != 'identity'}
    return {'status': 'error', 'windows': [], 'fetched_at': None, 'error': error}


def usage_summary(usage):
    from cus_ui import compact_usage
    return compact_usage(usage)


REFRESH_MIN_INTERVAL = 60  # seconds between usage query rounds started by any cus process (manual or serve-usage)


def last_query_round(name='usage'):
    try:
        return read(ROOT / f'{name}-refresh.json', {}).get('started_at', 0)
    except (ValueError, OSError):
        return 0


@contextlib.contextmanager
def query_round(min_interval=None, name='usage'):
    """Global single flight across processes (file lock) plus a minimum gap between query rounds.

    Yields None when this caller may query, otherwise 'busy' (another round is running) or 'recent'.
    `name` selects the lock/timestamp pair: 'usage' for Claude /usage, 'agy' for Antigravity /quota.
    """
    import time
    ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(ROOT / f'{name}-query.lock', 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield 'busy'
            return
        if 0 <= time.time() - last_query_round(name) < (REFRESH_MIN_INTERVAL if min_interval is None else min_interval):
            yield 'recent'
            return
        write(ROOT / f'{name}-refresh.json', {'started_at': time.time()})
        yield None


def gated_refresh(rows, providers, refresh):
    """Manual refresh path: never more than one query round per REFRESH_MIN_INTERVAL; otherwise read the cache."""
    import time
    targets = [row for row in rows if row['id'] in providers]
    cached = {row['id']: cached_usage(row['id'], providers[row['id']]) for row in targets}
    if not refresh and all(usage['status'] in ('cached', 'unsupported') for usage in cached.values()):
        skipped = 'cache'
    else:
        with query_round() as skipped:
            if not skipped:
                refresh_rows(rows, providers, refresh)
                return
    for row in targets:
        row['usage'] = cached[row['id']]
    if skipped == 'busy':
        print('cus: 另一个 cus 进程正在查询额度，本次使用缓存', file=sys.stderr)
    elif skipped == 'recent':
        wait = max(1, round(REFRESH_MIN_INTERVAL - (time.time() - last_query_round())))
        print(f'cus: 距上次额度查询不足 {REFRESH_MIN_INTERVAL} 秒，本次使用缓存（约 {wait} 秒后可再刷新）', file=sys.stderr)


def provider_rows(providers, refresh=False):
    rows = [{'id': key, 'kind': provider['kind'], 'selected': key == selected(),
             'model': provider.get('model'), 'login_state': provider.get('login_state'), 'usage': None}
            for key, provider in providers.items()]
    if refresh:
        gated_refresh(rows, providers, True)
    else:
        for row in rows:
            row['usage'] = cached_usage(row['id'], providers[row['id']])
    return rows


def refresh_rows(rows, providers, refresh=True, timeout=None):
    from concurrent.futures import ThreadPoolExecutor
    targets = [row for row in rows if row['id'] in providers]
    with ThreadPoolExecutor(max_workers=4) as pool:
        usages = pool.map(lambda row: provider_usage(row['id'], providers[row['id']], refresh, **({'timeout': timeout} if timeout else {})), targets)
        for row, usage in zip(targets, usages):
            row['usage'] = usage


def cached_usage(pid, provider):
    import time
    if provider['kind'] != 'official':
        return {'status': 'unsupported', 'windows': [], 'fetched_at': None}
    try:
        cached = read(ROOT / 'usage-cache' / (pid + '.json'), {})
        if cached.get('identity') == usage_identity(pid, provider) and cached.get('windows'):
            cached['status'] = 'cached' if 0 <= time.time() - cached.get('fetched_at', 0) < 60 else 'stale'
            return {k: v for k, v in cached.items() if k != 'identity'}
    except (ValueError, OSError, AttributeError):
        pass
    return {'status': 'missing', 'windows': [], 'fetched_at': None}


def official_accounts(providers):
    return {pid: p for pid, p in providers.items()
            if p['kind'] == 'official' and p.get('login_state', 'login_succeeded') == 'login_succeeded'}


def roomiest(providers, current):
    """For a new session, the logged-in official account whose busiest usage window is least used."""
    if providers[current]['kind'] != 'official':
        return current, None
    official = official_accounts(providers)
    if len(official) < 2:
        return current, None
    rows = [{'id': pid} for pid in official]
    refresh_rows(rows, official, refresh=False)
    used = {row['id']: max(w['used_percent'] for w in row['usage']['windows'])
            for row in rows if row['usage']['status'] in ('fresh', 'cached') and row['usage']['windows']}
    if not used:
        return current, None
    return min(used, key=lambda pid: (used[pid], pid != current)), used


def official_aggregate(providers, refresh=False, rows=None, weights=None):
    """Average used_percent per window name across logged-in official accounts.

    Assumes every subscription has the same capacity; weights ({pid: capacity}) is the
    extension point once tiers can be told apart. Accounts without data are listed, not averaged.
    """
    from datetime import datetime
    from cus_ui import reset_at
    official = official_accounts(providers)
    if rows is None:
        rows = [{'id': pid} for pid in official]
        gated_refresh(rows, official, refresh)
    rows = [row for row in rows if row['id'] in official]
    usable = [row for row in rows if row['usage']['status'] in ('fresh', 'cached', 'stale') and row['usage']['windows']]
    missing = [{'id': row['id'], 'status': row['usage']['status'], 'error': row['usage'].get('error')}
               for row in rows if row not in usable]
    names = list(dict.fromkeys(w['name'] for row in usable for w in row['usage']['windows']))
    windows = []
    for name in names:
        details = []
        for row in usable:
            window = next((w for w in row['usage']['windows'] if w['name'] == name), None)
            if window:
                target = reset_at(window, row['usage'].get('fetched_at'))
                details.append({'id': row['id'], 'used_percent': window['used_percent'],
                                'reset_text': window.get('reset_text'), 'resets_at': target.isoformat() if target else None,
                                'status': row['usage']['status'], 'fetched_at': row['usage'].get('fetched_at')})
        weight = {d['id']: (weights or {}).get(d['id'], 1) for d in details}
        average = round(sum(d['used_percent'] * weight[d['id']] for d in details) / sum(weight.values()), 2)
        timed = [d for d in details if d['resets_at']]
        earliest = min(timed, key=lambda d: datetime.fromisoformat(d['resets_at'])) if timed else None
        windows.append({'name': name, 'avg_used_percent': average, 'remaining_percent': round(100 - average, 2),
                        'accounts': len(details), 'accounts_total': len(official),
                        'includes_stale': any(d['status'] == 'stale' for d in details),
                        'without_window': [row['id'] for row in usable if row['id'] not in weight],
                        'earliest_reset': {k: earliest[k] for k in ('id', 'reset_text', 'resets_at', 'fetched_at')} if earliest else None,
                        'unparsed_resets': [{'id': d['id'], 'reset_text': d['reset_text']} for d in details if d['reset_text'] and not d['resets_at']],
                        'details': details})
    return {'accounts_total': len(official), 'accounts_with_data': len(usable),
            'includes_stale': any(row['usage']['status'] == 'stale' for row in usable),
            'weighting': 'custom' if weights else 'equal', 'missing_accounts': missing, 'windows': windows}


def provider_ui(rows, providers, selecting=False, aggregate=None):
    from cus_ui import render_list, select_provider
    if selecting:
        return select_provider(rows)
    render_list(rows, aggregate=aggregate)
    return None


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog='cus', description='Claude Code 账号与 Provider 切换工具',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='命令：\n  list    列出 Claude 官方账号与 Anthropic 兼容 Provider（底部含官方合计）\n  usage   汇总所有已登录官方账号各窗口的平均已用百分比（支持 --refresh / --json）\n  serve-usage  本机 HTTP 端点（通用格式额度来源），只读缓存，后台限流刷新；--install 常驻\n  governor 本机自适应并发/TPS 反向代理（防 429/封号）；--install 常驻，--status 查看状态\n  use     方向键选择 Provider（含 new），Enter 确认，Esc 取消\n  run     使用所选 Provider 启动官方 Claude；-- 后传递 Claude 参数\n  app     （-agy）用所选 Antigravity 账号打开 Antigravity.app\n  login   通过官方登录流程添加/登录账号（需要 --provider）\n  add     添加 Anthropic 兼容 Provider（支持 --key-env / --key-file / --source / --auth-header / --governed）\n  init    输出当前 shell 的 claude 包装函数\n  history 跨 Provider 查看历史（支持 --search / --json）\n  resume  选择共享会话，用当前或指定 Provider 恢复\n  help    显示此说明（也可使用 -h / --help）\n\n示例：\n  cusc                    # 启动 Claude；选中官方账号时自动换用额度最充足的官方账号\n  cusc --resume           # 参数直接传给 Claude\n  cus history -cc\n  cus resume -cc --session UUID\n  cus list -cc\n  cus usage -cc --refresh --json\n  cus use -cc\n  cus use new -cc\n  cus use new -cc --name claude-work\n  cus use -cc --provider relay-main\n  cus run -cc --provider relay-main -- -p \'你的任务\'\n  cus login -cc --provider claude-work\n  cus list -agy / cus use -agy / cus use new -agy\n  sagyc                   # 用所选 Antigravity 账号启动 agy CLI（= cus run -agy --）\n  sagy                    # 用所选 Antigravity 账号打开 Antigravity.app（= cus app -agy --）\n  cus add -cc --provider relay-main --base-url https://relay.example.com --model my-model --key-env RELAY_API_KEY --governed\n  cus governor --install --upstream https://relay.example.com\n  eval "$(cus init)"\n\n切换只影响之后通过 cus 启动的会话；已有会话不变。')
    parser.add_argument('command', nargs='?', default='help', choices=['list', 'use', 'run', 'app', 'login', 'add', 'init', 'help', 'history', 'resume', 'usage', 'serve-usage', 'governor'])
    parser.add_argument('action', nargs='?', choices=['new'], help='use new：先选中新 Provider，再登录')
    parser.add_argument('--name', help='use new：指定新 Provider ID；默认自动生成 claude-N')
    parser.add_argument('-cc', '--claude-code', action='store_true', help='Claude Code providers (current default)')
    parser.add_argument('-agy', '--antigravity', action='store_true', help='Antigravity 账号（agy CLI 与 Antigravity.app；sagyc / sagy）')
    parser.add_argument('--provider', help='Provider ID；Agent 可直接指定，跳过交互')
    parser.add_argument('--refresh', action='store_true', help='list / usage：跳过 60 秒额度缓存，重新查询')
    parser.add_argument('--json', action='store_true', help='以 JSON 格式输出 list / usage / history')
    parser.add_argument('--base-url', help='add：Anthropic 兼容 HTTPS 地址')
    parser.add_argument('--model', help='add：模型名称')
    parser.add_argument('--key-env', help='add：保存 key 的环境变量名，不是 key 本身')
    parser.add_argument('--key-file', help='add：保存 key 的本地文件路径（建议 0600 权限）')
    parser.add_argument('--source', help='add：凭据来源（如 codex:relay）')
    parser.add_argument('--auth-header', help='add：可选自定义鉴权 Header 名（如 x-relay-api-key）')
    parser.add_argument('--governed', action='store_true', help='add：启用本机 cus governor 自适应限流代理')
    parser.add_argument('--session', help='resume：会话 UUID 或唯一前缀')
    parser.add_argument('--search', help='history / resume：按标题、项目路径、Provider 或 UUID 搜索')
    parser.add_argument('--limit', type=int, default=50, help='history / resume：最多显示条数，默认 50，0 表示全部')
    parser.add_argument('--host', default='127.0.0.1', help='serve-usage / governor：监听地址，只允许回环地址')
    parser.add_argument('--port', type=int, help='端口：serve-usage 默认 18671，governor 默认 18672')
    parser.add_argument('--upstream', help='governor：上游 HTTPS 地址（也可用 CUS_GOVERNOR_UPSTREAM 或 providers.json）')
    parser.add_argument('--min-interval', type=int, default=300, help='serve-usage：后台两轮查询的最短间隔秒数，默认 300，下限 60')
    parser.add_argument('--init-inflight', type=float, help='governor：初始并发上限（默认 8）')
    parser.add_argument('--max-inflight', type=int, help='governor：最大并发上限（默认 24）')
    parser.add_argument('--max-rps', type=float, help='governor：最大每秒请求数（默认 10）')
    parser.add_argument('--status', action='store_true', help='governor：查询运行状态')
    parser.add_argument('--install', action='store_true', help='serve-usage / governor：注册常驻服务（macOS LaunchAgent / Linux systemd --user）')
    parser.add_argument('--uninstall', action='store_true', help='serve-usage / governor：卸载常驻服务')
    values = list(sys.argv[1:] if argv is None else argv)
    tail = values[values.index('--') + 1:] if '--' in values else []
    args = parser.parse_args(values[:values.index('--')] if '--' in values else values)
    if args.command == 'help':
        parser.print_help()
        return 0
    if args.action and args.command != 'use':
        raise ValueError('new is only supported by use.')
    if args.action and args.provider:
        raise ValueError('Use either use new or --provider, not both.')
    if args.name and not (args.command == 'use' and (args.action == 'new' or args.provider == 'new')):
        raise ValueError('--name is only supported by use new.')
    if args.antigravity:
        if args.claude_code:
            raise ValueError('Use either -cc or -agy.')
        import cus_agy
        return cus_agy.command(sys.modules[__name__], args, tail)
    if args.command == 'app':
        raise ValueError('app is only supported with -agy.')
    if args.command == 'governor':
        if tail:
            raise ValueError('Arguments after -- are not supported by governor.')
        import cus_governor
        from types import SimpleNamespace
        core = sys.modules.get(__name__) or SimpleNamespace(HOME=HOME, ROOT=ROOT, __file__=__file__)
        return cus_governor.command(core, args)
    providers = catalog()
    if tail and args.command != 'run':
        raise ValueError('Arguments after -- are supported only by run.')
    if args.limit < 0:
        raise ValueError('--limit must be nonnegative.')
    if args.command == 'serve-usage':
        import cus_serve
        core = sys.modules[__name__]
        port = args.port or 18671
        if args.install and args.uninstall:
            raise ValueError('Use either --install or --uninstall.')
        if args.uninstall:
            return cus_serve.uninstall(core)
        if args.install:
            return cus_serve.install(core, args.host, port, args.min_interval)
        cus_serve.check_host(args.host)
        cus_serve.check_interval(args.min_interval)
        return cus_serve.serve(core, args.host, port, args.min_interval)
    if args.command in ('history', 'resume'):
        return history_command(args, providers)
    if args.command == 'init':
        import shlex
        executable = shlex.quote(str(Path(__file__).resolve()))
        print(f'claude() {{ {shlex.quote(sys.executable)} {executable} run -cc -- "$@"; }}')
        return 0
    if args.command == 'list':
        rows = provider_rows(providers, args.refresh)
        if args.json:
            print(json.dumps(rows, indent=2, ensure_ascii=False))
            return 0
        aggregate = official_aggregate(providers, rows=rows)
        if sys.stdin.isatty() and sys.stdout.isatty() and os.environ.get('TERM', '') not in ('', 'dumb'):
            provider_ui(rows, providers, aggregate=aggregate)
        else:
            for row in rows:
                print(f"{'*' if row['selected'] else ' '} {row['id']:22} {usage_summary(row['usage'])}")
            if aggregate['accounts_total']:
                from cus_ui import aggregate_lines
                print('\n'.join(aggregate_lines(aggregate)))
        return 0
    if args.command == 'usage':
        aggregate = official_aggregate(providers, refresh=args.refresh)
        if args.json:
            print(json.dumps(aggregate, indent=2, ensure_ascii=False))
        else:
            from cus_ui import aggregate_lines
            print('\n'.join(aggregate_lines(aggregate)))
        return 0
    pid = args.action or args.provider
    if args.command in ('add', 'login'):
        if not pid:
            raise ValueError('--provider is required.')
        valid_id(pid)
        if pid == 'new':
            raise ValueError('new is reserved; use cus use new -cc.')
        if pid not in providers:
            extra = read(ROOT / 'providers.json', {})
            if args.command == 'add':
                if not (args.base_url and args.model and (args.key_env or args.key_file or args.source)):
                    raise ValueError('add requires --base-url, --model and one of --key-env, --key-file, or --source.')
                if urlparse(args.base_url).scheme != 'https':
                    raise ValueError('Use an HTTPS endpoint.')
                if args.key_env and not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', args.key_env):
                    raise ValueError('Use a valid environment variable name for --key-env.')
                entry = {'kind': 'anthropic', 'base_url': args.base_url.rstrip('/'), 'model': args.model}
                if args.key_env:
                    entry['key_env'] = args.key_env
                if args.key_file:
                    entry['key_file'] = args.key_file
                if args.source:
                    entry['source'] = args.source
                if args.auth_header:
                    entry['auth_header'] = args.auth_header
                if args.governed:
                    entry['governed'] = True
                extra[pid] = entry
            else:
                extra[pid] = {'kind': 'official'}
            write(ROOT / 'providers.json', extra)
            providers = catalog()
        elif args.command == 'add':
            raise ValueError('Provider already exists.')
        if args.command == 'add':
            print('Added ' + pid)
            return 0
        if providers[pid]['kind'] != 'official':
            raise ValueError('login is only for official Claude accounts.')
        return login_official(pid, providers[pid])
    if args.command == 'use' and not pid:
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            raise ValueError('Noninteractive use requires --provider ID.')
        if os.environ.get('TERM', '') in ('', 'dumb'):
            raise ValueError('Interactive use requires an interactive terminal; use --provider ID.')
        pid = provider_ui(provider_rows(providers), providers, selecting=True)
        if pid is None:
            return 0
    if args.command == 'use' and pid == 'new':
        return use_new(args.name)
    pid = pid or selected()
    if pid not in providers:
        raise ValueError('Unknown Claude Code provider: ' + pid)
    if args.command == 'use':
        environment(pid, providers[pid])
        write(ROOT / 'selection.json', {'cc': pid})
        print(f'Selected {pid} for new cus sessions. Running sessions are unchanged.')
        return 0
    if not args.provider:
        pid, used = roomiest(providers, pid)
        if used:
            print('cus: 额度自动选择 ' + pid + '（各账号最高已用：' + '，'.join(f'{k} {v:g}%' for k, v in used.items()) + '）', file=sys.stderr)
    return launch(pid, providers[pid], tail)


if __name__ == '__main__':
    _ensure_venv()
    try:
        sys.exit(main())
    except (ValueError, OSError, KeyError) as error:
        # Never dump config or a traceback containing credentials.
        print('cus: ' + (str(error) if isinstance(error, ValueError) else type(error).__name__), file=sys.stderr)
        sys.exit(2)
