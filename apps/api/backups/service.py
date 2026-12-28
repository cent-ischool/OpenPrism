"""Make, prune, restore and check backups (#127). See deploy/backup/README.md for the runbook.

What a backup holds: the whole Postgres database and every object in the app's bucket. What it does not hold: Redis
(sessions of work in progress only) and the settings, above all CREDENTIAL_ENCRYPTION_KEY, without which the stored API
keys in the dump cannot be read. Keep that key somewhere else."""
import hashlib
import io
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone as tz

from botocore.exceptions import BotoCoreError, ClientError
from django.conf import settings
from django.db import connections
from django.utils import timezone

from projects import storage

from . import postgres
from .models import BackupRun
from .store import TRANSFER, BackupError, Hashing, Store, app_objects

log = logging.getLogger(__name__)
KEEP_AT_LEAST = 3          # finished runs that pruning never touches, however old
LOCK = 0x0B4C1127          # pg advisory lock: one backup at a time
FORMAT = 1


def _stored_as(key, obj):
    """Where an object's content is kept. Key, size and etag name the content: a changed object gets a new place."""
    return 'objects/' + hashlib.sha256(f"{key}\0{obj['size']}\0{obj['etag']}".encode()).hexdigest()


def _copy_new(store, have, found):
    """Copy the objects the store lacks; returns how many. One that disappears meanwhile is dropped from `found`."""
    def copy(item):
        key, obj = item
        name = _stored_as(key, obj)
        if have.get(name) == obj['size']:
            return 0
        try:
            # IfMatch: the content copied is the content listed, not one written in between.
            body = storage.get_client().get_object(Bucket=settings.S3_BUCKET, Key=key, IfMatch=f'"{obj["etag"]}"')['Body']
        except ClientError as exc:
            if exc.response['Error']['Code'] in ('NoSuchKey', '404', 'PreconditionFailed', '412'):
                found.pop(key)
                return 0
            raise
        stream = Hashing(body)
        store.upload(stream, name)
        if stream.size != obj['size']:
            raise BackupError(f'{key} was cut short while it was copied.')
        have[name] = obj['size']
        return 1
    with ThreadPoolExecutor(4) as pool:
        return sum(pool.map(copy, list(found.items())))


def run_backup(using='default'):
    """One backup. Returns its BackupRun, which also records a failure before the exception goes on."""
    conn = connections[using]
    run = BackupRun.objects.create(name=datetime.now(tz.utc).strftime('%Y%m%dT%H%M%SZ'))
    try:
        with conn.cursor() as cur:
            cur.execute('SELECT pg_try_advisory_lock(%s)', [LOCK])
            if not cur.fetchone()[0]:
                raise BackupError('Another backup is running.')
        try:
            _backup(Store(), run, conn)
        finally:
            with conn.cursor() as cur:
                cur.execute('SELECT pg_advisory_unlock(%s)', [LOCK])
    except Exception as exc:
        run.error = (str(exc) if isinstance(exc, (BackupError, ClientError, BotoCoreError)) else exc.__class__.__name__)[:500]
        run.finished_at = timezone.now()
        run.save()
        raise
    return run


def _backup(store, run, conn):
    have = store.list('objects/')
    # Objects, dump, objects again: whatever the dump refers to existed at one of the two listings, so a file deleted or
    # uploaded while the dump runs is not missing from the backup.
    first = app_objects()
    run.copied_count = _copy_new(store, have, first)
    stream = None

    def upload(pipe):
        nonlocal stream
        stream = Hashing(pipe)
        store.upload(stream, 'runs', run.name, 'db.dump')
    postgres.dump(conn.settings_dict, upload)
    second = app_objects()
    run.copied_count += _copy_new(store, have, second)
    objects = {**first, **second}
    manifest = {
        'format': FORMAT, 'name': run.name, 'app_version': settings.VERSION, 'postgres': postgres.server_version(conn),
        'dump': {'size': stream.size, 'sha256': stream.sha.hexdigest()},
        'objects': {key: {**obj, 'stored': _stored_as(key, obj)} for key, obj in sorted(objects.items())}}
    store.upload(io.BytesIO(json.dumps(manifest).encode()), 'runs', run.name, 'manifest.json')
    run.dump_bytes, run.object_count = stream.size, len(objects)
    run.object_bytes = sum(o['size'] for o in objects.values())
    run.ok, run.finished_at = True, timezone.now()
    run.save()
    try:
        prune(store)
    except Exception as exc:  # the backup itself is good; say so, and say what is not
        run.error = f'The backup is complete, but old ones could not be removed: {exc}'[:500]
        run.save()
        log.warning('%s', run.error)


def prune(store, now=None):
    """Remove runs older than BACKUP_KEEP_DAYS (0: never), then stored objects no remaining run needs."""
    if settings.BACKUP_KEEP_DAYS <= 0:
        return []
    limit = ((now or datetime.now(tz.utc)) - timedelta(days=settings.BACKUP_KEEP_DAYS)).strftime('%Y%m%dT%H%M%SZ')
    files = store.list('runs/')
    names = store.runs()
    finished = set(names)
    old = {n for n in names[:-KEEP_AT_LEAST] if n < limit}
    # Leftovers of runs that never finished go by age as well.
    old |= {n for n in {k.split('/')[1] for k in files} - finished if n < limit}
    # Read what must stay before deleting anything: an unreadable manifest stops the pruning.
    needed = {o['stored'] for n in names if n not in old for o in store.manifest(n)['objects'].values()}
    # The manifest goes first, so a half-deleted run is never offered for a restore.
    store.delete(k for k in files if k.split('/')[1] in old and k.endswith('/manifest.json'))
    store.delete(k for k in files if k.split('/')[1] in old and not k.endswith('/manifest.json'))
    store.delete(k for k in store.list('objects/') if k not in needed)
    return sorted(old)


def restore(name, using='default', say=lambda text: None):
    """Restore backup `name` into the configured database and bucket. Both must be empty (an interrupted restore of the
    same backup may be repeated): this never overwrites anything. Returns the problems `check()` finds, ideally none."""
    store, conn = Store(), connections[using]
    manifest = store.manifest(name)
    if manifest['format'] != FORMAT:
        raise BackupError(f"Backup {name} has format {manifest['format']}; this release reads {FORMAT}.")
    if postgres.tables(conn):
        raise BackupError(f"Database {conn.settings_dict['NAME']} is not empty. Restore into a new one.")
    objects, present = manifest['objects'], app_objects()
    strangers = [k for k, o in present.items() if k not in objects or objects[k]['size'] != o['size']]
    if strangers:
        raise BackupError(f'Bucket {settings.S3_BUCKET} holds {len(strangers)} objects that are not in this backup '
                          f'(e.g. {strangers[0]}). Restore into an empty one.')
    say(f"checking the database dump ({manifest['dump']['size']} bytes)")
    dump = Hashing(store.open('runs', name, 'db.dump'))
    while dump.read(1024 * 1024):
        pass
    if (dump.size, dump.sha.hexdigest()) != (manifest['dump']['size'], manifest['dump']['sha256']):
        raise BackupError('The database dump does not match its checksum: do not use this backup.')

    todo = {k: o for k, o in objects.items() if k not in present}
    say(f'copying {len(todo)} files')

    def copy(item):
        key, obj = item
        stream = Hashing(store.open(obj['stored']))
        storage.get_client().upload_fileobj(stream, settings.S3_BUCKET, key, Config=TRANSFER)
        if stream.size != obj['size']:
            raise BackupError(f'{key} is incomplete in the backup store.')
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(copy, todo.items()))
    say('loading the database')
    conn.close()
    postgres.load(conn.settings_dict, store.open('runs', name, 'db.dump'))
    say('checking the result')
    return check(using)


def check(using='default'):
    """What is wrong with the data as it stands: files the database names that the bucket lacks or holds in another size,
    and stored credentials this CREDENTIAL_ENCRYPTION_KEY cannot open. Reads only."""
    from integrations import crypto
    from integrations.models import AiProfile, GitHubConnection, ZoteroConnection
    from projects.models import ProjectFile
    from versions.models import ProjectVersion, VersionBlob
    present, problems = app_objects(), []
    for model, field, size in ((ProjectFile, 's3_key', 'size'), (VersionBlob, 's3_key', None),
                               (ProjectVersion, 'pdf_key', None), (ProjectVersion, 'log_key', None)):
        for row in model.objects.using(using).exclude(**{field: ''}).values('pk', field, *([size] if size else [])).iterator():
            obj = present.get(row[field])
            if obj is None:
                problems.append(f"{model.__name__} {row['pk']}: {row[field]} is missing")
            elif size and obj['size'] != row[size]:
                problems.append(f"{model.__name__} {row['pk']}: {row[field]} has {obj['size']} bytes, not {row[size]}")
    for model in (AiProfile, GitHubConnection, ZoteroConnection):
        for pk, token in model.objects.using(using).values_list('pk', 'api_key_encrypted'):
            if token:
                try:
                    crypto.decrypt(token)
                except ValueError:
                    problems.append(f'{model.__name__} {pk}: this CREDENTIAL_ENCRYPTION_KEY cannot open the stored key')
    return problems
