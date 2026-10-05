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


def create_server(config, port=8765, *, host='127.0.0.1', snapshot=None):
    """Bind the selected IPv4 address; caller owns serve_forever and close."""
    cache = _DirectoryCache(config) if snapshot is None else None

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def _respond(self, status, body=b'', mime='text/plain; charset=utf-8'):
            self.send_response(status)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            if status == 405:
                self.send_header('Allow', 'GET')
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = urlsplit(self.path).path
            if path == '/api/directory':
                try:
                    body = json.dumps(snapshot if snapshot is not None else cache.get(), ensure_ascii=True).encode('utf-8')
                except Exception:
                    self._respond(500, b'directory_unavailable')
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
