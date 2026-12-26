"""The outermost ASGI layer of the api (#126): request ids, the access log, request metrics and /metrics.

It sits outside Django so that it sees websockets and streams as well, and so that Prometheus, which scrapes a pod by its
IP, is not refused by ALLOWED_HOSTS. The web server proxies only /api, /admin and /static, so /metrics is not public."""
import logging
import re
import time
import uuid

from asgiref.sync import sync_to_async
from django.urls import Resolver404, resolve
from prometheus_client import CONTENT_TYPE_LATEST

from . import metrics
from .logs import request_id

log = logging.getLogger('openprism.access')
QUIET = ('/healthz', '/readyz', '/metrics')          # probes and scrapes: thousands of lines a day that say nothing
GIVEN = re.compile(r'^[\w.-]{8,64}$', re.ASCII)
METHODS = {'GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS'}


def route_of(path):
    """The URL pattern, so that ids in the path do not become labels."""
    try:
        return resolve(path).route
    except Resolver404:
        return 'unknown'


class Observability:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] not in ('http', 'websocket'):
            return await self.app(scope, receive, send)
        given = dict(scope['headers']).get(b'x-request-id', b'').decode('latin-1')
        rid = given if GIVEN.match(given) else uuid.uuid4().hex
        token = request_id.set(rid)
        try:
            if scope['type'] == 'websocket':
                await self.websocket(scope, receive, send)
            elif scope['path'] == '/metrics':
                await self.metrics(scope, send)
            else:
                await self.http(scope, receive, send, rid)
        finally:
            request_id.reset(token)

    async def http(self, scope, receive, send, rid):
        start, status, began = time.perf_counter(), None, None

        async def sending(message):
            nonlocal status, began
            if message['type'] == 'http.response.start':
                status, began = message['status'], time.perf_counter() - start
                message = {**message, 'headers': [*message.get('headers', []), (b'x-request-id', rid.encode())]}
            await send(message)
        try:
            await self.app(scope, receive, sending)
        except Exception:
            status = status or 500
            raise
        finally:
            status = status or 499            # the client left before an answer began
            path = scope['path']
            if path not in QUIET:
                route = route_of(path)
                method = scope['method'] if scope['method'] in METHODS else 'other'
                metrics.REQUESTS.labels(method, route, status).inc()
                metrics.LATENCY.labels(route).observe(began if began is not None else time.perf_counter() - start)
                self.line(f'{method} {path} {status}', method=method, path=path, status=status,
                          duration_ms=round((time.perf_counter() - start) * 1000))

    async def websocket(self, scope, receive, send):
        start, is_open, code = time.perf_counter(), False, None

        async def sending(message):
            nonlocal is_open, code
            if message['type'] == 'websocket.accept' and not is_open:
                is_open = True
                metrics.WEBSOCKETS.inc()
            elif message['type'] == 'websocket.close':
                code = message.get('code', 1000)
            await send(message)

        async def receiving():
            nonlocal code
            message = await receive()
            if message['type'] == 'websocket.disconnect' and code is None:
                code = message.get('code')
            return message
        try:
            await self.app(scope, receiving, sending)
        finally:
            if is_open:
                metrics.WEBSOCKETS.dec()
            self.line(f"WEBSOCKET {scope['path']} closed {code}", method='WEBSOCKET', path=scope['path'], close_code=code,
                      duration_ms=round((time.perf_counter() - start) * 1000))

    async def metrics(self, scope, send):
        body = await sync_to_async(metrics.text, thread_sensitive=False)()
        await send({'type': 'http.response.start', 'status': 200, 'headers': [
            (b'content-type', CONTENT_TYPE_LATEST.encode()), (b'content-length', str(len(body)).encode()), (b'cache-control', b'no-store')]})
        await send({'type': 'http.response.body', 'body': b'' if scope['method'] == 'HEAD' else body})

    @staticmethod
    def line(message, **fields):
        """`path` never holds the query string."""
        log.info(message, extra={'access': fields})
