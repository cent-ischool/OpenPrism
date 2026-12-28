"""Project file service: the only code that reads or writes ProjectFile rows and their S3 objects.

Text files are stored in Postgres (`content`); binaries get a random S3 key, so renames are DB-only.
Directories are implicit from path prefixes, plus explicit `dir` rows for empty folders.
"""
import mimetypes
import uuid

from django.db import transaction
from django.utils import timezone

from . import storage
from .models import Project, ProjectFile
from .paths import is_text_file, safe_path


class FileNotFound(LookupError):
    pass


def _get(project, path):
    try:
        return project.files.get(path=safe_path(path))
    except ProjectFile.DoesNotExist:
        raise FileNotFound(path)


def _touch(project):
    Project.objects.filter(pk=project.pk).update(updated_at=timezone.now())


def assert_can_create(project, path):
    """A path may not sit under a file, nor replace a directory."""
    parts = path.split('/')
    ancestors = ['/'.join(parts[:i]) for i in range(1, len(parts))]
    if ancestors and project.files.filter(path__in=ancestors).exclude(kind=ProjectFile.DIR).exists():
        raise IsADirectoryError(f'A parent of {path} is a file')
    if project.files.filter(path__startswith=path + '/').exists() or project.files.filter(
            path=path, kind=ProjectFile.DIR).exists():
        raise IsADirectoryError(f'{path} is a directory')


def _collab_docs(project, path):
    from collab.models import CollabDoc  # imported lazily: collab depends on this module
    return CollabDoc.objects.filter(project=project, path=path) | CollabDoc.objects.filter(project=project, path__startswith=path + '/')


def _drop_collab_state(project, path):
    """The file (or folder) is gone: drop its Yjs state, and have open rooms close instead of writing it back. Call it
    before changing file rows (it takes the rooms' locks)."""
    from collab import store
    docs = _collab_docs(project, path)
    store.lock_paths(project.id, docs.values_list('path', flat=True))
    store.closed_paths(project, list(docs.values_list('path', flat=True)))
    docs.delete()


def _move_collab_state(project, src, dst):
    """Renamed: the Yjs state moves with the file, and open rooms for the old path flush into it and close. Call it
    before changing file rows (it takes the rooms' locks)."""
    from collab import store
    docs = list(_collab_docs(project, src))
    store.lock_paths(project.id, [d.path for d in docs])
    _collab_docs(project, dst).delete()  # left over from an earlier file at the destination
    store.closed_paths(project, [d.path for d in docs])
    for d in docs:
        d.path = dst + d.path[len(src):]
        d.save(update_fields=['path', 'updated_at'])


def _comments_under(project, path):
    from comments.models import CommentThread  # imported lazily, like collab: comments depends on this module
    return CommentThread.objects.filter(project=project, path=path) | CommentThread.objects.filter(project=project, path__startswith=path + '/')


def _sync_live(project, path, content):
    from collab import store  # imported lazily, like _drop_collab_state
    store.external_write(project, path, content)


class FileChanged(Exception):
    """The file no longer has the text a write was based on; `content` is what it has now (apply_changes: its path)."""

    def __init__(self, content):
        super().__init__('The file changed in the meantime.')
        self.content = content


def write_text(project, path, content, sync_live=True, base=None):
    """`sync_live=False` only for the live room's own flush: every other write also edits an open room's document.
    `base`: write only if the file still has this text ('' also for no file), else FileChanged."""
    path = safe_path(path)
    assert_can_create(project, path)
    with transaction.atomic():
        if base is not None:
            from collab import store
            store.lock_paths(project.id, [path])  # the lock every text write takes, so nothing changes after this check
            row = project.files.filter(path=path, kind=ProjectFile.TEXT).first()
            if (row.content if row else '') != base:
                raise FileChanged(row.content if row else '')
        if sync_live:
            _sync_live(project, path, content)
        obj, _ = project.files.update_or_create(
            path=path,
            defaults={'kind': ProjectFile.TEXT, 'content': content, 's3_key': '',
                      'size': len(content.encode('utf-8')), 'content_type': 'text/plain'},
        )
        _touch(project)
    return obj


def write_binary(project, path, data, content_type=None):
    path = safe_path(path)
    assert_can_create(project, path)
    content_type = content_type or mimetypes.guess_type(path)[0] or 'application/octet-stream'
    key = f'projects/{project.id}/{uuid.uuid4().hex}'
    storage.put_bytes(key, data, content_type)
    with transaction.atomic():
        existing = project.files.filter(path=path).first()
        old_key = existing.s3_key if existing else ''
        obj, _ = project.files.update_or_create(
            path=path,
            defaults={'kind': ProjectFile.BINARY, 'content': '', 's3_key': key,
                      'size': len(data), 'content_type': content_type},
        )
        _touch(project)
    if old_key:
        storage.delete_keys([old_key])
    return obj


def register_binary(project, path, key, size, content_type):
    """Make `path` the binary already stored at `key` (a direct upload); the object it replaces is deleted."""
    path = safe_path(path)
    assert_can_create(project, path)
    with transaction.atomic():
        existing = project.files.filter(path=path).first()
        old_key = existing.s3_key if existing else ''
        obj, _ = project.files.update_or_create(
            path=path,
            defaults={'kind': ProjectFile.BINARY, 'content': '', 's3_key': key, 'size': size,
                      'content_type': content_type or mimetypes.guess_type(path)[0] or 'application/octet-stream'},
        )
        _touch(project)
    if old_key and old_key != key:
        storage.delete_keys([old_key])
    return obj


def as_text(path, data):
    """The text a file of these bytes is stored as, or None for a binary: by extension, and only what a text column can
    give back byte for byte (UTF-8, no NUL)."""
    if not is_text_file(path) or b'\0' in data:
        return None
    try:
        return data.decode('utf-8')
    except UnicodeDecodeError:
        return None


def write_file(project, path, data, content_type=None):
    """Store bytes as text when the extension is a text type, otherwise as a binary object."""
    text = as_text(path, data)
    return write_binary(project, path, data, content_type) if text is None else write_text(project, path, text)


def read_text(project, path):
    obj = _get(project, path)
    if obj.kind != ProjectFile.TEXT:
        raise FileNotFound(path)
    return obj.content


def read_bytes(project, path):
    obj = _get(project, path)
    if obj.kind == ProjectFile.TEXT:
        return obj.content.encode('utf-8')
    if obj.kind == ProjectFile.BINARY:
        return storage.get_bytes(obj.s3_key)
    raise FileNotFound(path)


def mkdir(project, path):
    path = safe_path(path)
    existing = project.files.filter(path=path).first()
    if existing:
        if existing.kind != ProjectFile.DIR:
            raise FileExistsError(path)
        return existing
    assert_can_create(project, path)
    return project.files.create(path=path, kind=ProjectFile.DIR)


def list_tree(project):
    """[{path, type: 'file'|'dir'}] with implicit parent directories included, sorted by path."""
    items = {}
    for path, kind in project.files.values_list('path', 'kind'):
        parts = path.split('/')
        for i in range(1, len(parts)):
            items['/'.join(parts[:i])] = 'dir'
        items[path] = 'dir' if kind == ProjectFile.DIR else 'file'
    return [{'path': p, 'type': t} for p, t in sorted(items.items())]


def _subtree(project, path):
    return project.files.filter(path=path) | project.files.filter(path__startswith=path + '/')


def delete(project, path):
    path = safe_path(path)
    rows = list(_subtree(project, path))
    if not rows:
        raise FileNotFound(path)
    keys = [r.s3_key for r in rows if r.s3_key]
    with transaction.atomic():
        _drop_collab_state(project, path)
        _subtree(project, path).delete()
        _comments_under(project, path).delete()  # their text is gone
        _touch(project)
    storage.delete_keys(keys)


def rename(project, src, dst):
    src, dst = safe_path(src), safe_path(dst)
    if dst == src or dst.startswith(src + '/'):
        raise ValueError('Invalid destination')
    rows = list(_subtree(project, src))
    if not rows:
        raise FileNotFound(src)
    if project.files.filter(path=dst).exists() or project.files.filter(path__startswith=dst + '/').exists():
        raise FileExistsError(dst)
    with transaction.atomic():
        _move_collab_state(project, src, dst)
        for row in rows:
            row.path = dst + row.path[len(src):]
            row.save(update_fields=['path', 'updated_at'])
        for thread in _comments_under(project, src):  # comments follow their file
            thread.path = dst + thread.path[len(src):]
            thread.save(update_fields=['path', 'updated_at'])
        _touch(project)


def copy_project_files(src_project, dst_project):
    """Duplicate every file into another project (binaries are copied server-side in S3)."""
    new_rows = []
    for row in src_project.files.all():
        key = ''
        if row.s3_key:
            key = f'projects/{dst_project.id}/{uuid.uuid4().hex}'
            storage.copy(row.s3_key, key)
        new_rows.append(ProjectFile(
            project=dst_project, path=row.path, kind=row.kind, content=row.content,
            s3_key=key, size=row.size, content_type=row.content_type))
    ProjectFile.objects.bulk_create(new_rows)


def fill_new_project(project, sources, staged):
    """Give a project that has no files yet those in `sources` ({path: function returning its bytes}). Call it in the transaction that
    creates the project; if that fails, delete the keys collected in `staged`. Returns {path: row}."""
    rows = {}
    for path, source in sources.items():
        data = source()
        text = as_text(path, data)
        row = rows[path] = ProjectFile(project=project, path=safe_path(path), kind=ProjectFile.TEXT, content=text or '', size=len(data),
                                       content_type='text/plain')
        if text is None:
            row.kind, row.s3_key = ProjectFile.BINARY, f'projects/{project.id}/{uuid.uuid4().hex}'
            row.content_type = mimetypes.guess_type(path)[0] or 'application/octet-stream'
            staged.append(row.s3_key)
            storage.put_bytes(row.s3_key, data, row.content_type)
    ProjectFile.objects.bulk_create(rows.values(), batch_size=200)
    return rows


def storage_prefixes(project):
    """Everything a project has in object storage. Ask before deleting the row: its jobs cascade with it, and then
    nothing knows their ids any more (#137)."""
    return [f'projects/{project.id}/', f'versions/{project.id}/',  # version blobs and PDFs
            *(f'jobs/{job_id}/' for job_id in project.jobs.values_list('id', flat=True))]


def delete_project_files(project):
    """Remove all S3 objects for a project, its jobs' output included (call before deleting the Project row)."""
    for prefix in storage_prefixes(project):
        storage.delete_prefix(prefix)


def delete_project(project):
    """Delete a project for good, storage first, so a storage failure leaves a project that can be deleted again. The
    row lock keeps out new jobs and versions meanwhile: a compile that is just ending would store one behind us."""
    with transaction.atomic():
        type(project).objects.select_for_update().filter(pk=project.pk).first()
        delete_project_files(project)
        project.delete()


class Applied:
    """What `apply_changes` staged in S3 (`keys`: {path: key}), so a caller whose own transaction fails afterwards can
    discard it."""

    def __init__(self, keys):
        self.keys = keys

    def rollback(self):
        storage.delete_keys(self.keys.values())


def state_of(row):
    """What a file holds, in a form that differs whenever the content does (stored objects never change)."""
    if row is None or row.kind == ProjectFile.DIR:
        return None
    return (row.kind, row.content if row.kind == ProjectFile.TEXT else row.s3_key)


def apply_changes(project, writes, removals, expected=None):
    """Make a set of file changes all at once (version restore). Either every change lands or none does.

    `writes`: dicts {path, kind 'text'|'binary'|'dir', text, source_key, size, content_type}; a binary's bytes are
    copied server-side from `source_key` (or are `data`, or in the local file `source`) into a new random key. `expected`:
    {path: state_of(row)} the changes were worked out from; if one is different now, FileChanged is raised and nothing
    is written. `removals`: exact paths of rows to delete. Removals run
    first, then folders, then files, so a path can turn from file to folder and back. Text writes reach open live rooms
    as edits, and the rooms of removed files close, as for any other write or delete. Binaries are staged in S3 before
    the database transaction and the replaced objects are deleted only after it commits (`transaction.on_commit`, so
    also after any outer transaction), so a failure leaves the project, and its old bytes, untouched."""
    staged = {}  # path -> new key
    try:
        for w in writes:
            if w['kind'] == 'binary':
                staged[w['path']] = f'projects/{project.id}/{uuid.uuid4().hex}'
                if 'data' in w:
                    storage.put_bytes(staged[w['path']], w['data'], w.get('content_type') or 'application/octet-stream')
                elif 'source' in w:
                    with open(w['source'], 'rb') as f:
                        storage.put_bytes(staged[w['path']], f.read(), w.get('content_type') or 'application/octet-stream')
                else:
                    storage.copy(w['source_key'], staged[w['path']])
        old_keys = []
        with transaction.atomic():
            from collab import store
            store.lock_paths(project.id, [safe_path(p) for p in removals]
                             + [safe_path(w['path']) for w in writes] + list(expected or ()))
            if expected:
                now = {r.path: r for r in project.files.select_for_update().filter(path__in=expected)}
                for path, state in expected.items():
                    if state_of(now.get(path)) != state:
                        raise FileChanged(path)
            for path in removals:
                path = safe_path(path)
                if project.files.filter(path=path, kind=ProjectFile.TEXT).exists():  # not for a folder: its files may stay
                    _drop_collab_state(project, path)
                old_keys += project.files.filter(path=path).exclude(s3_key='').values_list('s3_key', flat=True)
                project.files.filter(path=path).delete()
            for w in sorted(writes, key=lambda w: (w['kind'] != 'dir', w['path'])):
                path = safe_path(w['path'])
                existing = project.files.filter(path=path).first()
                if existing and existing.s3_key:
                    old_keys.append(existing.s3_key)
                if existing and existing.kind == ProjectFile.TEXT and w['kind'] != 'text':
                    _drop_collab_state(project, path)  # no longer a text file: whoever has it open is told it is gone
                if w['kind'] == 'dir':
                    if existing and existing.kind == ProjectFile.DIR:
                        continue
                    parts = path.split('/')
                    parents = ['/'.join(parts[:i]) for i in range(1, len(parts))]
                    if parents and project.files.filter(path__in=parents).exclude(kind=ProjectFile.DIR).exists():
                        raise IsADirectoryError(f'A parent of {path} is a file')
                    defaults = {'kind': ProjectFile.DIR, 'content': '', 's3_key': '', 'size': 0, 'content_type': ''}
                else:
                    if existing and existing.kind == ProjectFile.DIR and project.files.filter(path__startswith=path + '/').exists():
                        raise IsADirectoryError(f'{path} is a directory')
                    if not existing:
                        assert_can_create(project, path)
                    if w['kind'] == 'text':
                        _sync_live(project, path, w['text'])
                        defaults = {'kind': ProjectFile.TEXT, 'content': w['text'], 's3_key': '',
                                    'size': len(w['text'].encode('utf-8')), 'content_type': 'text/plain'}
                    else:
                        defaults = {'kind': ProjectFile.BINARY, 'content': '', 's3_key': staged[path], 'size': w['size'],
                                    'content_type': w.get('content_type') or 'application/octet-stream'}
                project.files.update_or_create(path=path, defaults=defaults)
            _touch(project)
            transaction.on_commit(lambda: storage.delete_keys(old_keys))
    except Exception:
        storage.delete_keys(staged.values())
        raise
    return Applied(staged)
