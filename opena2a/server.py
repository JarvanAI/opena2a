"""Read-only HTTP view of a configured Agent directory; loopback by default."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
import threading
import time
from urllib.parse import urlsplit

from .directory import read_directory

WEB_ROOT = Path(__file__).with_name('web')
REFRESH_SECONDS = 5


def load_demo_snapshot():
    """Read only the synthetic snapshot shipped with this package."""
    return json.loads(Path(__file__).with_name('demo_snapshot.json').read_text(encoding='utf-8'))


_STATIC = {
    '/': ('index.html', 'text/html; charset=utf-8'),
    '/style.css': ('style.css', 'text/css; charset=utf-8'),
    '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
    '/graph-model.js': ('graph-model.js', 'text/javascript; charset=utf-8'),
    '/graph-view.js': ('graph-view.js', 'text/javascript; charset=utf-8'),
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


def _create_readonly_server(host, port, assets, api_path, read_snapshot, error_message, *, allowed_hosts=None):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def parse_request(self):
            if not super().parse_request():
                return False
            if allowed_hosts is not None:
                hosts = self.headers.get_all('Host', [])
                permitted = allowed_hosts | {f'{name}:{self.server.server_port}' for name in allowed_hosts}
                if len(hosts) != 1 or hosts[0].lower() not in permitted:
                    self._respond(421, b'misdirected_request')
                    return False
            return True

        def _respond(self, status, body=b'', mime='text/plain; charset=utf-8'):
            self.send_response(status)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            if allowed_hosts is not None:
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.send_header('Content-Security-Policy', "default-src 'self'")
            if status == 405:
                self.send_header('Allow', 'GET')
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = urlsplit(self.path).path
            if path == api_path:
                try:
                    body = json.dumps(read_snapshot(), ensure_ascii=True).encode('utf-8')
                except Exception:
                    self._respond(500, error_message)
                    return
                self._respond(200, body, 'application/json; charset=utf-8')
                return
            resource = assets.get(path)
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


def create_server(config, port=8765, *, host='127.0.0.1', snapshot=None):
    """Bind the selected IPv4 address; caller owns serve_forever and close."""
    cache = _DirectoryCache(config) if snapshot is None else None
    return _create_readonly_server(
        host, port, _STATIC, '/api/directory', cache.get if cache else lambda: snapshot,
        b'directory_unavailable',
    )


def create_quota_server(port=53430, *, serve_host=None):
    """Serve the local quota database without opening any collection route."""
    from contextlib import closing

    from .quota.accounts import load_accounts
    from .quota.forecast import load_quota_rules
    from .quota.snapshot import read_snapshot
    from .store import open_db_readonly
    from .timeutil import utc_now

    def read_quota():
        with closing(open_db_readonly()) as conn:
            return read_snapshot(conn, load_accounts(), load_quota_rules(), utc_now())

    assets = {
        '/': ('quota.html', 'text/html; charset=utf-8'),
        '/quota.css': ('quota.css', 'text/css; charset=utf-8'),
        '/quota.js': ('quota.js', 'text/javascript; charset=utf-8'),
    }
    hosts = {'127.0.0.1', 'localhost'}
    if serve_host:
        hosts.add(serve_host.lower().rstrip('.'))
    return _create_readonly_server(
        '127.0.0.1', port, assets, '/api/quota', read_quota, b'quota_unavailable', allowed_hosts=hosts,
    )
