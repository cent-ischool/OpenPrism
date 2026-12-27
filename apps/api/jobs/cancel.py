"""Cancelling an AI job (#133).

The request is remembered in the shared (Redis) cache, by user and job id, so that it holds before the job row exists
(the editor picks the id itself and may cancel before its request has been handled) and so that a worker can look at it
often while a model call is running. The user id in the key keeps people from cancelling each other's jobs.

Ordering: the endpoint remembers first and then looks for the row; `ai.views.run_job` creates the row first and then asks
`requested()`. Whichever comes second sees the other."""
from django.core.cache import cache

from .models import Job

REMEMBER_SECONDS = 1800  # longer than any AI job runs


def _key(user_id, job_id):
    return f'job-cancel:{user_id}:{job_id}'


def request(user_id, job_id):
    cache.set(_key(user_id, job_id), 1, REMEMBER_SECONDS)


def requested(user_id, job_id):
    return bool(cache.get(_key(user_id, job_id)))


def end(job):
    """Record the cancelled outcome, which is what a waiting or polling client gets."""
    body = {'ok': False, 'error': 'Cancelled.', 'cancelled': True}
    job.status, job.error = Job.FAILED, 'Cancelled.'
    job.result = {**job.result, 'cancelled': True, 'body': body}
    job.save(update_fields=['status', 'error', 'result', 'updated_at'])
