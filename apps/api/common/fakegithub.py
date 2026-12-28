"""A stand-in for api.github.com, for tests and local browser tests (#230, #236).

In tests: `fake = FakeGitHub(); override_settings(GITHUB_API_BASE=fake.url)`. As a server: `python -m common.fakegithub [port]`
(compose service `fake-github`), which knows the token DEMO_TOKEN."""
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

DEMO_TOKEN = 'github_pat_demo_0000000000_fake'


class FakeGitHub:
    """`tokens` maps a token to {'login', 'id', 'expires'?}. Every request is recorded in `requests` as {'method', 'path',
    'query', 'token', 'body'}. `replies` are given first, one per request: (status, body, headers), or None to answer normally."""

    def __init__(self, tokens=None, host='127.0.0.1', port=0):
        self.tokens = {DEMO_TOKEN: {'login': 'demo-user', 'id': 4242}} if tokens is None else tokens
        self.requests, self.replies, self.lock = [], [], threading.RLock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def _answer(self):
                raw = self.rfile.read(int(self.headers.get('Content-Length') or 0))
                url = urlsplit(self.path)
                token = (self.headers.get('Authorization') or '').removeprefix('Bearer ')
                req = {'method': self.command, 'path': url.path, 'query': {k: v[0] for k, v in parse_qs(url.query).items()},
                       'token': token, 'body': json.loads(raw) if raw else None}
                with outer.lock:
                    outer.requests.append(req)
                    reply = outer.replies.pop(0) if outer.replies else None
                    status, body, headers = (tuple(reply or outer.answer(req)) + ({},))[:3]
                payload = body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body)).encode()
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, str(v))
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = _answer

            def log_message(self, *a):
                pass

        self.server = ThreadingHTTPServer((host, port), Handler)
        self.server.daemon_threads = True
        self.url = f'http://127.0.0.1:{self.server.server_port}'
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def answer(self, req):
        user = self.tokens.get(req['token'])
        if user is None:
            return 401, {'message': 'Bad credentials'}
        if req['method'] == 'GET' and req['path'] == '/user':
            expires = {'GitHub-Authentication-Token-Expiration': user['expires']} if user.get('expires') else {}
            return 200, {'login': user['login'], 'id': user['id']}, expires
        return 404, {'message': 'Not Found'}

    def close(self):
        self.server.shutdown()
        self.server.server_close()


if __name__ == '__main__':
    fake = FakeGitHub(host='0.0.0.0', port=int(sys.argv[1]) if len(sys.argv) > 1 else 9098)
    print(f'fake GitHub on port {fake.server.server_port}', flush=True)
    threading.Event().wait()
