"""One worker at a time, across all workers, for as long as the block runs."""
import hashlib
from contextlib import contextmanager

from django.db import connection


@contextmanager
def try_lock(name):
    """Yields False at once if someone else holds `name`. Postgres frees it if the holder dies."""
    key = int.from_bytes(hashlib.sha256(name.encode()).digest()[:8], 'big', signed=True)
    with connection.cursor() as cur:
        cur.execute('SELECT pg_try_advisory_lock(%s)', [key])
        got = cur.fetchone()[0]
    try:
        yield got
    finally:
        if got:
            with connection.cursor() as cur:
                cur.execute('SELECT pg_advisory_unlock(%s)', [key])
