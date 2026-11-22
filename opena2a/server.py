"""Read-only HTTP views of the local Agent directory and quota cache."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
import threading
import time
import tomllib

from .directory import read_directory
from .paths import config_dir

WEB_ROOT = Path(__file__).with_name('web')
REFRESH_SECONDS = 5


def load_demo_snapshot():
    """Read only the synthetic snapshot shipped with this package."""
    return json.loads(Path(__file__).with_name('demo_snapshot.json').read_text(encoding='utf-8'))


_STATIC = {
    '/': ('index.html', 'text/html; charset=utf-8'),
    '/quota': ('quota.html', 'text/html; charset=utf-8'),
    '/strategy': ('strategy.html', 'text/html; charset=utf-8'),
    '/navigation.css': ('navigation.css', 'text/css; charset=utf-8'),
    '/style.css': ('style.css', 'text/css; charset=utf-8'),
    '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
    '/graph-model.js': ('graph-model.js', 'text/javascript; charset=utf-8'),
    '/graph-view.js': ('graph-view.js', 'text/javascript; charset=utf-8'),
    '/quota.css': ('quota.css', 'text/css; charset=utf-8'),
    '/quota.js': ('quota.js', 'text/javascript; charset=utf-8'),
    '/strategy.css': ('strategy.css', 'text/css; charset=utf-8'),
    '/strategy.js': ('strategy.js', 'text/javascript; charset=utf-8'),
}


class _DirectoryCache:
    def __init__(self, config):
        self.config = config
        self.snapshot = None
        self.refreshed_at = float('-inf')
        self.lock = threading.Lock()

    def get(self):
        with self.lock:
            now = time.monotonic()
            if self.snapshot is None or now - self.refreshed_at >= REFRESH_SECONDS:
                self.snapshot = read_directory(self.config, self.snapshot)
                self.refreshed_at = time.monotonic()
            return self.snapshot


class _NumericHTTPServer(ThreadingHTTPServer):
    def server_bind(self):
        # Explicit IP binds need no reverse DNS, which can stall offline startup.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def _read_quota():
    from contextlib import closing

    from .quota.accounts import load_accounts
    from .quota.forecast import load_quota_rules
    from .quota.snapshot import read_snapshot
    from .store import open_db_readonly
    from .timeutil import utc_now

    with closing(open_db_readonly()) as conn:
        snapshot = read_snapshot(conn, load_accounts(), load_quota_rules(), utc_now(), include_history=True)
    try:
        with (config_dir() / 'account-labels.toml').open('rb') as stream:
            labels = tomllib.load(stream).get('labels')
    except (OSError, ValueError):
        return snapshot
    if isinstance(labels, dict):
        account_ids = {row['account'] for row in snapshot['rows']}
        display = {
            account: name.strip()
            for account, name in labels.items()
            if account in account_ids and isinstance(name, str)
            and name.isprintable() and 0 < len(name.strip()) <= 128
        }
        if display:
            snapshot['account_labels'] = display
    return snapshot


def _read_strategy():
    from .paths import data_dir
    from .strategy_view import strategy_view

    return strategy_view(data_dir() / 'strategy')


def create_server(config, port=8765, *, host='127.0.0.1', snapshot=None, serve_host=None):
    """Bind the read-only Web UI; a supplied directory snapshot keeps demo mode offline."""
    if snapshot is None:
        directory = _DirectoryCache(config).get
        quota = _read_quota
        strategy = _read_strategy
    else:
        directory = lambda: snapshot
        quota = lambda: {'demo': True, 'rows': [], 'balances': [], 'sources': {}, 'reset_credits': []}
        strategy = lambda: {'demo': True, 'snapshot': None, 'routes': []}
    api = {
        '/api/directory': (directory, b'directory_unavailable'),
        '/api/quota': (quota, b'quota_unavailable'),
        '/api/strategy': (strategy, b'strategy_unavailable'),
    }
    allowed_hosts = {'127.0.0.1', 'localhost'}
    if host != '0.0.0.0':
        allowed_hosts.add(host)
    if serve_host:
        allowed_hosts.add(serve_host.lower().rstrip('.'))

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def parse_request(self):
            if not super().parse_request():
                return False
            hosts = self.headers.get_all('Host', [])
            permitted = allowed_hosts | {f'{name}:{self.server.server_port}' for name in allowed_hosts}
            if len(hosts) != 1 or hosts[0].lower() not in permitted:
                self._respond(421, b'misdirected_request')
                return False
            return True

        def end_headers(self):
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Content-Security-Policy', "default-src 'self'")
            super().end_headers()

        def _respond(self, status, body=b'', mime='text/plain; charset=utf-8'):
            self.send_response(status)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            if status == 405:
                self.send_header('Allow', 'GET')
            self.end_headers()
            if self.command != 'HEAD':
                self.wfile.write(body)

        def do_GET(self):
            path = self.path.split('?', 1)[0]
            route = api.get(path)
            if route is not None:
                read_snapshot, error_message = route
                try:
                    body = json.dumps(read_snapshot(), ensure_ascii=True).encode('utf-8')
                except Exception:
                    self._respond(500, error_message)
                    return
                self._respond(200, body, 'application/json; charset=utf-8')
                return
            resource = _STATIC.get(path)
            if resource is None:
                self._respond(404, b'not_found')
                return
            try:
                body = (WEB_ROOT / resource[0]).read_bytes()
            except OSError:
                self._respond(500, b'resource_unavailable')
                return
            self._respond(200, body, resource[1])

        def __getattr__(self, name):
            if name.startswith('do_'):
                return lambda: self._respond(405, b'method_not_allowed')
            raise AttributeError(name)

    return _NumericHTTPServer((host, port), Handler)
