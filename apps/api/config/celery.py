import logging.config
import os
import time

from celery import Celery
from celery.signals import (before_task_publish, setup_logging, task_postrun, task_prerun, worker_init,
                            worker_process_init)

from .hardening import make_undumpable

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')

app = Celery('openprism')
app.config_from_object('django.conf:settings', namespace='CELERY')
app.autodiscover_tasks()


@worker_init.connect
def _hide_main_process(**kwargs):
    make_undumpable()  # the main worker process: holds the credentials every child inherits


@worker_process_init.connect
def _hide_pool_process(**kwargs):
    make_undumpable()  # each pool process: it is the direct parent of the TeX / plot subprocesses


@setup_logging.connect
def _our_logging(**kwargs):
    """Workers and beat log like the api (common/logs.py: format, request ids, redaction) instead of Celery's way."""
    from django.conf import settings
    logging.config.dictConfig(settings.LOGGING)


@before_task_publish.connect
def _pass_request_id(headers=None, **kwargs):
    from common.logs import request_id
    if headers is not None and request_id.get():
        headers['request_id'] = request_id.get()   # the worker's lines then carry the id of the request that asked


@task_prerun.connect
def _task_starts(task_id=None, task=None, **kwargs):
    from common import logs
    if not task.request.is_eager:
        logs.task_id.set(task_id or '')
        logs.request_id.set(getattr(task.request, 'request_id', None) or '')
    task.request.openprism_started = time.monotonic()


@task_postrun.connect
def _task_ends(task=None, state=None, **kwargs):
    from common import logs, metrics
    started = getattr(task.request, 'openprism_started', None)
    if started is not None and not task.request.is_eager:
        metrics.task_done(task.name, state or 'UNKNOWN', time.monotonic() - started)
    if not task.request.is_eager:      # an eager task runs inside a request: leave that request's id alone
        logs.task_id.set('')
        logs.request_id.set('')
