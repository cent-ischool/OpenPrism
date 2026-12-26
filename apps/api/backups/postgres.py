"""pg_dump and psql on a Django database, with the password only in the child's environment."""
import os
import subprocess
import threading

from .store import BackupError


def _env(db):
    return {'PATH': os.environ.get('PATH', ''), 'HOME': '/tmp', 'LC_ALL': 'C.UTF-8', 'PGCONNECT_TIMEOUT': '15',
            'PGHOST': db['HOST'], 'PGPORT': str(db.get('PORT') or 5432), 'PGUSER': db['USER'], 'PGPASSWORD': db['PASSWORD'],
            'PGDATABASE': db['NAME']}


def _drain(pipe, into):
    """Read a child's stderr as it comes (a full pipe would block the child); keeps the end."""
    def run():
        for line in pipe:
            into.append(line.decode(errors='replace').rstrip())
            del into[:-20]
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def _finish(proc, thread, errors, what):
    code = proc.wait()
    thread.join(5)
    if code:
        raise BackupError(f"{what} failed: {' / '.join(errors[-4:]) or f'exit {code}'}"[:500])


def dump(db, sink):
    """Stream a dump of `db` into sink(readable). The dump is one consistent snapshot however long it takes."""
    errors = []
    proc = subprocess.Popen(['pg_dump', '--format=custom', '--no-owner', '--no-acl'], env=_env(db),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    thread = _drain(proc.stderr, errors)
    try:
        sink(proc.stdout)
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    finally:
        proc.stdout.close()
    _finish(proc, thread, errors, 'pg_dump')


def load(db, source):
    """Load a dump into the empty database `db`, all or nothing. It goes through psql in one transaction, and settings the
    dump sets that an older server does not know (pg_dump 17: transaction_timeout) are left out."""
    env, reading, writing = _env(db), [], []
    restore = subprocess.Popen(['pg_restore', '--no-owner', '--no-acl', '--file=-'], env=env,
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    psql = subprocess.Popen(['psql', '-X', '-q', '--single-transaction', '-v', 'ON_ERROR_STOP=1', '-o', '/dev/null', '-f', '-'], env=env,
                            stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    threads = _drain(restore.stderr, reading), _drain(psql.stderr, writing)

    def feed():
        try:
            for chunk in iter(lambda: source.read(1024 * 1024), b''):
                restore.stdin.write(chunk)
        except (OSError, ValueError):
            pass  # pg_restore went away; its exit code says why
        finally:
            try:
                restore.stdin.close()
            except OSError:
                pass
    feeder = threading.Thread(target=feed, daemon=True)
    feeder.start()
    complete = False
    try:
        header = True
        for line in restore.stdout:
            if header and line.startswith(b'SET transaction_timeout'):
                continue
            if line.startswith((b'CREATE ', b'COPY ')):
                header = False
            psql.stdin.write(line)
        complete = restore.wait() == 0
        if not complete:
            psql.kill()  # before it sees the end of its input, which would commit half a dump
        psql.stdin.close()
    except OSError:
        restore.kill()  # psql stopped at an error
    code = psql.wait()
    restore.wait()
    for thread in threads:
        thread.join(5)
    if code or not complete:
        messages = (writing if writing else reading) or reading
        raise BackupError(f"Loading the dump failed, nothing was kept: {' / '.join(messages[-4:])}"[:500])


def server_version(connection):
    with connection.cursor() as cur:
        cur.execute('SHOW server_version')
        return cur.fetchone()[0]


def tables(connection):
    with connection.cursor() as cur:
        cur.execute("SELECT count(*) FROM pg_catalog.pg_tables WHERE schemaname NOT IN ('pg_catalog', 'information_schema')")
        return cur.fetchone()[0]
