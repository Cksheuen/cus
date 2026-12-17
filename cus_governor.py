# -*- coding: utf-8 -*-
"""Loopback global adaptive concurrency/TPS governor; stdlib only, never logs traffic."""
import email.utils, http.client, ipaddress, json, logging, os, random, re, select, signal, socket, ssl, sys, threading, time
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import urlsplit
DEFAULT_HOST, DEFAULT_PORT, LABEL = '127.0.0.1', 18672, 'com.subswitch.cus-governor'
UPSTREAM_URL, PROVIDERS = '', ()
SYSTEMD_UNIT = 'cus-governor.service'
RETRYABLE, BAN_STATUSES = {429, 529, 503}, {401, 403}
HOP_BY_HOP = {'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization', 'proxy-connection',
              'te', 'trailer', 'trailers', 'transfer-encoding', 'upgrade'}
MAX_REQUEST_BODY, MAX_USAGE_BODY = 64 * 1024 * 1024, 4 * 1024 * 1024
UPSTREAM_TIMEOUT, QUEUE_TIMEOUT, LOG_BYTES = 600, 300, 1_000_000
HOME = Path.home(); ROOT = Path(os.environ.get('SUBSWITCH_HOME', HOME / '.config/subswitch'))
log = logging.getLogger('cus.governor')
PID_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{0,63}$')


def _read_json(path):
    try: return json.loads(Path(path).read_text()) if Path(path).exists() else {}
    except (OSError, ValueError): return {}
def governed_providers(root=None):
    data = _read_json(Path(root or ROOT) / 'providers.json')
    if not isinstance(data, dict): return ()
    return tuple(k for k, v in data.items() if isinstance(v, dict) and v.get('governed') and PID_RE.fullmatch(k))
def resolve_upstream(root=None, explicit=None):
    root_path = Path(root or ROOT)
    candidates = [explicit, os.environ.get('CUS_GOVERNOR_UPSTREAM'),
                  (_read_json(root_path / 'governor.json') or {}).get('upstream_url')]
    providers = _read_json(root_path / 'providers.json')
    if isinstance(providers, dict):
        for v in providers.values():
            if isinstance(v, dict) and v.get('governed') and v.get('base_url'):
                candidates.append(v['base_url']); break
    for raw in candidates + [UPSTREAM_URL]:
        if raw and str(raw).strip(): return str(raw).strip().rstrip('/')
    raise ValueError('Missing governor upstream URL; pass --upstream, set CUS_GOVERNOR_UPSTREAM, or mark a provider governed in providers.json.')
def check_host(host):
    try:
        if ipaddress.ip_address(host) in (ipaddress.ip_address('127.0.0.1'), ipaddress.ip_address('::1')): return host
    except ValueError: pass
    raise ValueError('governor only binds 127.0.0.1 or ::1.')
def loopback_host(host):
    try: return ipaddress.ip_address(host).is_loopback or host == 'localhost'
    except ValueError: return host == 'localhost'
def parse_retry_after(value):
    """Retry-After delta-seconds or HTTP-date -> seconds, or None."""
    if value is None: return None
    try: return max(0.0, float(str(value).strip()))
    except ValueError: pass
    try:
        when = email.utils.parsedate_to_datetime(str(value).strip())
        if when.tzinfo is None: when = when.replace(tzinfo=timezone.utc)
        return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError, OverflowError): return None
class AdaptiveController:
    """FIFO admission, token bucket, AIMD/Vegas control and rolling metrics."""
    def __init__(self, min_inflight=2, max_inflight=24, limit=8.0, min_rps=0.5, max_rps=10.0,
                 rps=3.5, burst=2.0, clock=time.monotonic, rng=random.uniform, init_inflight=None,
                 known_providers=PROVIDERS):
        if init_inflight is not None: limit = init_inflight
        if min_inflight < 1 or max_inflight < min_inflight or max_rps < min_rps or min_rps <= 0: raise ValueError('invalid governor bounds')
        self.min_inflight, self.max_inflight = int(min_inflight), int(max_inflight)
        self.limit = float(min(max(limit, min_inflight), max_inflight))
        self.min_rps, self.max_rps = float(min_rps), float(max_rps)
        self.rps = float(min(max(rps, min_rps), max_rps))
        self.burst, self.clock, self.rng = float(burst), clock, rng
        self.known_providers = tuple(p for p in known_providers if PID_RE.fullmatch(str(p)))
        self.condition, self.inflight = threading.Condition(threading.RLock()), 0
        self.cooldown_until = 0.0; self.consecutive_429 = self.clean_streak = 0
        self.ban_shield_trips, self.ema_ttft = 0, 0.0
        self.tokens, self.last_refill = self.burst, self.clock()
        self.started_at, self.waiting = self.clock(), deque()
        self.ticket, self.events, self.local = 0, deque(), threading.local()
    @property
    def active_limit(self):
        with self.condition: return max(self.min_inflight, int(self.limit))
    def _refill_locked(self, now):
        self.tokens = min(self.burst, self.tokens + max(0.0, now - self.last_refill) * self.rps)
        self.last_refill = now
    def acquire(self, timeout_s=300.0, cancel=None):
        """Wait for FIFO turn, cooldown, slot and token. False on timeout/cancel."""
        with self.condition:
            deadline = self.clock() + max(0.0, float(timeout_s if timeout_s is not None else QUEUE_TIMEOUT))
            self.ticket += 1
            ticket = self.ticket
            self.waiting.append(ticket)
            try:
                while True:
                    now = self.clock()
                    if now >= deadline or (cancel is not None and cancel()): return False
                    self._refill_locked(now)
                    if (now >= self.cooldown_until and self.waiting[0] == ticket
                            and self.inflight < self.active_limit and self.tokens >= 1.0):
                        self.waiting.popleft()
                        self.inflight += 1
                        self.tokens -= 1.0
                        self.local.held = getattr(self.local, 'held', 0) + 1
                        self.local.start_inflight = self.inflight
                        self.local.event, self.local.penalized = None, False
                        self.condition.notify_all()
                        return True
                    pause = max(0.001, deadline - now)
                    if now < self.cooldown_until: pause = min(pause, self.cooldown_until - now)
                    if self.tokens < 1.0: pause = min(pause, (1.0 - self.tokens) / max(self.rps, 0.01))
                    self.condition.wait(min(pause, 0.2 if cancel else 1.0))
            finally:
                if ticket in self.waiting:
                    self.waiting.remove(ticket)
                    self.condition.notify_all()
    def release(self):
        with self.condition:
            held = getattr(self.local, 'held', 0)
            if held:
                self.local.held, self.inflight = held - 1, max(0, self.inflight - 1)
                self.condition.notify_all()
    def _event_locked(self, status, provider):
        event = getattr(self.local, 'event', None)
        if event is None:
            event = {'ts': self.clock(), 'done': False, 'status': None, 'provider': '',
                     'input_tokens': 0, 'output_tokens': 0, 'ttft_ms': 0.0}
            self.local.event = event
            self.events.append(event)
        if status is not None: event['status'] = int(status)
        if provider and PID_RE.fullmatch(str(provider)): event['provider'] = str(provider)
        return event
    def _pressure_locked(self, retry_after=None):
        self.consecutive_429 += 1
        self.clean_streak = 0
        self.limit = max(self.min_inflight, self.limit * 0.5)
        self.rps = max(self.min_rps, self.rps * 0.55)
        wait_s = parse_retry_after(retry_after)
        if wait_s is None:
            wait_s = min(60.0, 2.0 * (2 ** min(self.consecutive_429, 5))) + self.rng(0.2, 0.8)
        self.cooldown_until = max(self.cooldown_until, self.clock() + wait_s)
    def _ban_shield_locked(self):
        self.limit = float(self.min_inflight)
        self.clean_streak, self.ban_shield_trips = 0, self.ban_shield_trips + 1
        self.cooldown_until = max(self.cooldown_until, self.clock() + 30.0)
    def on_response_headers(self, status, retry_after=None, provider=None):
        status = int(status)
        with self.condition:
            self._event_locked(status, provider or '')
            if status in RETRYABLE: self._pressure_locked(retry_after); self.local.penalized = True
            elif status in BAN_STATUSES: self._ban_shield_locked(); self.local.penalized = True
            self.condition.notify_all()
    def on_complete(self, status=200, ttft_ms=None, inflight_at_start=None, provider=None,
                    input_tokens=0, output_tokens=0, clean=True, retry_after=None):
        status = int(status)
        with self.condition:
            if status in RETRYABLE and not getattr(self.local, 'penalized', False): self._pressure_locked(retry_after); self.local.penalized = True
            elif status in BAN_STATUSES and not getattr(self.local, 'penalized', False): self._ban_shield_locked(); self.local.penalized = True
            event = self._event_locked(status, provider or '')
            if event.get('done'): return
            now = self.clock()
            event.update(ts=now, done=True, input_tokens=int(input_tokens or 0),
                         output_tokens=int(output_tokens or 0), ttft_ms=float(ttft_ms or 0.0))
            if 200 <= status < 300 and clean:
                self.consecutive_429 = 0
                ttft, old_ema = float(ttft_ms or 0.0), self.ema_ttft
                healthy = old_ema == 0 or ttft <= 2.5 * old_ema
                start = inflight_at_start if inflight_at_start is not None else getattr(self.local, 'start_inflight', 0)
                saturated = start >= max(1, self.active_limit // 2)
                if old_ema > 0 and ttft > max(12000.0, 3.0 * old_ema):
                    self.limit = max(self.min_inflight, self.limit * 0.85)
                    self.rps = max(self.min_rps, self.rps * 0.9)
                    self.clean_streak = 0
                elif healthy and saturated:
                    self.limit = min(self.max_inflight, self.limit + 0.25)
                    self.rps = min(self.max_rps, self.rps * 1.04)
                    self.clean_streak += 1
                else: self.clean_streak = 0
                if ttft > 0:
                    self.ema_ttft = ttft if old_ema == 0 else old_ema * 0.875 + ttft * 0.125
            self.condition.notify_all()
    @staticmethod
    def _percentile(values, pct):
        if not values: return 0.0
        values = sorted(values)
        return round(values[min(len(values) - 1, round((len(values) - 1) * pct / 100.0))], 1)
    def snapshot(self):
        with self.condition:
            now = self.clock()
            self.events = deque(e for e in self.events if not e.get('done') or now - e['ts'] <= 60.0)
            counts = {'2xx': 0, '429': 0, '5xx': 0, '403': 0}
            per_provider = {pid: 0 for pid in self.known_providers}
            ttfts, input_tokens, output_tokens, rpm = [], 0, 0, 0
            for event in self.events:
                if now - event['ts'] > 60.0:
                    continue
                status = event.get('status') or 0; rpm += 1
                bucket = ('2xx' if 200 <= status < 300 else '429' if status == 429 else
                          '5xx' if 500 <= status < 600 else '403' if status == 403 else '')
                if bucket: counts[bucket] += 1
                pid = event.get('provider')
                if pid: per_provider[pid] = per_provider.get(pid, 0) + 1
                input_tokens += event.get('input_tokens', 0); output_tokens += event.get('output_tokens', 0)
                if event.get('ttft_ms', 0) > 0: ttfts.append(event['ttft_ms'])
            return {'limit': round(self.limit, 3), 'active_limit': self.active_limit,
                    'min_inflight': self.min_inflight, 'max_inflight': self.max_inflight, 'inflight': self.inflight,
                    'queued': len(self.waiting), 'rps': round(self.rps, 4), 'min_rps': self.min_rps, 'max_rps': self.max_rps,
                    'cooldown_remaining_s': round(max(0.0, self.cooldown_until - now), 3), 'rpm_60s': rpm,
                    'input_tps_60s': round(input_tokens / 60.0, 3), 'output_tps_60s': round(output_tokens / 60.0, 3),
                    'ttft_p50_ms': self._percentile(ttfts, 50), 'ttft_p95_ms': self._percentile(ttfts, 95),
                    'ema_ttft_ms': round(self.ema_ttft, 1), 'status_counts': counts, 'ban_shield_trips': self.ban_shield_trips,
                    'per_provider': per_provider, 'consecutive_429': self.consecutive_429,
                    'clean_streak': self.clean_streak, 'uptime_s': round(now - self.started_at, 1)}
class UsageExtractor:
    """Bounded in-memory parser for SSE data lines or a single JSON response body."""
    def __init__(self):
        self.data, self.input_tokens, self.output_tokens = bytearray(), 0, 0
    def feed(self, chunk):
        room = MAX_USAGE_BODY - len(self.data)
        if room > 0: self.data.extend(chunk[:room])
    def _usage(self, usage):
        if not isinstance(usage, dict): return
        for key, attr in (('input_tokens', 'input_tokens'), ('prompt_tokens', 'input_tokens'),
                          ('output_tokens', 'output_tokens'), ('completion_tokens', 'output_tokens')):
            value = usage.get(key)
            if isinstance(value, (int, float)) and 0 <= value < 1e12: setattr(self, attr, max(getattr(self, attr), int(value)))
    def _walk(self, root):
        stack = [(root, 0)]
        while stack:
            value, level = stack.pop()
            if not isinstance(value, dict) or level > 5: continue
            self._usage(value.get('usage'))
            stack.extend((value[key], level + 1) for key in ('message', 'delta', 'response') if key in value)
    def _parse(self, payload):
        try: self._walk(json.loads(payload))
        except (ValueError, UnicodeError, RecursionError): pass
    def finish(self):
        for line in bytes(self.data).splitlines():
            line = line.strip()
            if line.startswith(b'data:') and line[5:].strip() != b'[DONE]': self._parse(line[5:].strip())
        self._parse(bytes(self.data))  # non-SSE JSON response
        return self.input_tokens, self.output_tokens
def filter_headers(items, request=False):
    connection_tokens = {v.strip().lower() for k, value in items if k.lower() == 'connection'
                         for v in value.split(',')}
    skip = HOP_BY_HOP | connection_tokens | {'host', 'content-length'}
    for key, value in items:
        lower = key.lower()
        if lower in skip or (request and (lower.startswith('x-cus-') or lower == 'accept-encoding')): continue
        yield key, value
def read_client_body(handler):
    """Read bounded content-length/chunked body; None means an error response was sent."""
    try:
        if 'chunked' in handler.headers.get('Transfer-Encoding', '').lower():
            body = bytearray()
            while True:
                size = int(handler.rfile.readline(65537).split(b';', 1)[0].strip(), 16)
                if size == 0:
                    while handler.rfile.readline(65537) not in (b'\r\n', b'\n', b''):
                        pass
                    break
                if len(body) + size > MAX_REQUEST_BODY:
                    handler.close_connection = True; handler._json(413, {'error': 'request_too_large'})
                    return None
                chunk = handler.rfile.read(size)
                if len(chunk) != size or handler.rfile.read(2) != b'\r\n': raise ValueError('bad chunked body')
                body.extend(chunk)
            return bytes(body), True
        length = int(handler.headers.get('Content-Length') or '0')
        if length < 0: raise ValueError('bad content length')
        if length > MAX_REQUEST_BODY:
            handler.close_connection = True; handler._json(413, {'error': 'request_too_large'})
            return None
        body = handler.rfile.read(length) if length else b''
        if len(body) != length: raise ValueError('incomplete body')
        return body, bool(handler.headers.get('Content-Length'))
    except (ValueError, OSError):
        handler.close_connection = True; handler._json(400, {'error': 'bad_request'})
        return None
class GovernorHandler(BaseHTTPRequestHandler):
    protocol_version, server_version = 'HTTP/1.1', 'cus-governor'
    def log_message(self, fmt, *args):
        pass  # Never log request lines, headers or bodies.
    def _json(self, status, value):
        body = json.dumps(value, separators=(',', ':')).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        try:
            self.wfile.write(body); self.wfile.flush()
        except OSError: self.close_connection = True
    def do_GET(self):
        path = urlsplit(self.path).path
        if path == '/governor/health': return self._json(200, {'ok': True, 'service': 'cus-governor'})
        if path == '/governor/status': return self._json(200, self.server.controller.snapshot())
        self._proxy()
    do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = do_HEAD = lambda self: self._proxy()
    def _client_gone(self):
        try:
            if select.select([self.connection], [], [], 0)[0]: return self.connection.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT) == b''
        except (OSError, ValueError): return True
        return False
    def _proxy(self):
        parsed = urlsplit(self.path)
        if parsed.scheme or parsed.netloc or self.path.startswith('//'):
            return self._json(400, {'error': 'absolute URLs are not accepted'})
        read = read_client_body(self)
        if read is None: return
        body, had_body = read
        provider = (self.headers.get('x-cus-provider') or '').strip().lower()
        provider = provider if PID_RE.fullmatch(provider) else ''
        headers = list(filter_headers(self.headers.items(), request=True)) + [('Accept-Encoding', 'identity')]
        if had_body or self.command in ('POST', 'PUT', 'PATCH'):
            headers.append(('Content-Length', str(len(body))))
        target = self.server.upstream_prefix + (parsed.path or '/') + (('?' + parsed.query) if parsed.query else '')
        for attempt in range(3):
            controller = self.server.controller
            if not controller.acquire(QUEUE_TIMEOUT, cancel=self._client_gone):
                if not self._client_gone:
                    self._json(503, {'type': 'error', 'error': {'type': 'overloaded_error', 'message': 'queue timeout'}})
                return
            started, conn, response = time.monotonic(), None, None
            try:
                conn = self.server.connect_upstream()
                conn.putrequest(self.command, target, skip_host=True, skip_accept_encoding=True)
                for key, value in headers:
                    conn.putheader(key, value)
                conn.putheader('Host', self.server.upstream_host)
                conn.endheaders(message_body=body)
                response = conn.getresponse()
            except (OSError, http.client.HTTPException, ValueError):
                if response: response.close()
                if conn: conn.close()
                controller.release()
                if attempt < 2: continue
                return self._json(502, {'type': 'error', 'error': {'type': 'upstream_error', 'message': 'connect failed'}})
            status = response.status
            controller.on_response_headers(status, response.getheader('Retry-After'), provider)
            if status in RETRYABLE and attempt < 2:
                response.close()
                conn.close()
                controller.on_complete(status=status, clean=False, provider=provider)
                controller.release()
                continue
            self._relay(response, conn, status, provider, started)
            return
    def _relay(self, response, conn, status, provider, started):
        controller, extractor = self.server.controller, UsageExtractor()
        first_byte, upstream_ok, clean = None, True, True
        body_allowed = self.command != 'HEAD' and status not in (204, 304)
        chunked = body_allowed and self.request_version == 'HTTP/1.1'
        try:
            self.send_response(status)
            for key, value in filter_headers(response.getheaders()):
                self.send_header(key, value)
            if body_allowed:
                if chunked: self.send_header('Transfer-Encoding', 'chunked')
                if self.close_connection or not chunked:
                    self.send_header('Connection', 'close')
                    self.close_connection = True
            else: self.send_header('Content-Length', '0')
            self.end_headers()
            self.wfile.flush()
            while body_allowed:
                try:
                    chunk = response.read1(4096)
                except (OSError, http.client.HTTPException):
                    upstream_ok, self.close_connection = False, True
                    break
                if not chunk:
                    break
                first_byte = first_byte or time.monotonic()
                extractor.feed(chunk)
                try:
                    if chunked:
                        self.wfile.write(f'{len(chunk):X}\r\n'.encode() + chunk + b'\r\n')
                    else:
                        self.wfile.write(chunk)
                    self.wfile.flush()
                except OSError:
                    clean, self.close_connection = False, True
                    break
            if clean and upstream_ok and chunked:
                self.wfile.write(b'0\r\n\r\n')
                self.wfile.flush()
        except OSError:
            clean, self.close_connection = False, True
        finally:
            input_tokens, output_tokens = extractor.finish()
            ttft = ((first_byte or time.monotonic()) - started) * 1000.0
            controller.on_complete(status=status, ttft_ms=ttft, provider=provider, input_tokens=input_tokens,
                                   output_tokens=output_tokens, clean=clean and upstream_ok)
            response.close()
            conn.close()
            controller.release()
class GovernorServer(ThreadingHTTPServer):
    daemon_threads, allow_reuse_address, request_queue_size = True, True, 128
    def handle_error(self, request, client_address): log.error('request handler error: %s', type(sys.exc_info()[1]).__name__)
    def __init__(self, address, handler_cls=None, controller=None, upstream_url=None):
        if isinstance(handler_cls, AdaptiveController):
            controller, handler_cls = handler_cls, None
        self.controller = controller or AdaptiveController(); check_host(address[0])
        raw = (upstream_url or resolve_upstream()).rstrip('/')
        parts = urlsplit(raw)
        is_loopback = bool(parts.hostname and loopback_host(parts.hostname))
        if (parts.scheme not in ('http', 'https') or not parts.hostname or parts.username
                or parts.password or (parts.scheme == 'http' and not is_loopback)):
            raise ValueError('upstream must be an HTTPS URL (or loopback HTTP URL) without embedded credentials')
        self.upstream_url = raw
        self.upstream_scheme, self.upstream_hostname = parts.scheme, parts.hostname
        self.upstream_port = parts.port or (443 if parts.scheme == 'https' else 80)
        self.upstream_host, self.upstream_prefix = parts.netloc, parts.path.rstrip('/')
        self.upstream_loopback = is_loopback
        if ':' in address[0]:
            self.address_family = socket.AF_INET6
        super().__init__(address, handler_cls or GovernorHandler)
    def connect_upstream(self):
        if self.upstream_scheme == 'https':
            context = ssl._create_unverified_context() if self.upstream_loopback else None
            return http.client.HTTPSConnection(self.upstream_hostname, self.upstream_port,
                                               timeout=UPSTREAM_TIMEOUT, context=context)
        return http.client.HTTPConnection(self.upstream_hostname, self.upstream_port, timeout=UPSTREAM_TIMEOUT)
def make_server(host=DEFAULT_HOST, port=DEFAULT_PORT, upstream_url=None, controller=None):
    check_host(host)
    return GovernorServer((host, port), controller=controller, upstream_url=upstream_url)
def setup_logging(root):
    logs = Path(root) / 'logs'
    logs.mkdir(parents=True, exist_ok=True, mode=0o700)
    launchd_log = logs / 'governor.launchd.log'
    if launchd_log.exists() and launchd_log.stat().st_size > LOG_BYTES:
        launchd_log.write_text('')
    handler = RotatingFileHandler(logs / 'governor.log', maxBytes=LOG_BYTES, backupCount=3)
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
def serve(core=None, host=DEFAULT_HOST, port=DEFAULT_PORT, init_inflight=None,
          max_inflight=None, max_rps=None, upstream_url=None):
    if isinstance(core, str):
        host, port, core = core, host, None
    check_host(host)
    root = getattr(core, 'ROOT', ROOT)
    setup_logging(root)
    resolved_upstream = resolve_upstream(root, upstream_url)
    options = {k: v for k, v in (('init_inflight', init_inflight), ('max_inflight', max_inflight),
                                 ('max_rps', max_rps)) if v is not None}
    options['known_providers'] = tuple(PROVIDERS) + governed_providers(root)
    server = make_server(host, port, upstream_url=resolved_upstream, controller=AdaptiveController(**options))
    def terminate(*_): raise SystemExit(0)
    try: signal.signal(signal.SIGTERM, terminate)
    except ValueError: pass
    log.info('governor listening on %s:%d upstream=%s', host, port, resolved_upstream)
    print(f'cus governor: http://{host}:{port} -> {resolved_upstream}', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt: pass
    finally: server.server_close()
    return 0
def plist_path(home): return Path(home) / 'Library/LaunchAgents' / (LABEL + '.plist')
def systemd_unit_path(home): return Path(home) / '.config/systemd/user' / SYSTEMD_UNIT
def install_governor(core=None, host=DEFAULT_HOST, port=DEFAULT_PORT, init_inflight=None,
                     max_inflight=None, max_rps=None, upstream_url=None, run=None):
    import plistlib, shlex, shutil, subprocess
    core, run = core or sys.modules[__name__], run or subprocess.run
    check_host(host)
    home, root = Path(getattr(core, 'HOME', HOME)), Path(getattr(core, 'ROOT', ROOT))
    source = Path(getattr(core, '__file__', __file__)).resolve().parent
    resolved_upstream = resolve_upstream(root, upstream_url)
    logs = root / 'logs'
    logs.mkdir(parents=True, exist_ok=True, mode=0o700)
    python_bin = source / '.venv/bin/python'
    python_exec = str(python_bin) if python_bin.exists() else sys.executable
    args = [python_exec, str(source / 'subswitch.py'), 'governor', '--host', host, '--port', str(port),
            '--upstream', resolved_upstream]
    for flag, value in (('--init-inflight', init_inflight), ('--max-inflight', max_inflight), ('--max-rps', max_rps)):
        if value is not None: args += [flag, str(value)]
    if sys.platform == 'linux':
        unit = systemd_unit_path(home)
        unit.parent.mkdir(parents=True, exist_ok=True)
        env_lines = ['Environment=PYTHONUNBUFFERED=1']
        if os.environ.get('SUBSWITCH_HOME'): env_lines.append(f'Environment=SUBSWITCH_HOME={os.environ["SUBSWITCH_HOME"]}')
        unit.write_text('[Unit]\nDescription=cus adaptive concurrency/TPS governor\nAfter=network-online.target\n\n[Service]\n'
                        f'WorkingDirectory={root}\n' + '\n'.join(env_lines) + '\n' +
                        f'ExecStart={shlex.join(args)}\nRestart=always\nRestartSec=3\nOOMScoreAdjust=-200\nMemoryMax=512M\n\n'
                        '[Install]\nWantedBy=default.target\n')
        run(['systemctl', '--user', 'daemon-reload'], check=False)
        completed = run(['systemctl', '--user', 'enable', '--now', SYSTEMD_UNIT], capture_output=True, text=True)
        if completed.returncode != 0: raise ValueError('systemctl enable failed: ' + (completed.stderr or '').strip())
        print(f'已安装并启动 {unit}\n端点：http://{host}:{port}/governor/status  日志：{logs}/governor.log')
        return 0
    claude = shutil.which('claude')
    path = ':'.join(dict.fromkeys(([str(Path(claude).parent)] if claude else []) + [str(home / '.local/bin'), '/opt/homebrew/bin', '/usr/local/bin', '/usr/bin', '/bin', '/usr/sbin', '/sbin']))
    env = {'PATH': path, 'PYTHONUNBUFFERED': '1'}
    if os.environ.get('SUBSWITCH_HOME'): env['SUBSWITCH_HOME'] = os.environ['SUBSWITCH_HOME']
    target = plist_path(home)
    target.parent.mkdir(parents=True, exist_ok=True)
    data = {'Label': LABEL, 'ProgramArguments': args, 'RunAtLoad': True, 'KeepAlive': True, 'ThrottleInterval': 30,
            'WorkingDirectory': str(root), 'EnvironmentVariables': env,
            'StandardOutPath': str(logs / 'governor.launchd.log'), 'StandardErrorPath': str(logs / 'governor.launchd.log')}
    target.write_bytes(plistlib.dumps(data))
    domain = f'gui/{os.getuid()}'
    run(['launchctl', 'bootout', f'{domain}/{LABEL}'], capture_output=True)
    for _ in range(100):
        if run(['launchctl', 'print', f'{domain}/{LABEL}'], capture_output=True).returncode != 0:
            break
        time.sleep(0.1)
    completed = run(['launchctl', 'bootstrap', domain, str(target)], capture_output=True, text=True)
    if completed.returncode != 0:
        raise ValueError('launchctl bootstrap failed: ' + (completed.stderr or '').strip())
    print(f'已安装并加载 {target}\n端点：http://{host}:{port}/governor/status  日志：{logs}/governor.log')
    return 0
def uninstall_governor(core=None, run=None):
    import subprocess
    core, run = core or sys.modules[__name__], run or subprocess.run
    home = Path(getattr(core, 'HOME', HOME))
    if sys.platform == 'linux':
        run(['systemctl', '--user', 'disable', '--now', SYSTEMD_UNIT], capture_output=True)
        unit = systemd_unit_path(home)
        if unit.exists(): unit.unlink()
        run(['systemctl', '--user', 'daemon-reload'], capture_output=True)
        print(f'已卸载 {SYSTEMD_UNIT}')
        return 0
    run(['launchctl', 'bootout', f'gui/{os.getuid()}/{LABEL}'], capture_output=True)
    target = plist_path(home)
    if target.exists(): target.unlink()
    print(f'已卸载 {LABEL}')
    return 0
def fetch_status(host=DEFAULT_HOST, port=DEFAULT_PORT, timeout=1.0):
    connection = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        connection.request('GET', '/governor/status')
        response = connection.getresponse()
        data = response.read(65536)
        if response.status != 200: raise ValueError(f'governor status HTTP {response.status}')
        return json.loads(data)
    finally: connection.close()
def print_status(s):
    counts = s.get('status_counts', {})
    print(f"limit={s.get('active_limit')} (float {s.get('limit')}), inflight={s.get('inflight')}, "
          f"queued={s.get('queued')}, rps={s.get('rps')}, cooldown={s.get('cooldown_remaining_s')}s")
    print(f"rpm={s.get('rpm_60s')}, in={s.get('input_tps_60s')} tps, out={s.get('output_tps_60s')} tps, "
          f"ttft p50/p95={s.get('ttft_p50_ms')}/{s.get('ttft_p95_ms')}ms")
    print(f"429/5xx/403={counts.get('429', 0)}/{counts.get('5xx', 0)}/{counts.get('403', 0)}, "
          f"ban_shield_trips={s.get('ban_shield_trips')}, providers={s.get('per_provider', {})}")
def command(core, args):
    if getattr(args, 'install', False) and getattr(args, 'uninstall', False):
        raise ValueError('Use either --install or --uninstall.')
    host, port = getattr(args, 'host', None) or DEFAULT_HOST, getattr(args, 'port', None) or DEFAULT_PORT
    check_host(host)
    if getattr(args, 'status', False):
        if getattr(args, 'install', False) or getattr(args, 'uninstall', False):
            raise ValueError('--status cannot be combined with --install/--uninstall.')
        try:
            status = fetch_status(host, port)
        except (OSError, ValueError, http.client.HTTPException):
            print(f'cus governor 未运行：http://{host}:{port}（CUS_GOVERNOR=0 可关闭自动接入）', file=sys.stderr)
            return 1
        if getattr(args, 'json', False):
            print(json.dumps(status, ensure_ascii=False, indent=2))
        else:
            print_status(status)
        return 0
    options = {name: getattr(args, name, None) for name in ('init_inflight', 'max_inflight', 'max_rps')}
    upstream_url = getattr(args, 'upstream', None)
    if getattr(args, 'uninstall', False):
        return uninstall_governor(core)
    if getattr(args, 'install', False):
        return install_governor(core, host, port, upstream_url=upstream_url, **options)
    return serve(core, host, port, upstream_url=upstream_url, **options)
def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(prog='cus-governor')
    specs = (('--host', {'default': DEFAULT_HOST}), ('--port', {'type': int, 'default': DEFAULT_PORT}),
             ('--upstream', {}),
             ('--init-inflight', {'type': float}), ('--max-inflight', {'type': int}),
             ('--max-rps', {'type': float}), ('--install', {'action': 'store_true'}),
             ('--uninstall', {'action': 'store_true'}), ('--status', {'action': 'store_true'}),
             ('--json', {'action': 'store_true'}))
    for flags, kwargs in specs: parser.add_argument(flags, **kwargs)
    return command(sys.modules[__name__], parser.parse_args(argv))
if __name__ == '__main__':
    try: sys.exit(main())
    except (ValueError, OSError) as error:
        print('cus governor: ' + (str(error) if isinstance(error, ValueError) else type(error).__name__), file=sys.stderr)
        sys.exit(2)
