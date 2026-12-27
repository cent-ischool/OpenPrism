"""What the model has written so far in a running AI job (#130): shown while it runs, never stored with the job.

It lives in the shared (Redis) cache only until the job ends; `GET /api/jobs/:id` returns it as `partialText`."""
from django.core.cache import cache

KEEP_SECONDS = 600  # a worker that dies leaves it behind
MAX_CHARS = 2000  # the end of the text: what is being written now


def _key(job_id):
    return f'job-partial:{job_id}'


def put(job_id, text):
    # Half of a surrogate pair may have arrived; it cannot be sent as UTF-8.
    cache.set(_key(job_id), text[-MAX_CHARS:].encode('utf-8', 'ignore').decode('utf-8'), KEEP_SECONDS)


def get(job_id):
    return cache.get(_key(job_id)) or ''


def clear(job_id):
    cache.delete(_key(job_id))
