"""Hermetic governor tests: real loopback mock upstream, no LaunchAgent calls."""
import contextlib
import http.client
import importlib.util
import io
import json
import os
import plistlib
import sys
import threading
import time
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import cus_governor as g


class MockState:
    def __init__(self):
        self.lock = threading.Lock()
        self.requests = []
        self.retry_count = 0
        self.status_counts = {}
        self.first_sent = threading.Event()
        self.release_first = threading.Event()


class MockUpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        self._handle()

    do_POST = do_PUT = do_PATCH = do_DELETE = _handle = lambda self: self._handle()

    def _json(self, status, value, retry_after=None):
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        if retry_after is not None:
            self.send_header('Retry-After', retry_after)
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def _handle(self):
        length = int(self.headers.get('Content-Length') or 0)
        body = self.rfile.read(length) if length else b''
        state = self.server.state
        with state.lock:
            state.requests.append({'path': self.path, 'body': body,
                                   'headers': {k.lower(): v for k, v in self.headers.items()}})
        route = urlsplit(self.path).path
        if route == '/echo':
            return self._json(200, {'ok': True, 'usage': {'input_tokens': 12, 'output_tokens': 34}})
        if route == '/retry':
            with state.lock:
                state.retry_count += 1
                attempt = state.retry_count
            if attempt == 1:
                return self._json(429, {'error': 'slow down'}, retry_after='0')
            return self._json(200, {'ok': True, 'usage': {'input_tokens': 5, 'output_tokens': 7}})
        if route.startswith('/status/'):
            code = int(route.rsplit('/', 1)[1])
            with state.lock:
                state.status_counts[code] = state.status_counts.get(code, 0) + 1
            return self._json(code, {'error': code})
        if route == '/sse':
            return self._sse(state)
        self._json(404, {'error': 'not found'})

    def _sse(self, state):
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Transfer-Encoding', 'chunked')
        self.end_headers()

        def chunk(data):
            self.wfile.write(f'{len(data):X}\r\n'.encode() + data + b'\r\n')
            self.wfile.flush()

        first = b'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":11,"output_tokens":1}}}\n\n'
        second = b'event: message_delta\ndata: {"type":"message_delta","usage":{"output_tokens":19}}\n\n'
        try:
            chunk(first)
            state.first_sent.set()
            state.release_first.wait(3.0)
            chunk(second)
            self.wfile.write(b'0\r\n\r\n')
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            state.release_first.set()


class MockUpstream:
    def __init__(self):
        self.state = MockState()
        self.httpd = ThreadingHTTPServer(('127.0.0.1', 0), MockUpstreamHandler)
        self.httpd.daemon_threads = True
        self.httpd.state = self.state
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def port(self):
        return self.httpd.server_address[1]

    @property
    def url(self):
        return f'http://127.0.0.1:{self.port}'

    def close(self):
        self.state.release_first.set()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(3)


@pytest.fixture
def upstream():
    mock = MockUpstream()
    try:
        yield mock
    finally:
        mock.close()


@contextlib.contextmanager
def running_governor(upstream, **options):
    options.setdefault('limit', 8)
    options.setdefault('rps', 1000.0)
    options.setdefault('burst', 100.0)
    controller = g.AdaptiveController(**options)
    httpd = g.make_server('127.0.0.1', 0, upstream_url=upstream.url, controller=controller)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd.server_address[1], controller
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(3)


def http_request(port, method='POST', path='/echo', body=b'{}', headers=None, timeout=5):
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=timeout)
    try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        connection.close()


def wait_until(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def load_subswitch():
    spec = importlib.util.spec_from_file_location('subswitch_under_test', ROOT / 'subswitch.py')
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_constants_loopback_and_retry_after():
    assert (g.DEFAULT_HOST, g.DEFAULT_PORT, g.LABEL) == ('127.0.0.1', 18672, 'com.subswitch.cus-governor')
    for host in ('127.0.0.1', '::1'):
        assert g.check_host(host) == host
    for host in ('0.0.0.0', 'localhost', 'example.com'):
        with pytest.raises(ValueError):
            g.check_host(host)
    with pytest.raises(ValueError):
        g.GovernorServer(('127.0.0.1', 0), upstream_url='http://192.0.2.10:8080')
    assert g.parse_retry_after('2.5') == 2.5
    assert g.parse_retry_after('not-a-date') is None
    future = time.strftime('%a, %d %b %Y %H:%M:%S GMT', time.gmtime(time.time() + 10))
    assert 7.0 <= g.parse_retry_after(future) <= 11.0


def test_acquire_slots_fifo_timeout_and_token_bucket():
    controller = g.AdaptiveController(limit=2, rps=1000, burst=100)
    assert controller.acquire(timeout_s=0.1)
    assert controller.acquire(timeout_s=0.1)
    assert controller.inflight == 2
    assert not controller.acquire(timeout_s=0.08)
    assert controller.inflight == 2
    controller.release()
    controller.release()
    assert controller.inflight == 0
    assert controller.acquire(timeout_s=0.1)
    controller.release()

    token_limited = g.AdaptiveController(limit=4, rps=0.5, burst=1.0)
    assert token_limited.acquire(timeout_s=0.1)
    assert not token_limited.acquire(timeout_s=0.05)
    assert token_limited.snapshot()['queued'] == 0
    token_limited.release()


def test_global_cooldown_blocks_acquire():
    controller = g.AdaptiveController(rps=1000, burst=100)
    controller.cooldown_until = controller.clock() + 0.15
    assert not controller.acquire(timeout_s=0.03)
    assert controller.snapshot()['cooldown_remaining_s'] > 0
    assert controller.acquire(timeout_s=0.4)
    controller.release()


def test_429_escalation_and_403_ban_shield():
    controller = g.AdaptiveController(limit=8, rps=3.5, rng=lambda a, b: 0.5)
    controller.on_response_headers(429, retry_after='2')
    assert controller.limit == 4.0
    assert controller.rps == pytest.approx(3.5 * 0.55)
    assert controller.consecutive_429 == 1
    assert 1.5 <= controller.snapshot()['cooldown_remaining_s'] <= 2.1
    controller.on_complete(429, clean=False)
    assert controller.limit == 4.0  # headers already applied the penalty once

    fallback = g.AdaptiveController(rng=lambda a, b: 0.5)
    fallback.on_response_headers(503)
    assert 2.0 <= fallback.snapshot()['cooldown_remaining_s'] <= 7.0

    banned = g.AdaptiveController(limit=8)
    banned.on_response_headers(403)
    assert banned.limit == 2.0
    assert banned.ban_shield_trips == 1
    assert 29.0 <= banned.snapshot()['cooldown_remaining_s'] <= 30.1
    banned.on_complete(403)
    assert banned.ban_shield_trips == 1


def test_aimd_vegas_and_rolling_metrics():
    controller = g.AdaptiveController(limit=8, rps=3.5, known_providers=('relay-main', 'relay-fast'))
    controller.on_complete(200, ttft_ms=100, inflight_at_start=4, provider='relay-main',
                           input_tokens=120, output_tokens=600)
    assert controller.limit == pytest.approx(8.25)
    assert controller.rps == pytest.approx(3.5 * 1.04)
    snapshot = controller.snapshot()
    assert snapshot['active_limit'] == 8
    assert snapshot['rpm_60s'] == 1
    assert snapshot['input_tps_60s'] == 2.0
    assert snapshot['output_tps_60s'] == 10.0
    assert snapshot['ttft_p50_ms'] == 100.0
    assert snapshot['ttft_p95_ms'] == 100.0
    assert snapshot['status_counts']['2xx'] == 1
    assert snapshot['per_provider']['relay-main'] == 1

    vegas = g.AdaptiveController(limit=8, rps=3.5)
    vegas.ema_ttft = 1000.0
    vegas.on_complete(200, ttft_ms=13000, inflight_at_start=8)
    assert vegas.limit == pytest.approx(6.8)
    assert vegas.rps == pytest.approx(3.5 * 0.9)

    unsaturated = g.AdaptiveController(limit=8)
    unsaturated.on_complete(200, ttft_ms=100, inflight_at_start=1)
    assert unsaturated.limit == 8.0


def test_health_and_status_bypass_cooldown(upstream):
    controller = g.AdaptiveController()
    controller.cooldown_until = controller.clock() + 60
    httpd = g.make_server('127.0.0.1', 0, upstream_url=upstream.url, controller=controller)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        port = httpd.server_address[1]
        status, _, body = http_request(port, 'GET', '/governor/health', body=None)
        assert status == 200
        assert json.loads(body) == {'ok': True, 'service': 'cus-governor'}
        status, _, body = http_request(port, 'GET', '/governor/status', body=None)
        assert status == 200
        data = json.loads(body)
        assert data['cooldown_remaining_s'] > 50
        assert {'limit', 'active_limit', 'inflight', 'queued', 'rps', 'rpm_60s',
                'input_tps_60s', 'output_tps_60s', 'ttft_p50_ms', 'ttft_p95_ms',
                'status_counts', 'ban_shield_trips', 'per_provider', 'uptime_s'} <= set(data)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(3)


def test_proxy_preserves_relay_auth_and_strips_cus_headers(upstream):
    with running_governor(upstream) as (port, controller):
        status, _, body = http_request(port, 'POST', '/echo', b'{"model":"x"}', {
            'Content-Type': 'application/json', 'X-Relay-Api-Key': 'test-secret',
            'X-Cus-Provider': 'relay-main', 'X-Cus-Internal': 'strip-me'})
        assert status == 200
        assert json.loads(body)['ok'] is True
        request = upstream.state.requests[-1]
        assert request['path'] == '/echo'
        assert request['body'] == b'{"model":"x"}'
        assert request['headers']['x-relay-api-key'] == 'test-secret'
        assert 'x-cus-provider' not in request['headers']
        assert 'x-cus-internal' not in request['headers']
        assert wait_until(lambda: controller.snapshot()['output_tps_60s'] > 0)
        snapshot = controller.snapshot()
        assert snapshot['input_tps_60s'] == pytest.approx(12 / 60, abs=0.001)
        assert snapshot['output_tps_60s'] == pytest.approx(34 / 60, abs=0.001)
        assert snapshot['per_provider']['relay-main'] == 1
        assert snapshot['inflight'] == 0


def test_sse_first_chunk_flushed_before_upstream_finishes(upstream):
    with running_governor(upstream) as (port, controller):
        connection = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        try:
            connection.request('POST', '/sse', body=b'{}', headers={'X-Cus-Provider': 'relay-fast'})
            response = connection.getresponse()
            assert response.status == 200
            first = response.read1(4096)
            assert b'message_start' in first
            assert upstream.state.first_sent.is_set()
            upstream.state.release_first.set()
            rest = response.read()
            assert b'message_delta' in rest
        finally:
            upstream.state.release_first.set()
            connection.close()
        assert wait_until(lambda: controller.snapshot()['output_tps_60s'] > 0)
        snapshot = controller.snapshot()
        assert snapshot['input_tps_60s'] == pytest.approx(11 / 60, abs=0.001)
        assert snapshot['output_tps_60s'] == pytest.approx(19 / 60, abs=0.001)
        assert snapshot['ttft_p50_ms'] > 0
        assert snapshot['per_provider']['relay-fast'] == 1
        assert wait_until(lambda: controller.snapshot()['inflight'] == 0)


def test_429_is_retried_once_and_401_403_are_not(upstream):
    with running_governor(upstream) as (port, controller):
        status, _, body = http_request(port, 'POST', '/retry')
        assert status == 200
        assert json.loads(body)['ok'] is True
        assert upstream.state.retry_count == 2
        assert wait_until(lambda: controller.snapshot()['status_counts']['429'] == 1)
        snapshot = controller.snapshot()
        assert snapshot['status_counts']['2xx'] == 1
        assert wait_until(lambda: controller.snapshot()['inflight'] == 0)

    for code in (401, 403):
        mock = MockUpstream()
        try:
            with running_governor(mock) as (port, controller):
                status, _, _ = http_request(port, 'POST', f'/status/{code}')
                assert status == code
                assert mock.state.status_counts[code] == 1
                assert controller.ban_shield_trips == 1
                assert wait_until(lambda: controller.snapshot()['inflight'] == 0)
        finally:
            mock.close()


def test_absolute_url_is_not_an_open_proxy(upstream):
    with running_governor(upstream) as (port, _):
        status, _, body = http_request(port, 'GET', 'http://192.0.2.10/echo', body=None)
        assert status == 400
        assert json.loads(body)['error'] == 'absolute URLs are not accepted'
        assert upstream.state.requests == []


def test_subswitch_environment_routes_only_governed_and_preserves_auth(tmp_path):
    subswitch = load_subswitch()
    home, root = tmp_path / 'home', tmp_path / 'switch'
    (home / '.codex').mkdir(parents=True)
    (home / '.codex/config.toml').write_text('''
[model_providers.alpha]
base_url = "https://api.alpha.example/"
experimental_bearer_token = "secret-a"
[model_providers.relay]
base_url = "https://relay.example.com/v1"
[model_providers.relay.http_headers]
x-relay-api-key = "secret-b"
''')
    subswitch.write(root / 'providers.json', {
        'alpha': {'kind': 'anthropic', 'base_url': 'https://api.alpha.example/anthropic', 'model': 'alpha-model', 'source': 'codex:alpha'},
        'relay-main': {'kind': 'anthropic', 'base_url': 'https://relay.example.com', 'model': 'provider/main-model', 'source': 'codex:relay', 'auth_header': 'x-relay-api-key', 'governed': True},
    })
    with patch.object(subswitch, 'HOME', home), patch.object(subswitch, 'ROOT', root):
        providers = subswitch.catalog()
        with patch.object(subswitch, 'governor_url_if_healthy', return_value='http://127.0.0.1:18672') as healthy:
            env, pinned = subswitch.environment('relay-main', providers['relay-main'])
        assert pinned['ANTHROPIC_BASE_URL'] == 'http://127.0.0.1:18672'
        assert pinned['ANTHROPIC_AUTH_TOKEN'] == 'secret-b'
        headers = pinned['ANTHROPIC_CUSTOM_HEADERS']
        assert 'x-relay-api-key: secret-b' in headers
        assert 'x-cus-provider: relay-main' in headers
        assert env['ANTHROPIC_BASE_URL'] == 'http://127.0.0.1:18672'

        with patch.object(subswitch, 'governor_url_if_healthy') as healthy:
            alpha, _ = subswitch.environment('alpha', providers['alpha'])
            healthy.assert_not_called()
        assert alpha['ANTHROPIC_BASE_URL'] == 'https://api.alpha.example/anthropic'

        with patch.object(subswitch, 'governor_url_if_healthy', return_value=None):
            _, pinned = subswitch.environment('relay-main', providers['relay-main'])
        assert pinned['ANTHROPIC_BASE_URL'] == 'https://relay.example.com'
        assert pinned['ANTHROPIC_CUSTOM_HEADERS'] == 'x-relay-api-key: secret-b'


def test_governor_health_helper_and_status_json_cli(upstream):
    subswitch = load_subswitch()
    with running_governor(upstream) as (port, _):
        assert subswitch.governor_url_if_healthy(port, timeout=1.0) == f'http://127.0.0.1:{port}'
        with patch.dict(os.environ, {'CUS_GOVERNOR': 'off'}):
            assert subswitch.governor_url_if_healthy(port, timeout=1.0) is None
        output = io.StringIO()
        with redirect_stdout(output):
            assert subswitch.main(['governor', '--status', '--json', '--host', '127.0.0.1', '--port', str(port)]) == 0
        status = json.loads(output.getvalue())
        assert status['inflight'] == 0
        assert isinstance(status['per_provider'], dict)


def test_install_and_uninstall_only_write_temp_plist_with_fake_launchctl(tmp_path):
    home, root = tmp_path / 'home', tmp_path / 'switch'
    core = SimpleNamespace(HOME=home, ROOT=root, __file__=str(ROOT / 'subswitch.py'))
    calls = []

    class Result:
        def __init__(self, code=0):
            self.returncode, self.stderr = code, ''

    def fake_run(command, **kwargs):
        calls.append(command)
        return Result(1 if command[:2] == ['launchctl', 'print'] else 0)

    with patch.object(g, 'setup_logging'), patch.object(g.sys, 'platform', 'darwin'):
        assert g.install_governor(core, port=18672, max_inflight=12, upstream_url='https://relay.example.com', run=fake_run) == 0
        target = g.plist_path(home)
        data = plistlib.loads(target.read_bytes())
        assert data['Label'] == g.LABEL
        assert data['ProgramArguments'][2] == 'governor'
        assert '--max-inflight' in data['ProgramArguments']
        assert '--upstream' in data['ProgramArguments']
        assert data['StandardErrorPath'].endswith('governor.launchd.log')
        assert any(command[:3] == ['launchctl', 'bootstrap', f'gui/{os.getuid()}'] for command in calls)
        assert g.uninstall_governor(core, run=fake_run) == 0
        assert not target.exists()


def test_install_and_uninstall_systemd_on_linux(tmp_path):
    home, root = tmp_path / 'home', tmp_path / 'switch'
    core = SimpleNamespace(HOME=home, ROOT=root, __file__=str(ROOT / 'subswitch.py'))
    calls = []

    class Result:
        def __init__(self, code=0):
            self.returncode, self.stderr = code, ''

    def fake_run(command, **kwargs):
        calls.append(command)
        return Result(0)

    with patch.object(g, 'setup_logging'), patch.object(g.sys, 'platform', 'linux'):
        assert g.install_governor(core, port=18672, max_inflight=6, upstream_url='https://relay.example.com', run=fake_run) == 0
        unit = g.systemd_unit_path(home)
        text = unit.read_text()
        assert 'governor' in text and '--max-inflight 6' in text and '--upstream https://relay.example.com' in text
        assert 'OOMScoreAdjust=-200' in text
        assert ['systemctl', '--user', 'enable', '--now', g.SYSTEMD_UNIT] in calls
        assert g.uninstall_governor(core, run=fake_run) == 0
        assert not unit.exists()
