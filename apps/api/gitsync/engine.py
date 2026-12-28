"""Bringing a folder of a GitHub repository into a project: a new one (#231), or one that is linked (#232)."""
import hashlib
import mimetypes
import os
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import partial

from django.db import transaction
from django.utils import timezone

from common.locks import try_lock
from integrations import github
from integrations.github import GitHubError
from jobs.models import Job
from projects import files as pfiles
from projects import storage
from projects.models import Membership, Project, ProjectFile, Workspace
from versions import retention, snapshot

from . import remote as gh
from .merge3 import merge3
from .models import ProjectRepo

PARALLEL = 6
ATTEMPTS = 4   # how often to compare again when files change under a pull
BIG = 4 * 1024 * 1024   # larger files are fetched one at a time, to bound memory


class Superseded(Exception):
    """The job ended meanwhile (reaped, or its project deleted): there is nothing to report."""


def fetch(remote, listing, directory, progress, only=None):
    """Download the listing's files (or the paths in `only`) into `directory`, one file per content. LFS pointers become
    `skipped`. Returns {path: file on disk}."""
    wanted = {p: e for p, e in listing.files.items() if only is None or p in only}
    shas = {e.sha: e.size for e in wanted.values() if not os.path.exists(os.path.join(directory, e.sha))}
    lfs, done, told = set(), 0, 0.0

    def get(sha):   # in a pool thread: no database access here
        data = remote.blob(sha)
        if gh.is_lfs(data):
            lfs.add(sha)
        with open(os.path.join(directory, sha), 'wb') as f:
            f.write(data)

    def one_more():
        nonlocal done, told
        done += 1
        if done == len(shas) or time.monotonic() - told > 0.5:
            told = time.monotonic()
            progress({'phase': 'download', 'percent': round(done / len(shas) * 100), 'received': done, 'total': len(shas)})

    with ThreadPoolExecutor(PARALLEL) as pool:
        try:
            for f in as_completed([pool.submit(get, s) for s, size in shas.items() if size <= BIG]):
                f.result()
                one_more()
        except BaseException:
            pool.shutdown(wait=False, cancel_futures=True)
            raise
    for sha in shas:
        if shas[sha] > BIG:
            get(sha)
            one_more()
    for path in [p for p, e in wanted.items() if e.sha in lfs]:
        listing.skip(path, 'lfs')
    return {p: os.path.join(directory, e.sha) for p, e in wanted.items() if e.sha not in lfs}


def local_form(path, data):
    """GitHub's bytes as a project keeps them, and whether that dropped Windows line endings. Text gets plain ones: the
    editor shows CRLF as one character and the shared document counts two, so live edits would land in the wrong place."""
    if pfiles.as_text(path, data) is None or b'\r\n' not in data:
        return data, False
    return data.replace(b'\r\n', b'\n'), True


def read(path):
    with open(path, 'rb') as f:
        return f.read()


def synced_entry(entry, data, crlf, key=''):
    """What ProjectRepo.files keeps for a file: GitHub's side, and the hash of our form of it (`data`)."""
    out = {'sha': entry.sha, 'mode': entry.mode, 'local': gh.blob_sha(data), 'size': len(data), 'key': key,
           'sha256': hashlib.sha256(data).hexdigest()}   # what version history calls the file
    return {**out, 'crlf': True} if crlf else out


def import_project(job, progress):
    """Create the project the job describes, with the folder's files and the link. Everything is downloaded first; the
    project, its files, the link and the job's result then appear in one transaction, so no failure and no second
    delivery of the task leaves a half-made or a second project. The job is finished here."""
    p, user = job.params, job.user
    if user is None:
        raise GitHubError('The account that started this import is gone.')
    with gh.Remote(user, p['repo']) as remote, tempfile.TemporaryDirectory(prefix='openprism-github-') as tmp:
        progress({'phase': 'list', 'percent': -1})
        info = remote.info()
        listing = remote.listing(remote.head(p['branch']), p['folder'])
        got = fetch(remote, listing, tmp, progress)
        if not got:
            raise GitHubError('There are no files in this folder that a project can hold.', 'nothing')
        progress({'phase': 'save', 'percent': -1})
        staged = []
        try:
            with transaction.atomic():
                live = Job.objects.select_for_update().filter(pk=job.pk, status=Job.RUNNING).first()
                if live is None:
                    raise Superseded
                if not Membership.objects.filter(workspace_id=p['workspaceId'], user=user, role__in=Membership.WRITE_ROLES).exists():
                    raise GitHubError('You can no longer add projects to this workspace.')
                project = Project.objects.create(workspace=Workspace.objects.get(pk=p['workspaceId']), created_by=user, name=p['name'])
                entries = {}

                def source(path):
                    data, crlf = local_form(path, read(got[path]))
                    entries[path] = synced_entry(listing.files[path], data, crlf)
                    return data
                rows = pfiles.fill_new_project(project, {path: partial(source, path) for path in got}, staged)
                ProjectRepo.objects.create(
                    project=project, github_id=info['id'], full_name=info['name'], branch=p['branch'], folder=p['folder'],
                    linked_by=user, last_commit=listing.commit, synced_at=timezone.now(), synced_by=user, skipped=listing.skipped,
                    files={path: {**entry, 'key': rows[path].s3_key} for path, entry in entries.items()})
                live.status, live.error = Job.SUCCESS, ''
                live.result = {'body': {'ok': True, 'projectId': str(project.id), 'skipped': listing.skipped}}
                live.save(update_fields=['status', 'error', 'result', 'updated_at'])
        except BaseException:
            storage.delete_keys(staged)
            raise
    github.touch(user)


# ---- pull (#232) -----------------------------------------------------------------------------------------------------

@dataclass
class Local:
    """One of the project's files as it is compared."""
    row: ProjectFile
    sha: str   # made like GitHub's; of a binary only when it could match (else a value that equals nothing)
    data: bytes | None   # of a text

    @property
    def mark(self):
        """Names this exact content, for a choice made about it (#233)."""
        return self.sha if self.data is not None else self.row.s3_key


def save_live(project):
    """Bring what is being typed into the files, so that it is compared too."""
    from collab.views import flush_room
    for path in project.files.filter(kind=ProjectFile.TEXT).values_list('path', flat=True):
        if not flush_room(project, path):
            raise GitHubError('Live edits could not be saved first. Try again in a moment.', 'live')


def read_local(project, base, remote_files):
    out = {}
    for row in project.files.exclude(kind=ProjectFile.DIR):
        if row.kind == ProjectFile.TEXT:
            data = row.content.encode('utf-8')
            out[row.path] = Local(row, gh.blob_sha(data), data)
            continue
        b, r = base.get(row.path), remote_files.get(row.path)
        if b and b['key'] == row.s3_key:
            sha = b['local']
        elif row.size in (b['size'] if b else None, r.size if r else None):
            sha = gh.blob_sha(storage.get_bytes(row.s3_key))
        else:
            sha = f'key:{row.s3_key}'
        out[row.path] = Local(row, sha, None)
    return out


@dataclass
class Plan:
    """What a pull would do. Nothing in it is done yet."""
    entries: dict = field(default_factory=dict)    # the link's new `files`
    writes: list = field(default_factory=list)
    removals: list = field(default_factory=list)
    expected: dict = field(default_factory=dict)   # what the files being replaced must still hold
    conflicts: list = field(default_factory=list)
    unpushed: list = field(default_factory=list)   # {path, change}: only here so far
    done: dict = field(default_factory=lambda: {'added': [], 'updated': [], 'deleted': [], 'merged': []})


def wanted_from_github(base, local, listing):
    """Paths whose new content on GitHub matters: changed there and not already the same here."""
    return {p for p, r in listing.files.items()
            if r.sha != base.get(p, {}).get('sha') and (p not in local or local[p].sha != r.sha)}


def compare(base, local, listing, got, base_blob, choices=None):
    """The three-way comparison: `base` is the link's `files` (the last sync), then the project and GitHub now. `got`:
    downloaded files by path. `base_blob(sha)`: the bytes at the last sync, or None if GitHub no longer has them."""
    plan, skipped = Plan(), {s['path'] for s in listing.skipped}
    for path in sorted({*base, *local, *listing.files}):
        b, here, there = base.get(path), local.get(path), listing.files.get(path)
        if path in skipped:   # not something we can compare: leave both sides alone
            if b:
                plan.entries[path] = b
            continue
        theirs, crlf = local_form(path, read(got[path])) if path in got else (None, False)
        if here and there and (here.sha == there.sha or theirs is not None and _plain(here) == theirs):
            plan.entries[path] = _adopt(here, there, crlf, b)
            continue
        changed_here = (here.sha if here else None) != (b['local'] if b else None)
        changed_there = (there.sha if there else None) != (b['sha'] if b else None)
        change = 'added' if here and not b else 'deleted' if not here else 'changed'
        if not changed_there:
            if b:
                plan.entries[path] = {**b, 'mode': there.mode}
            if changed_here:
                plan.unpushed.append({'path': path, 'change': change})
            continue
        if not here and not there:   # deleted on both sides
            continue
        take, merged = not changed_here, None
        if not take:
            choice = (choices or {}).get(path)
            if choice and choice.get('mine') == (here.mark if here else None) and choice.get('theirs') == (there.sha if there else None):
                take = choice['keep'] == 'theirs'
            else:
                merged = _merge(path, here, theirs, b, base_blob)
                if merged is None:
                    plan.conflicts.append(_conflict(path, here, there, theirs))
                    continue
        if there:
            plan.entries[path] = synced_entry(there, theirs, crlf)
        if take:
            _take(plan, path, here, there, theirs, got)
        elif merged is not None:
            plan.expected[path] = pfiles.state_of(here.row)
            plan.writes.append({'path': path, 'kind': 'text', 'text': merged})
            plan.done['merged'].append(path)
        if not take and (merged is None or merged.encode() != theirs):   # GitHub does not have this yet
            plan.unpushed.append({'path': path, 'change': 'added' if not there else 'changed' if here else 'deleted'})
    return plan


def _plain(here):
    return here.data.replace(b'\r\n', b'\n') if here.data is not None else None


def _adopt(here, there, crlf, b):
    """Both sides hold the same content: that is the new common point."""
    if here.data is not None:
        return synced_entry(there, here.data, crlf or b'\r\n' in here.data)
    known = b if b and b['key'] == here.row.s3_key and 'sha256' in b else None
    return {**known, 'sha': there.sha, 'mode': there.mode} if known else {
        'sha': there.sha, 'mode': there.mode, 'local': here.sha, 'size': here.row.size, 'key': here.row.s3_key}


def _merge(path, here, theirs, b, base_blob):
    if not here or here.data is None or theirs is None or not b or pfiles.as_text(path, theirs) is None:
        return None
    old = base_blob(b['sha'])
    if old is None or pfiles.as_text(path, old) is None:
        return None
    return merge3(local_form(path, old)[0].decode(), _plain(here).decode(), theirs.decode())


def _conflict(path, here, there, theirs):
    text = (not here or here.data is not None) and (not there or pfiles.as_text(path, theirs) is not None)
    return {'path': path, 'kind': 'text' if text else 'binary',
            'mine': here.mark if here else None, 'mineSize': here.row.size if here else None,
            'theirs': there.sha if there else None, 'theirsSize': there.size if there else None}


def _take(plan, path, here, there, theirs, got):
    plan.expected[path] = pfiles.state_of(here.row) if here else None
    if not there:
        plan.removals.append(path)
        plan.done['deleted'].append(path)
        return
    text = pfiles.as_text(path, theirs)
    plan.writes.append({'path': path, 'kind': 'text', 'text': text} if text is not None else {
        'path': path, 'kind': 'binary', 'source': got[path], 'size': len(theirs),
        'content_type': mimetypes.guess_type(path)[0] or 'application/octet-stream'})
    plan.done['updated' if here else 'added'].append(path)


def _parents(path):
    parts = path.split('/')
    return ['/'.join(parts[:i]) for i in range(1, len(parts))]


def check_shape(project, local, plan):
    """A name cannot be a file on one side and a folder on the other."""
    files = ({*local} - {*plan.removals}) | {w['path'] for w in plan.writes}
    folders = project.files.filter(kind=ProjectFile.DIR).values_list('path', flat=True) if plan.writes else ()
    for path in [*files, *folders]:
        clash = next((p for p in _parents(path) if p in files), None)
        if clash:
            raise GitHubError(f'{clash} is a file on one side and a folder on the other. Rename one of them, then pull again.', 'clash')


def snapshot_entries(project, local, base):
    """The project as version history records it (as jobs.compile.materialise returns it), from the rows compared."""
    out = [{'path': p, 'kind': 'dir', 'size': 0, 'sha256': ''}
           for p in project.files.filter(kind=ProjectFile.DIR).values_list('path', flat=True)]
    for path, f in local.items():
        b = base.get(path) or {}
        if f.data is not None:
            out.append({'path': path, 'kind': 'text', 'size': len(f.data), 'sha256': hashlib.sha256(f.data).hexdigest(), 'text': f.row.content})
            continue
        known = b.get('sha256') if b.get('key') == f.row.s3_key else None
        out.append({'path': path, 'kind': 'binary', 'size': f.row.size, 's3_key': f.row.s3_key, 'content_type': f.row.content_type,
                    'sha256': known or hashlib.sha256(storage.get_bytes(f.row.s3_key)).hexdigest()})
    return out


@contextmanager
def syncing(project):
    with try_lock(f'gitsync-project:{project.id}') as mine:
        if not mine:
            raise GitHubError('This project is being synced already. Wait for that to finish.', 'busy')
        yield


def hold(job, link):
    """In the transaction that ends a sync: the job, the person's rights and the link are still what they were."""
    live = Job.objects.select_for_update().filter(pk=job.pk, status=Job.RUNNING).first()
    if live is None:
        raise Superseded
    if not Membership.objects.filter(workspace__projects=link.project_id, user=job.user, role__in=Membership.WRITE_ROLES).exists():
        raise GitHubError('You can no longer change this project.')
    if not ProjectRepo.objects.select_for_update().filter(pk=link.pk).exists():
        raise GitHubError('This project was unlinked in the meantime. Nothing was changed.', 'not_linked')
    return live


def succeed(live, body):
    live.status, live.error, live.result = Job.SUCCESS, '', {'body': {'ok': True, **body}}
    live.save(update_fields=['status', 'error', 'result', 'updated_at'])


def linked(job):
    link = ProjectRepo.objects.select_related('project').filter(project=job.project_id).first()
    if link is None or job.user is None:
        raise GitHubError('This project is not linked to a repository.', 'not_linked')
    return link


def pull(job, progress):
    """Bring GitHub's changes into the project, all of them or none (job.params: {choices?}, see `compare`)."""
    link = linked(job)
    project, user = link.project, job.user
    with syncing(project), gh.Remote(user, link.full_name, expected_id=link.github_id) as remote, \
            tempfile.TemporaryDirectory(prefix='openprism-github-') as tmp:
        progress({'phase': 'list', 'percent': -1})
        remote.info()
        # A linked folder that is gone was probably renamed: say so, rather than delete every file here.
        listing = remote.listing(remote.head(link.branch), link.folder, missing_ok=not link.files)
        listing.skip_known(link.skipped)

        seen = {}

        def base_blob(sha):
            if sha not in seen:
                try:
                    seen[sha] = remote.blob(sha)
                except GitHubError as exc:
                    if exc.code not in ('not_found', 'unprocessable'):
                        raise
                    seen[sha] = None   # history was rewritten and GitHub cleaned up
            return seen[sha]

        for _ in range(ATTEMPTS):
            save_live(project)
            local = read_local(project, link.files, listing.files)
            got = fetch(remote, listing, tmp, progress, only=wanted_from_github(link.files, local, listing))
            progress({'phase': 'save', 'percent': -1})
            plan = compare(link.files, local, listing, got, base_blob, job.params.get('choices'))
            try:
                _finish_pull(job, link, remote, listing, local, plan)
                break
            except pfiles.FileChanged:   # someone typed or uploaded meanwhile: look again
                continue
        else:
            raise GitHubError('The files kept changing during the pull. Nothing was changed. Try again in a moment.', 'busy')
    github.touch(user)


def _finish_pull(job, link, remote, listing, local, plan):
    project, version, created, applied = link.project, None, False, None
    if plan.conflicts:
        with transaction.atomic():
            succeed(hold(job, link), {'pulled': False, 'conflicts': plan.conflicts, 'commit': listing.commit})
        return
    check_shape(project, local, plan)
    try:
        if plan.writes or plan.removals:
            version, created = snapshot.record_saved(project, snapshot_entries(project, local, link.files), job.user)
        with transaction.atomic():
            live = hold(job, link)
            if version:
                applied = pfiles.apply_changes(project, plan.writes, plan.removals, plan.expected)
                for path, key in applied.keys.items():
                    plan.entries[path]['key'] = key
            link.full_name, link.files, link.skipped = remote.name, plan.entries, listing.skipped
            link.last_commit, link.synced_at, link.synced_by = listing.commit, timezone.now(), job.user
            link.save(update_fields=['full_name', 'files', 'skipped', 'last_commit', 'synced_at', 'synced_by'])
            succeed(live, {'pulled': True, 'upToDate': version is None, 'conflicts': [], 'commit': listing.commit, **plan.done,
                           'unpushed': plan.unpushed, 'skipped': listing.skipped,
                           'versionId': str(version.id) if version else None, 'versionNumber': version.number if version else None})
    except BaseException:
        if applied:
            applied.rollback()
        if created:
            retention.delete_versions(project, [version])
        raise
