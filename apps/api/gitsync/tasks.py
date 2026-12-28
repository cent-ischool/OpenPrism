import logging

from celery import shared_task
from celery.exceptions import SoftTimeLimitExceeded

from common import metrics
from common.locks import try_lock
from integrations.github import GitHubError
from jobs.models import Job
from jobs.tasks import ACTIVE, finish

from . import engine

log = logging.getLogger(__name__)
LIMITS = {'soft_time_limit': 780, 'time_limit': 840}   # below the broker's visibility timeout (900 s, #228)


def _run(job_id, work):
    """Run `work(job, progress)` once, however often the task is delivered."""
    with try_lock(f'gitsync-job:{job_id}') as mine:
        job = Job.objects.filter(pk=job_id).first() if mine else None
        if job is None or job.status not in ACTIVE:
            return
        job.status = Job.RUNNING
        job.save(update_fields=['status', 'updated_at'])

        def progress(info):
            Job.objects.filter(pk=job.pk, status=Job.RUNNING).update(result={**job.result, 'progress': info}, updated_at=_now())

        try:
            work(job, progress)
        except engine.Superseded:
            return
        except GitHubError as exc:
            finish(job, Job.FAILED, str(exc), {'code': exc.code})
        except SoftTimeLimitExceeded:
            finish(job, Job.FAILED, 'GitHub took too long. Try again, or link a smaller folder.')
        except Exception:
            log.exception('github job %s crashed', job_id)
            metrics.job_crashed(job.type)
            finish(job, Job.FAILED, 'Something went wrong. Nothing was changed.')


def _now():
    from django.utils import timezone
    return timezone.now()


@shared_task(name='gitsync.tasks.import_project', ignore_result=True, **LIMITS)
def import_project(job_id):
    _run(job_id, engine.import_project)


@shared_task(name='gitsync.tasks.pull', ignore_result=True, **LIMITS)
def pull(job_id):
    _run(job_id, engine.pull)


@shared_task(name='gitsync.tasks.push', ignore_result=True, **LIMITS)
def push(job_id):
    _run(job_id, engine.push)
