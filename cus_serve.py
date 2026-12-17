"""cus serve-usage: official Claude usage (/usage) and Antigravity CLI quota (/agy-usage) in Persona's generic usage-source format.

HTTP requests only read the in-memory snapshot (rebuilt from the on-disk cache); only the
background threads query, each at most once per min_interval, one round at a time, with backoff.
"""
import ipaddress
import json
import logging
import re
import threading
import time
from datetime import datetime, timezone

DEFAULT_HOST = '127.0.0.1'
DEFAULT_PORT = 18671
DEFAULT_MIN_INTERVAL = 300   # seconds between background query rounds
MIN_INTERVAL_FLOOR = 60
BACKOFF_CAP = 3600           # a failing account waits min_interval × 2^(n-1), at most one hour
QUERY_TIMEOUT = 30           # per-account /usage timeout in background rounds (interactive paths keep 8 s)
SNAPSHOT_TTL = 30            # seconds before a request rebuilds the snapshot from the disk cache
LABEL = 'com.subswitch.cus-usage'
LOG_BYTES = 1_000_000
AGY_TIMEOUT = 45             # hard cap on one `agy -p /quota` run (agy itself is told 40 s)
AGY_GROUPS = {'Gemini Models': ('gemini', 'Gemini'), 'Claude and GPT models': ('claude-gpt', 'Claude/GPT')}
AGY_WINDOWS = {'5h': {'label': '5h', 'window_minutes': 300}, 'weekly': {'label': '7d', 'window_minutes': 10080}}
log = logging.getLogger('cus.serve')


def check_host(host):
    try:
        if ipaddress.ip_address(host) in (ipaddress.ip_address('127.0.0.1'), ipaddress.ip_address('::1')):
            return host
    except ValueError:
        pass
    raise ValueError('serve-usage only binds 127.0.0.1 or ::1.')


def check_interval(seconds):
    if seconds < MIN_INTERVAL_FLOOR:
        raise ValueError(f'--min-interval must be at least {MIN_INTERVAL_FLOOR} seconds.')
    return seconds


def backoff(failures, min_interval):
    return min(min_interval * 2 ** (failures - 1), BACKOFF_CAP)


def iso(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    elif not isinstance(value, datetime):
        value = datetime.fromtimestamp(value, timezone.utc)
    return value.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def window_spec(name):
    if name == 'Current session':
        return {'label': '5h', 'window_minutes': 300}
    if name == 'Current week (all models)':
        return {'label': '7d', 'window_minutes': 10080}
    match = re.fullmatch(r'Current week \((.+?)(?: only)?\)', name)
    if match:
        return {'label': '7d', 'window_minutes': 10080, 'model': match[1].lower()}
    return None


def number(value):
    return int(value) if float(value).is_integer() else value


def account_entry(pid, usage):
    from cus_ui import reset_at
    windows = []
    for window in usage['windows']:
        spec = window_spec(window['name'])
        if spec:
            target = reset_at(window, usage.get('fetched_at'))
            windows.append(dict(spec, used_percent=number(window['used_percent']), **({'resets_at': iso(target)} if target else {})))
    entry = {'id': 'cus-' + pid, 'provider': 'claude', 'name': 'Claude ' + pid, 'windows': windows}
    if usage.get('fetched_at'):
        entry['sampled_at'] = iso(usage['fetched_at'])
    if usage['status'] != 'cached':
        entry['stale'] = True
    return entry


class Refresher:
    def loop(self, stop):
        while not stop.is_set():
            try:
                result = self.refresh()
                if result != 'ok':
                    log.debug('%s refresh skipped: %s', type(self).__name__, result)
            except Exception:
                log.exception('%s refresh round failed', type(self).__name__)
            stop.wait(self.next_wait())


class UsageService(Refresher):
    def __init__(self, core, min_interval=DEFAULT_MIN_INTERVAL, clock=time.time):
        self.core, self.min_interval, self.clock = core, check_interval(min_interval), clock
        self.failures = {}      # pid -> consecutive failed queries
        self.retry_at = {}      # pid -> earliest next query time
        self.flight = threading.Lock()
        self.mutex = threading.Lock()
        self.rounds = 0
        self.snapshot_value, self.snapshot_at = None, None

    def accounts(self):
        return self.core.official_accounts(self.core.catalog())

    def usages(self, official):
        """Disk cache only; 'cached' means newer than two intervals and the last query did not fail."""
        now = self.clock()
        result = {}
        for pid, provider in official.items():
            usage = self.core.cached_usage(pid, provider)
            if usage['status'] in ('cached', 'stale'):
                old = not 0 <= now - usage.get('fetched_at', 0) < 2 * self.min_interval
                usage['status'] = 'stale' if old or self.failures.get(pid) else 'cached'
            result[pid] = usage
        return result

    def build(self):
        official = self.accounts()
        usages = self.usages(official)
        value = {'accounts': [account_entry(pid, usage) for pid, usage in usages.items()],
                 'generated_at': iso(self.clock()),
                 'cus': {'min_interval_seconds': self.min_interval, 'query_rounds': self.rounds,
                         'last_query_round_at': iso(self.core.last_query_round()) if self.core.last_query_round() else None,
                         'backoff': {pid: {'failures': n, 'retry_at': iso(self.retry_at[pid])} for pid, n in self.failures.items() if n}}}
        with self.mutex:
            self.snapshot_value, self.snapshot_at = value, self.clock()
        return value

    def snapshot(self):
        with self.mutex:
            value, at = self.snapshot_value, self.snapshot_at
        if value is None or not 0 <= self.clock() - at < SNAPSHOT_TTL:
            value = self.build()
        return value

    def refresh(self):
        """One background round. Returns 'ok', 'busy', 'recent' or 'backoff'; never overlaps another round."""
        if not self.flight.acquire(blocking=False):
            return 'busy'
        try:
            official = self.accounts()
            now = self.clock()
            due = {pid: p for pid, p in official.items() if self.retry_at.get(pid, 0) <= now}
            if not due:
                return 'backoff'
            with self.core.query_round(self.min_interval) as skipped:
                if skipped:
                    return skipped
                rows = [{'id': pid} for pid in due]
                self.core.refresh_rows(rows, due, True, QUERY_TIMEOUT)
                self.rounds += 1
            for row in rows:
                pid, usage = row['id'], row['usage']
                if usage['status'] == 'fresh':
                    self.failures.pop(pid, None)
                    self.retry_at.pop(pid, None)
                else:
                    self.failures[pid] = self.failures.get(pid, 0) + 1
                    self.retry_at[pid] = now + backoff(self.failures[pid], self.min_interval)
                log.info('query %s: %s%s', pid, usage['status'], f" ({usage.get('error')}, retry in {round(self.retry_at[pid] - now)}s)" if pid in self.failures else '')
            return 'ok'
        finally:
            self.flight.release()
            self.build()

    def next_wait(self):
        now = self.clock()
        waits = [self.min_interval - (now - self.core.last_query_round())] + [t - now for t in self.retry_at.values()]
        return min(max(5, min(waits) + 1), self.min_interval)


def agy_group(name):
    if name in AGY_GROUPS:
        return AGY_GROUPS[name]
    short = re.sub(r'\s+models?$', '', name, flags=re.I)
    return re.sub(r'[^a-z0-9]+', '-', short.lower()).strip('-'), short


def agy_parse(stdout):
    """Accept only a local /quota answer: SUCCESS, zero model turns, zero tokens. The exit code is ignored (agy may exit 1 on success)."""
    try:
        data = json.loads(stdout[stdout.find('{'):])
    except ValueError:
        raise ValueError('bad-json') from None
    if not isinstance(data, dict) or data.get('status') != 'SUCCESS':
        raise ValueError('status')
    if data.get('num_turns') != 0 or (data.get('usage') or {}).get('total_tokens') != 0:
        raise ValueError('model-turn')
    groups = ((data.get('command') or {}).get('data') or {}).get('groups')
    if not isinstance(groups, list) or not groups:
        raise ValueError('no-groups')
    return groups


def agy_email(home):
    """Account email for display only: latest CLI log's applyAuthResult line, else google_accounts.json; never the OAuth files."""
    try:
        logs = sorted((home / '.gemini/antigravity-cli/log').glob('*.log'), key=lambda p: p.stat().st_mtime, reverse=True)[:20]
    except OSError:
        logs = []
    for path in logs:
        try:
            found = re.findall(r'applyAuthResult: email=([^\s,;"]+@[^\s,;"]+)', path.read_text(errors='ignore'))
        except OSError:
            continue
        if found:
            return found[-1]
    try:
        active = json.loads((home / '.gemini/google_accounts.json').read_text()).get('active')
    except (OSError, ValueError, AttributeError):
        active = None
    return active if isinstance(active, str) and '@' in active else None


def agy_accounts(cache, stale):
    accounts = []
    for group in cache.get('groups', []):
        slug, short = agy_group(group.get('name', ''))
        windows = []
        for bucket in group.get('buckets', []):
            spec, remaining = AGY_WINDOWS.get(bucket.get('window')), bucket.get('remaining_fraction')
            if spec and isinstance(remaining, (int, float)):
                used = min(max(round((1 - remaining) * 100, 1), 0), 100)
                windows.append(dict(spec, used_percent=number(used), **({'resets_at': bucket['reset_time']} if bucket.get('reset_time') else {})))
        entry = {'id': 'agy-' + slug, 'provider': 'antigravity',
                 'name': f'Antigravity {short}' + (f' · {cache["email"]}' if cache.get('email') else ''),
                 'windows': windows, 'sampled_at': iso(cache['fetched_at'])}
        if stale:
            entry['stale'] = True
        accounts.append(entry)
    return accounts


class AgyService(Refresher):
    """Antigravity CLI quota (`agy -p /quota`), same rules as UsageService: cache-only reads, min interval, single flight, backoff."""

    def __init__(self, core, min_interval=DEFAULT_MIN_INTERVAL, clock=time.time, run=None):
        import subprocess
        self.core, self.min_interval, self.clock = core, check_interval(min_interval), clock
        self.run = run or subprocess.run
        self.failures, self.retry_at, self.installed = 0, 0, None
        self.flight = threading.Lock()
        self.mutex = threading.Lock()
        self.rounds = 0
        self.snapshot_value, self.snapshot_at = None, None

    def binary(self):
        import shutil
        return shutil.which('agy') or shutil.which(str(self.core.HOME / '.local/bin/agy'))

    def cache_path(self):
        return self.core.ROOT / 'agy-usage.json'

    def query(self, agy):
        import subprocess
        import tempfile
        with tempfile.TemporaryDirectory(prefix='cus-agy-') as cwd:
            done = self.run([agy, '-p', '/quota', '--output-format', 'json', '--print-timeout', '40s'], cwd=cwd,
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=AGY_TIMEOUT)
        return agy_parse(done.stdout or '')

    def build(self):
        now = self.clock()
        self.installed = bool(self.binary())
        try:
            cache = self.core.read(self.cache_path()) if self.installed else None
        except (OSError, ValueError):
            cache = None
        accounts = []
        if cache:
            stale = bool(self.failures) or not 0 <= now - cache.get('fetched_at', 0) < 2 * self.min_interval
            accounts = agy_accounts(cache, stale)
        last = self.core.last_query_round('agy')
        value = {'accounts': accounts, 'generated_at': iso(now),
                 'cus': {'min_interval_seconds': self.min_interval, 'query_rounds': self.rounds, 'agy_installed': self.installed,
                         'last_query_round_at': iso(last) if last else None,
                         'backoff': {'failures': self.failures, 'retry_at': iso(self.retry_at)} if self.failures else None}}
        with self.mutex:
            self.snapshot_value, self.snapshot_at = value, self.clock()
        return value

    def snapshot(self):
        with self.mutex:
            value, at = self.snapshot_value, self.snapshot_at
        if value is None or not 0 <= self.clock() - at < SNAPSHOT_TTL:
            value = self.build()
        return value

    def refresh(self):
        """One background query. Returns 'ok', 'missing', 'busy', 'recent' or 'backoff'; never overlaps another query."""
        import subprocess
        if not self.flight.acquire(blocking=False):
            return 'busy'
        try:
            agy = self.binary()
            self.installed = bool(agy)
            if not agy:
                return 'missing'
            now = self.clock()
            if self.retry_at > now:
                return 'backoff'
            with self.core.query_round(self.min_interval, 'agy') as skipped:
                if skipped:
                    return skipped
                self.rounds += 1
                try:
                    groups, error = self.query(agy), None
                except subprocess.TimeoutExpired:
                    error = 'timeout'
                except (OSError, ValueError) as exc:
                    error = str(exc) or type(exc).__name__
            if error is None:
                self.core.write(self.cache_path(), {'fetched_at': now, 'email': agy_email(self.core.HOME), 'groups': groups})
                self.failures, self.retry_at = 0, 0
                log.info('query agy: fresh')
            else:
                self.failures += 1
                self.retry_at = now + backoff(self.failures, self.min_interval)
                log.info('query agy: error (%s, retry in %ds)', error, round(self.retry_at - now))
            return 'ok'
        finally:
            self.flight.release()
            self.build()

    def next_wait(self):
        if not self.installed:
            return self.min_interval   # not installed: look again once per interval, never spawn anything
        now = self.clock()
        waits = [self.min_interval - (now - self.core.last_query_round('agy'))] + ([self.retry_at - now] if self.retry_at else [])
        return min(max(5, min(waits) + 1), self.min_interval)


def handler(service, agy=None):
    from http.server import BaseHTTPRequestHandler

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split('?')[0]
            source = service if path in ('/', '/usage') else agy if path == '/agy-usage' else None
            if source is None:
                self.send_error(404)
                return
            body = json.dumps(source.snapshot(), ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):
            log.info('http %s', fmt % args)

    return Handler


def setup_logging(root):
    from logging.handlers import RotatingFileHandler
    logs = root / 'logs'
    logs.mkdir(parents=True, exist_ok=True, mode=0o700)
    # launchd appends stdout/stderr to this file and never rotates it; cap it at each start.
    launchd_log = logs / 'serve-usage.launchd.log'
    if launchd_log.exists() and launchd_log.stat().st_size > LOG_BYTES:
        launchd_log.write_text('')
    file_handler = RotatingFileHandler(logs / 'serve-usage.log', maxBytes=LOG_BYTES, backupCount=3)
    file_handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
    log.addHandler(file_handler)
    log.setLevel(logging.INFO)


def serve(core, host=DEFAULT_HOST, port=DEFAULT_PORT, min_interval=DEFAULT_MIN_INTERVAL):
    import signal
    import socket
    from http.server import ThreadingHTTPServer
    check_host(host)
    service = UsageService(core, min_interval)
    agy = AgyService(core, min_interval)
    setup_logging(core.ROOT)

    class Server(ThreadingHTTPServer):
        address_family = socket.AF_INET6 if ':' in host else socket.AF_INET
        daemon_threads = True

    server = Server((host, port), handler(service, agy))
    stop = threading.Event()
    def terminate(_signum, _frame):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, terminate)
    threading.Thread(target=service.loop, args=(stop,), daemon=True, name='usage-refresh').start()
    threading.Thread(target=agy.loop, args=(stop,), daemon=True, name='agy-refresh').start()
    log.info('serving http://%s:%d/usage and /agy-usage, min interval %ds', host, port, min_interval)
    print(f'cus serve-usage: http://{"[" + host + "]" if ":" in host else host}:{port}/usage 与 /agy-usage（后台每 {min_interval} 秒各最多查询一轮）', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.server_close()
        log.info('stopped')
    return 0


def plist_path(home):
    return home / 'Library/LaunchAgents' / (LABEL + '.plist')


def install(core, host, port, min_interval, run=None):
    import os
    import plistlib
    import shutil
    import subprocess
    from pathlib import Path
    check_host(host)
    check_interval(min_interval)
    run = run or subprocess.run
    source = Path(core.__file__).resolve().parent
    logs = core.ROOT / 'logs'
    logs.mkdir(parents=True, exist_ok=True, mode=0o700)
    claude = shutil.which('claude')
    path = ':'.join(dict.fromkeys(([str(Path(claude).parent)] if claude else []) + [str(core.HOME / '.local/bin'), '/opt/homebrew/bin', '/usr/local/bin', '/usr/bin', '/bin', '/usr/sbin', '/sbin']))
    env = {'PATH': path, 'PYTHONUNBUFFERED': '1'}
    if os.environ.get('SUBSWITCH_HOME'):
        env['SUBSWITCH_HOME'] = os.environ['SUBSWITCH_HOME']
    target = plist_path(core.HOME)
    target.parent.mkdir(parents=True, exist_ok=True)
    data = {'Label': LABEL,
            'ProgramArguments': [str(source / '.venv/bin/python'), str(source / 'subswitch.py'), 'serve-usage',
                                 '--host', host, '--port', str(port), '--min-interval', str(min_interval)],
            'RunAtLoad': True, 'KeepAlive': True, 'ThrottleInterval': 30,
            'WorkingDirectory': str(core.ROOT), 'EnvironmentVariables': env,
            'StandardOutPath': str(logs / 'serve-usage.launchd.log'), 'StandardErrorPath': str(logs / 'serve-usage.launchd.log')}
    target.write_bytes(plistlib.dumps(data))
    domain = f'gui/{os.getuid()}'
    run(['launchctl', 'bootout', f'{domain}/{LABEL}'], capture_output=True)
    for _ in range(100):  # bootout returns before the old job is gone; bootstrapping then fails with EIO
        if run(['launchctl', 'print', f'{domain}/{LABEL}'], capture_output=True).returncode != 0:
            break
        time.sleep(0.1)
    completed = run(['launchctl', 'bootstrap', domain, str(target)], capture_output=True, text=True)
    if completed.returncode != 0:
        raise ValueError('launchctl bootstrap failed: ' + (completed.stderr or '').strip())
    print(f'已安装并加载 {target}\n端点：http://{host}:{port}/usage  日志：{logs}/serve-usage.log')
    return 0


def uninstall(core, run=None):
    import os
    import subprocess
    run = run or subprocess.run
    run(['launchctl', 'bootout', f'gui/{os.getuid()}/{LABEL}'], capture_output=True)
    target = plist_path(core.HOME)
    if target.exists():
        target.unlink()
    print(f'已卸载 {LABEL}')
    return 0
