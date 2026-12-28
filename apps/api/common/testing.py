"""Helpers shared by test modules."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer


class FakeLLM:
    """A tiny OpenAI-compatible server. `replies` are popped per request; each request is recorded.
    A reply is a message (with a 'usage' key: also the answer's token counts), (status, text) for an error, or a function given the request handler."""

    def __init__(self, replies, models=None):
        # `models`: list of ids served at GET .../models, or a (status, text) tuple for an error; None = 404 (no list).
        self.replies, self.requests, self.models = list(replies), [], models
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                outer.requests.append({'path': self.path, 'auth': self.headers.get('Authorization'), 'body': None})
                if outer.models is None or not self.path.endswith('/models'):
                    self.send_response(404)
                    self.end_headers()
                    return
                if isinstance(outer.models, tuple):
                    self.send_response(outer.models[0])
                    self.end_headers()
                    self.wfile.write(outer.models[1].encode())
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps({'object': 'list', 'data': [{'id': m} for m in outer.models]}).encode())

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                outer.requests.append({'path': self.path, 'auth': self.headers.get('Authorization'), 'body': body})
                reply = outer.replies.pop(0) if outer.replies else {'content': 'default'}
                if callable(reply):  # does what it likes with the connection
                    return reply(self)
                if isinstance(reply, tuple):  # (status, text) for error responses
                    self.send_response(reply[0])
                    self.end_headers()
                    self.wfile.write(reply[1].encode())
                    return
                message = {k: v for k, v in reply.items() if k != 'usage'}
                payload = json.dumps({'choices': [{'message': message}], **({'usage': reply['usage']} if 'usage' in reply else {})}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *a):
                pass

        self.server = HTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.server.server_port}/v1'
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def tool_call(name, args, call_id='c1'):
    return {'content': None, 'tool_calls': [{'id': call_id, 'type': 'function',
                                             'function': {'name': name, 'arguments': json.dumps(args)}}]}


def stream_reply(events, pause=None, finish=True):
    """A FakeLLM reply that is streamed: each event is a delta (or, with an 'error' or 'choices' key, a whole event).
    `pause(n)` is called after the n-th event has been sent (from 1)."""
    def reply(handler):
        handler.send_response(200)
        handler.send_header('Content-Type', 'text/event-stream; charset=utf-8')
        handler.end_headers()
        for n, event in enumerate(events, 1):
            whole = event if {'error', 'choices'} & set(event) else {'choices': [{'index': 0, 'delta': event}]}
            handler.wfile.write(f'data: {json.dumps(whole, ensure_ascii=False)}\n\n'.encode())
            handler.wfile.flush()
            if pause:
                pause(n)
        if finish:
            handler.wfile.write(b'data: [DONE]\n\n')
    return reply


class FakeZotero:
    """A stand-in for api.zotero.org. `routes` maps a request path (no query) to a reply: (status, body, headers) where
    body is JSON-serialisable or a str (sent as is), or a callable(handler_query_dict) returning such a tuple. Every
    request is recorded as {'path', 'query', 'key', 'version'}. Use with override_settings(ZOTERO_API_BASE=fake.url)."""

    def __init__(self, routes=None):
        from urllib.parse import parse_qs, urlparse
        self.routes, self.requests = dict(routes or {}), []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                url = urlparse(self.path)
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                outer.requests.append({'path': url.path, 'query': query, 'key': self.headers.get('Zotero-API-Key'),
                                       'version': self.headers.get('Zotero-API-Version')})
                reply = outer.routes.get(url.path, (404, 'not found', {}))
                if callable(reply):
                    reply = reply(query)
                status, body, headers = (tuple(reply) + ({},))[:3]
                payload = (body if isinstance(body, str) else json.dumps(body)).encode()
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, str(v))
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *a):
                pass

        self.server = HTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.server.server_port}'
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
