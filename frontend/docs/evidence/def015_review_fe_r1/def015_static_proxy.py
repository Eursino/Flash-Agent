"""独立复审用：静态托管 dist/ 并把 /api 反代到真实后端（同源，避免 CORS/Origin 白名单噪声）。"""
from __future__ import annotations

import http.client
import json
import mimetypes
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DIST = Path('/opt/data/projects/flash-agent/frontend/flash-agent-frontend/dist')
BACKEND = ('127.0.0.1', 18016)
PORT = 5180
HOP = {'connection', 'keep-alive', 'transfer-encoding', 'upgrade', 'proxy-authenticate',
       'proxy-authorization', 'te', 'trailers', 'content-length', 'host'}


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *args):  # noqa: ANN001
        sys.stderr.write('proxy %s\n' % (fmt % args))

    def _body(self) -> bytes:
        length = int(self.headers.get('Content-Length') or 0)
        return self.rfile.read(length) if length else b''

    def _proxy(self, method: str) -> None:
        body = self._body()
        path = self.path
        conn = http.client.HTTPConnection(*BACKEND, timeout=30)
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
        conn.request(method, path, body=body or None, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        self.send_response(resp.status)
        for k, v in resp.getheaders():
            if k.lower() in HOP or k.lower() == 'set-cookie':
                continue
            self.send_header(k, v)
        for cookie in resp.headers.get_all('Set-Cookie') or []:
            self.send_header('Set-Cookie', cookie)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        conn.close()

    def _static(self) -> None:
        rel = self.path.split('?', 1)[0]
        if rel.startswith('/api'):
            return self._proxy('GET')
        target = DIST / rel.lstrip('/')
        if not target.is_file() or rel in ('/', ''):
            target = DIST / 'index.html'
        data = target.read_bytes()
        ctype = mimetypes.guess_type(str(target))[0] or 'application/octet-stream'
        self.send_response(200)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        self._static()

    def do_POST(self):  # noqa: N802
        self._proxy('POST')

    def do_PATCH(self):  # noqa: N802
        self._proxy('PATCH')

    def do_PUT(self):  # noqa: N802
        self._proxy('PUT')

    def do_DELETE(self):  # noqa: N802
        self._proxy('DELETE')


if __name__ == '__main__':
    os.chdir(DIST)
    print(f'static+proxy on http://127.0.0.1:{PORT} -> {BACKEND}', flush=True)
    ThreadingHTTPServer(('127.0.0.1', PORT), Handler).serve_forever()
