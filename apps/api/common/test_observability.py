"""Metrics, request ids, and logs that never hold a credential (#126)."""
import asyncio
import io
import json
import logging
import sys
import uuid
from unittest import mock

import httpx
from asgiref.testing import ApplicationCommunicator
from django.conf import settings
from django.db import DatabaseError
from django.test import SimpleTestCase, TransactionTestCase, override_settings

from jobs.models import Job
from jobs.tasks import reap_stale_jobs

from . import logs, metrics
from .observability import Observability


def fetch(path, headers=None):
    from config.asgi import application

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url='http://testserver') as client:
            return await client.get(path, headers=headers or {})
    return asyncio.run(go())


def value(text, start):
    """The sample whose line starts with `start`."""
    return next((float(line.rsplit(' ', 1)[1]) for line in text.splitlines() if line.startswith(start)), None)


class Capture:
    """Everything the root logger writes, through a formatter of ours."""

    def __init__(self, formatter):
        self.stream = io.StringIO()
        self.handler = logging.StreamHandler(self.stream)
        self.handler.setFormatter(formatter)

    def __enter__(self):
        logging.getLogger().addHandler(self.handler)
        return self

    def __exit__(self, *exc):
        logging.getLogger().removeHandler(self.handler)

    @property
    def text(self):
        return self.stream.getvalue()

    def lines(self):
        return [json.loads(line) for line in self.text.splitlines()]


SECRETS = {
    'url token': '/api/projects/1/blob?path=a.png&token=ut1.eyJhIjoxfQ:1abc:SECRETSIG',
    'websocket': '"WebSocket /api/collab?projectId=1&token=ut1.SECRETSIG" [accepted]',
    'oauth code': 'GET /api/auth/social/google/callback?state=SECRETSTATE&code=4/SECRETCODE',
    'bearer': 'Authorization: Bearer op2.SECRETSIG',
    'invite': 'token op2.SECRETSIG and pi1.SECRETSIG',
    'jwt': 'got eyJhbGciOi.eyJzdWIiOjF9.SECRETSIG',
    'provider key': 'Incorrect API key provided: sk-proj-SECRETKEY123',
    'redis url': 'Error connecting to redis://:SECRETPW@storage:6379/3',
}


class LogTests(SimpleTestCase):
    def record(self, message, **kw):
        return logging.LogRecord('x', logging.INFO, __file__, 1, message, (), kw.pop('exc_info', None), **kw)

    def test_no_credential_survives_in_either_format(self):
        for name, message in SECRETS.items():
            for formatter in (logs.JsonFormatter(), logs.TextFormatter()):
                with self.subTest(name, formatter=type(formatter).__name__):
                    out = formatter.format(self.record(message))
                    self.assertNotIn('SECRET', out)
                    self.assertIn('***', out)

    def test_ordinary_text_is_left_alone(self):
        text = 'compile exit code=1 for /api/projects/7/files?path=ch1.tex&limit=5 at https://openprism.example:8080/x'
        self.assertIn(text, logs.TextFormatter().format(self.record(text)))

    def test_tracebacks_are_redacted_and_extras_never_written(self):
        try:
            raise ValueError('refused: sk-SECRETKEY123')
        except ValueError:
            record = self.record('job failed', exc_info=sys.exc_info())
        record.data = {'args': ['SECRETARG']}        # as Celery attaches a task's arguments
        out = logs.JsonFormatter().format(record)
        self.assertNotIn('SECRET', out)
        self.assertIn('ValueError', json.loads(out)['exception'])
        self.assertEqual(len(out.splitlines()), 1)

    def test_uvicorn_cannot_write_past_the_formatter(self):
        for name in ('uvicorn', 'uvicorn.error', 'uvicorn.access', 'django', 'django.server'):
            self.assertEqual(settings.LOGGING['loggers'][name]['handlers'], [], name)
        self.assertFalse(settings.LOGGING['loggers']['uvicorn.access']['propagate'])


class RequestTests(TransactionTestCase):
    def setUp(self):
        metrics.reset()
        metrics._client().delete(metrics.KEY)

    def test_one_access_line_with_the_id_and_no_query(self):
        with Capture(logs.JsonFormatter()) as out:
            response = fetch('/api/projects/p1/blob?path=a.png&token=ut1.SECRETSIG', {'X-Request-ID': 'client-id-1'})
        self.assertEqual(response.headers['x-request-id'], 'client-id-1')
        self.assertNotIn('SECRET', out.text)
        line = next(x for x in out.lines() if x['logger'] == 'openprism.access')
        self.assertEqual((line['request_id'], line['path'], line['status'], line['method']),
                         ('client-id-1', '/api/projects/p1/blob', response.status_code, 'GET'))

    def test_an_unusable_id_is_replaced_and_probes_are_not_logged(self):
        with Capture(logs.JsonFormatter()) as out:
            response = fetch('/healthz', {'X-Request-ID': 'x"} {forged'})
        self.assertRegex(response.headers['x-request-id'], r'^[0-9a-f]{32}$')
        self.assertNotIn('openprism.access', out.text)

    def test_requests_are_counted_by_route_not_by_path(self):
        one, other = str(uuid.uuid4()), str(uuid.uuid4())
        fetch(f'/api/projects/{one}/tree')
        fetch(f'/api/projects/{other}/tree')
        fetch('/wp-login.php')
        text = fetch('/metrics', {'Host': '10.1.2.3:8000'}).text        # Prometheus scrapes the pod by its IP
        self.assertNotIn(one, text)
        self.assertNotIn('wp-login', text)
        self.assertGreaterEqual(value(text, 'openprism_http_requests_total{method="GET",route="unknown",status="404"}'), 1)
        self.assertRegex(text, r'openprism_http_requests_total\{method="GET",route="api/projects/[^"]*tree",status="401"\} [2-9]')

    def test_jobs_queues_services_and_crashes(self):
        Job.objects.create(type=Job.COMPILE, status=Job.FAILED)
        Job.objects.create(type=Job.AGENT, status=Job.FAILED, result={'cancelled': True})
        Job.objects.create(type=Job.COMPILE, status=Job.QUEUED)
        metrics.task_done('jobs.tasks.compile_project', 'SUCCESS', 7)
        text = fetch('/metrics').text
        for start, expected in {
            'openprism_jobs_finished_last_hour{outcome="failed",type="compile"}': 1,
            'openprism_jobs_finished_last_hour{outcome="failed",type="agent"}': 0,
            'openprism_jobs_finished_last_hour{outcome="cancelled",type="agent"}': 1,
            'openprism_jobs{status="queued",type="compile"}': 1,
            'openprism_job_crashes_total{type="compile"}': 0,
            'openprism_service_up{service="postgres"}': 1,
            'openprism_task_duration_seconds_bucket{le="5.0",task="jobs.tasks.compile_project"}': 0,
            'openprism_task_duration_seconds_bucket{le="10.0",task="jobs.tasks.compile_project"}': 1,
            'openprism_task_duration_seconds_count{task="jobs.tasks.compile_project"}': 1,
        }.items():
            self.assertEqual(value(text, start), expected, start)
        self.assertIsNotNone(value(text, 'openprism_queue_messages{queue="compile"}'))
        self.assertIn(f'version="{settings.VERSION}"', text)

    @override_settings(JOB_QUEUED_STALE_MINUTES=0, JOB_WAITING_STALE_MINUTES=0)
    def test_a_lost_job_is_a_crash_and_a_closed_page_is_not(self):
        Job.objects.create(type=Job.IMPORT, status=Job.QUEUED)
        Job.objects.create(type=Job.TRANSFER, status=Job.WAITING_IMAGES)
        self.assertEqual(reap_stale_jobs(), 2)
        text = fetch('/metrics').text
        self.assertEqual(value(text, 'openprism_job_crashes_total{type="import"}'), 1)
        self.assertEqual(value(text, 'openprism_job_crashes_total{type="transfer"}'), 0)

    def test_what_cannot_be_read_is_reported_and_the_rest_still_served(self):
        with mock.patch.dict(metrics.Shared.parts, {'jobs': mock.Mock(side_effect=DatabaseError('SECRET'))}):
            text = fetch('/metrics').text
        self.assertEqual(value(text, 'openprism_metrics_part_ok{part="jobs"}'), 0)
        self.assertEqual(value(text, 'openprism_metrics_part_ok{part="queues"}'), 1)
        self.assertNotIn('SECRET', text)

    def test_counting_never_fails_the_work(self):
        with mock.patch.object(metrics, '_client', side_effect=metrics.redis.ConnectionError):
            with self.assertLogs('common.metrics', 'WARNING'):
                metrics.job_crashed('compile')


class WebsocketTests(SimpleTestCase):
    def test_open_connections_are_counted_and_the_token_is_not_logged(self):
        async def app(scope, receive, send):
            await receive()
            await send({'type': 'websocket.accept'})
            await receive()

        async def go():
            ws = ApplicationCommunicator(Observability(app), {
                'type': 'websocket', 'path': '/api/collab', 'query_string': b'token=ut1.SECRETSIG', 'headers': []})
            await ws.send_input({'type': 'websocket.connect'})
            await ws.receive_output()
            during = metrics.WEBSOCKETS._value.get()
            await ws.send_input({'type': 'websocket.disconnect', 'code': 1001})
            await ws.wait()
            return during
        before = metrics.WEBSOCKETS._value.get()
        with Capture(logs.JsonFormatter()) as out:
            self.assertEqual(asyncio.run(go()), before + 1)
        self.assertEqual(metrics.WEBSOCKETS._value.get(), before)
        self.assertEqual(out.lines()[-1]['close_code'], 1001)
        self.assertNotIn('SECRET', out.text)


class TaskTests(SimpleTestCase):
    def test_the_request_id_travels_with_the_task(self):
        from config import celery as c
        headers, token = {}, logs.request_id.set('req-12345')
        try:
            c._pass_request_id(headers=headers)
        finally:
            logs.request_id.reset(token)
        self.assertEqual(headers, {'request_id': 'req-12345'})
        task = mock.Mock()
        task.name = 'jobs.tasks.compile_project'
        task.request = mock.Mock(request_id='req-12345', is_eager=False)
        with mock.patch.object(metrics, 'task_done') as done:
            c._task_starts(task_id='t1', task=task)
            line = json.loads(logs.JsonFormatter().format(logging.LogRecord('x', 20, '', 1, 'hi', (), None)))
            c._task_ends(task=task, state='SUCCESS')
        self.assertEqual((line['request_id'], line['task_id']), ('req-12345', 't1'))
        self.assertEqual(done.call_args.args[:2], ('jobs.tasks.compile_project', 'SUCCESS'))
        self.assertEqual(logs.request_id.get(), '')
