"""Metrics in the Prometheus text format, served by every api process at /metrics (#126, deploy/monitoring/README.md).

Three sources. This process: requests and websockets (sum them over the pods). Redis: counters the Celery workers add to
(they have no port to scrape). Read at scrape time: queues, jobs, services, backups. The last two are the same whichever
api answers, so queries take max(), never sum(). Labels are a fixed, small set: never a user, project or path."""
import logging
import threading
import time

import redis
from django.conf import settings
from django.db import close_old_connections, connection
from django.utils import timezone
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, disable_created_metrics, generate_latest
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily, HistogramMetricFamily

log = logging.getLogger(__name__)
disable_created_metrics()
registry = CollectorRegistry()
REQUESTS = Counter('openprism_http_requests', 'Requests answered.', ['method', 'route', 'status'], registry=registry)
LATENCY = Histogram('openprism_http_request_duration_seconds', 'Time until the response began.', ['route'], registry=registry,
                    buckets=(.025, .05, .1, .25, .5, 1, 2.5, 5, 10, 30, 60))
WEBSOCKETS = Gauge('openprism_websockets_open', 'Live-editing connections open in this process.', registry=registry)

KEY = 'openprism:metrics'      # a Redis hash: "<metric>|<label>|<field>" -> number
TASK_BUCKETS = (.1, .5, 1., 2.5, 5., 10., 20., 30., 60., 120., 300., 600., 1800.)
CACHE_SECONDS = 10
_lock = threading.Lock()
_cached = None
_redis = None


def _client():
    global _redis
    if _redis is None:
        _redis = redis.Redis.from_url(settings.REDIS_URL, socket_timeout=1, socket_connect_timeout=1, decode_responses=True)
    return _redis


def _add(fields):
    """Counting must never fail or slow the work that is counted."""
    try:
        pipe = _client().pipeline(transaction=False)
        for field, amount in fields:
            pipe.hincrbyfloat(KEY, field, amount)
        pipe.execute()
    except redis.RedisError as exc:
        log.warning('metrics not recorded: %s', exc.__class__.__name__)


def job_crashed(kind):
    """A job that ended through our fault (an exception, a time limit, a dead worker), not one whose document or
    provider was at fault: only these raise an alert."""
    _add([(f'crash|{kind}|n', 1)])


def task_done(name, state, seconds):
    _add([(f'task|{name}|{state}', 1), (f'seconds|{name}|sum', seconds), (f'seconds|{name}|n', 1),
          *((f'seconds|{name}|{b}', 1) for b in TASK_BUCKETS if seconds <= b)])


def _from_redis():
    crashes = CounterMetricFamily('openprism_job_crashes', 'Jobs ended by an exception, a time limit or a dead worker.', labels=['type'])
    tasks = CounterMetricFamily('openprism_tasks', 'Celery tasks finished.', labels=['task', 'state'])
    seconds, found = {}, _client().hgetall(KEY)
    from jobs.models import Job
    for kind, _ in Job.TYPES:       # zeros too: a counter that first appears as 1 shows no increase to alert on
        crashes.add_metric([kind], float(found.get(f'crash|{kind}|n', 0)))
    for field, value in found.items():
        metric, label, sub = field.split('|')
        if metric == 'crash':
            continue
        if metric == 'task':
            tasks.add_metric([label, sub], float(value))
        else:
            seconds.setdefault(label, {})[sub] = float(value)
    durations = HistogramMetricFamily('openprism_task_duration_seconds', 'How long Celery tasks ran.', labels=['task'])
    for name, h in seconds.items():
        buckets = [(str(b), h.get(str(b), 0)) for b in TASK_BUCKETS] + [('+Inf', h.get('n', 0))]
        durations.add_metric([name], buckets, h.get('sum', 0))
    yield from (crashes, tasks, durations)


def _queues():
    from .status import QUEUES
    waiting = GaugeMetricFamily('openprism_queue_messages', 'Tasks waiting for a worker.', labels=['queue'])
    client = redis.Redis.from_url(settings.CELERY_BROKER_URL, socket_timeout=1, socket_connect_timeout=1)
    try:
        for queue in QUEUES:
            waiting.add_metric([queue], client.llen(queue))
    finally:
        client.close()
    yield waiting


def _jobs():
    from django.db.models import Count, Min, Q
    from jobs.models import Job
    now, active = timezone.now(), [Job.QUEUED, Job.RUNNING, Job.WAITING_IMAGES]
    current = GaugeMetricFamily('openprism_jobs', 'Unfinished jobs.', labels=['type', 'status'])
    counts = {(r['type'], r['status']): r['n'] for r in
              Job.objects.filter(status__in=active).order_by().values('type', 'status').annotate(n=Count('pk'))}
    oldest = GaugeMetricFamily('openprism_job_oldest_queued_seconds', 'How long the longest-waiting job has waited.', labels=['type'])
    since = {r['type']: r['at'] for r in Job.objects.filter(status=Job.QUEUED).order_by().values('type').annotate(at=Min('created_at'))}
    done = GaugeMetricFamily('openprism_jobs_finished_last_hour', 'Jobs that ended in the last hour, by outcome.', labels=['type', 'outcome'])
    hour = Job.objects.filter(updated_at__gte=now - timezone.timedelta(hours=1)).order_by().values('type')
    ended = {r['type']: r for r in hour.annotate(
        success=Count('pk', filter=Q(status=Job.SUCCESS)), cancelled=Count('pk', filter=Q(status=Job.FAILED, result__cancelled=True)),
        failed=Count('pk', filter=Q(status=Job.FAILED)))}
    for kind, _ in Job.TYPES:
        for status in active:
            current.add_metric([kind, status], counts.get((kind, status), 0))
        oldest.add_metric([kind], (now - since[kind]).total_seconds() if kind in since else 0)
        row = ended.get(kind, {'success': 0, 'failed': 0, 'cancelled': 0})
        for outcome, n in (('success', row['success']), ('failed', row['failed'] - row['cancelled']), ('cancelled', row['cancelled'])):
            done.add_metric([kind, outcome], n)
    yield from (current, oldest, done)


def _backups():
    from backups.models import BackupRun
    limit = GaugeMetricFamily('openprism_backup_max_age_seconds', 'The age at which the last good backup is too old; 0 = no backups scheduled.')
    limit.add_metric([], settings.BACKUP_MAX_AGE_HOURS * 3600)
    last = GaugeMetricFamily('openprism_backup_last_success_timestamp_seconds', 'Start of the last good backup; 0 = never.')
    good = BackupRun.objects.filter(ok=True).order_by('-started_at').first()
    last.add_metric([], good.started_at.timestamp() if good else 0)
    yield from (limit, last)


def _services():
    from . import status
    services = status.cached()['services']
    up = GaugeMetricFamily('openprism_service_up', 'What /api/status reports: 1 up, 0 down.', labels=['service'])
    for name, value in services.items():
        if name != 'workers':
            up.add_metric([name], value == 'up')
    for queue, value in services['workers'].items():
        up.add_metric([f'worker-{queue}'], value == 'up')
    yield up


class Shared:
    """A part that cannot be read is left out and reported; the rest is still served."""
    parts = {'redis': _from_redis, 'queues': _queues, 'jobs': _jobs, 'backups': _backups, 'services': _services}

    def describe(self):
        return []     # do not collect when the registry is built

    def collect(self):
        ok = GaugeMetricFamily('openprism_metrics_part_ok', 'Whether this part could be read for this scrape.', labels=['part'])
        for name, read in self.parts.items():
            try:
                found = list(read())
            except Exception as exc:
                log.warning('metrics: %s not available: %s', name, exc.__class__.__name__)
                found = []
            ok.add_metric([name], bool(found))
            yield from found
        yield ok
        info = GaugeMetricFamily('openprism_build_info', 'The running version.', labels=['version'])
        info.add_metric([settings.VERSION], 1)
        yield info


shared = CollectorRegistry()
shared.register(Shared())


def _shared_text():
    global _cached
    with _lock:
        if _cached is None or time.monotonic() - _cached[0] >= CACHE_SECONDS:
            try:
                close_old_connections()
                _cached = (time.monotonic(), generate_latest(shared))
            finally:
                connection.close()      # a pool thread must not keep its connection
        return _cached[1]


def text():
    return generate_latest(registry) + _shared_text()


def reset():
    global _cached
    _cached = None
