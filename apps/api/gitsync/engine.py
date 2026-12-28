"""Bringing a folder of a GitHub repository into a project, a new one (#231) or a linked one (#232), and back (#234)."""
import hashlib
import mimetypes
import os
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import partial

from django.contrib.auth import get_user_model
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
    with gh.Remote(user, p['repo'], patient=True) as remote, tempfile.TemporaryDirectory(prefix='openprism-github-') as tmp:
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
    """In a transaction: the job, the person's rights and the link are still what they were when the sync began."""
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


def connect(link, user, **kw):
    return gh.Remote(user, link.full_name, expected_id=link.github_id, **kw)


def settle(link, remote, head):
    """A push whose end we did not see (lost answer, dead worker): if its commit is on the branch it counts as synced."""
    if not link.pending:
        return
    pending, fields = link.pending, ['pending']
    if remote.contains(head, pending['commit']):
        fields += ['last_commit', 'files', 'synced_at', 'synced_by']
        link.last_commit, link.files, link.synced_at = pending['commit'], pending['files'], timezone.now()
        link.synced_by = get_user_model().objects.filter(pk=pending['by']).first()
    link.pending = None
    link.save(update_fields=fields)


def pull(job, progress):
    """Bring GitHub's changes into the project, all of them or none (job.params: {choices?}, see `compare`)."""
    link = linked(job)
    project, user = link.project, job.user
    with syncing(project), connect(link, user, patient=True) as remote, \
            tempfile.TemporaryDirectory(prefix='openprism-github-') as tmp:
        progress({'phase': 'list', 'percent': -1})
        remote.info()
        # A linked folder that is gone was probably renamed: say so, rather than delete every file here.
        head = remote.head(link.branch)
        settle(link, remote, head)
        listing = remote.listing(head, link.folder, missing_ok=not link.files)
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


# ---- push (#234) -----------------------------------------------------------------------------------------------------

INLINE = 1024 * 1024        # a text up to this size travels in the tree request; the rest are requests of their own
TREE_BYTES = 8 * 1024 * 1024   # and about this much goes into one tree request
BEHIND = 'GitHub has commits that are not in this project yet. Pull first, then push.'


def push(job, progress):
    """Send what changed here as one commit on the linked branch (job.params: {message})."""
    link = linked(job)
    project, user = link.project, job.user
    with syncing(project), connect(link, user, patient=True) as remote:
        progress({'phase': 'list', 'percent': -1})
        link.full_name = remote.info()['name']
        head = remote.head(link.branch)
        settle(link, remote, head)
        if job.result.get('commit') and job.result['commit'] == link.last_commit:   # this job's own push, seen through now
            return _record_push(job, link, job.result['commit'], link.files, job.result['changes'])
        if head != link.last_commit:
            raise GitHubError(BEHIND, 'behind')
        listing = remote.listing(head, link.folder, missing_ok=True)
        listing.skip_known(link.skipped)
        save_live(project)
        local = read_local(project, link.files, listing.files)
        plan = compare(link.files, local, listing, {}, lambda sha: None)
        if plan.conflicts or plan.writes or plan.removals:   # cannot be: the branch is where we left it
            raise GitHubError(BEHIND, 'behind')
        if not plan.unpushed:
            with transaction.atomic():
                return succeed(hold(job, link), {'pushed': False, 'upToDate': True, 'changes': []})
        check_pushable(local, listing, plan)
        entries = _changes(link, local, listing, plan)
        tree = _build_tree(remote, link, listing, entries, plan, progress)
        _check_tree(remote, link, listing, tree, plan)
        progress({'phase': 'commit', 'percent': -1})
        commit = remote.add_commit(tree, head, job.params['message'])
        with transaction.atomic():
            live = hold(job, link)
            live.result = {**live.result, 'commit': commit, 'changes': plan.unpushed}
            live.save(update_fields=['result', 'updated_at'])
            link.pending = {'commit': commit, 'files': plan.entries, 'by': str(user.pk)}
            link.save(update_fields=['pending'])
        try:
            remote.move_branch(link.branch, commit)
        except GitHubError as exc:
            if exc.code in ('unreachable', 'server', 'redirect'):   # it may have arrived: `pending` stays for the next sync
                raise GitHubError('GitHub did not answer, so it is not certain that the push arrived. Try again: nothing is sent twice.',
                                  'uncertain') from None
            ProjectRepo.objects.filter(pk=link.pk).update(pending=None)
            if exc.code in ('unprocessable', 'conflict'):
                if remote.head(link.branch) != head:
                    raise GitHubError(BEHIND, 'behind') from None
                raise GitHubError(f'GitHub does not let you push to {link.branch}: the branch is protected. Link a branch you may push to.',
                                  'protected') from None
            raise
        _record_push(job, link, commit, plan.entries, plan.unpushed)
    github.touch(user)


def check_pushable(local, listing, plan):
    if len(local) > gh.MAX_FILES:
        raise GitHubError(f'This project has {len(local)} files; at most {gh.MAX_FILES} can be synced.', 'too_many')
    blocked = {s['path'] for s in listing.skipped}
    paths = {*local, *blocked}
    for c in plan.unpushed:
        if c['change'] == 'deleted':
            continue
        path, f = c['path'], local[c['path']]
        if f.row.size > gh.MAX_FILE_BYTES:
            raise GitHubError(f'{path} is larger than 50 MB, too large to push to GitHub. Remove it or make it smaller.', 'too_large')
        if '.git' in path.lower().split('/'):
            raise GitHubError(f'{path} cannot be pushed: git does not allow a file or folder named .git.', 'bad_name')
        clash = next((p for p in _parents(path) if p in paths), None)
        if clash:
            raise GitHubError(f'{path} cannot be pushed: on GitHub, {clash} is not a folder.', 'clash')


def _changes(link, local, listing, plan):
    """[(path, bytes loader or None, mode)] of the change, and the link's new entries (into plan.entries)."""
    out = []
    for c in plan.unpushed:
        path, there = c['path'], listing.files.get(c['path'])
        mode = there.mode if there else '100644'
        if c['change'] == 'deleted':
            plan.entries.pop(path, None)
            out.append((path, None, mode))
            continue
        f, crlf = local[path], bool(link.files.get(path, {}).get('crlf'))
        sent = _sent(f, crlf)
        plan.entries[path] = synced_entry(gh.Entry(gh.blob_sha(sent), mode, len(sent)), sent if f.data is None else f.data,
                                          crlf and f.data is not None, f.row.s3_key)
        out.append((path, partial(_sent, f, crlf), mode))
    return out


def _sent(f, crlf):
    if f.data is None:
        return storage.get_bytes(f.row.s3_key)
    return _plain(f).replace(b'\n', b'\r\n') if crlf else f.data


def _build_tree(remote, link, listing, entries, plan, progress):
    prefix = link.folder + '/' if link.folder else ''
    tree, batch, size = listing.root_tree, [], 0
    for n, (path, load, mode) in enumerate(entries, 1):
        row = {'path': prefix + path, 'mode': mode, 'sha': None}
        if load:
            data = load()
            text = pfiles.as_text(path, data) if len(data) <= INLINE else None
            if text is None:
                remote.add_blob(data)
                row['sha'] = gh.blob_sha(data)
            else:
                del row['sha']
                row['content'] = text
                size += len(data)
        batch.append(row)
        if size >= TREE_BYTES or n == len(entries):
            try:
                tree, batch, size = remote.add_tree(tree, batch), [], 0
            except GitHubError as exc:
                if exc.code == 'not_found' and not plan.entries:   # GitHub's answer to a tree with nothing in it
                    raise GitHubError('This push would delete every file of the repository, which GitHub does not accept.', 'empty') from None
                raise
            progress({'phase': 'upload', 'percent': round(n / len(entries) * 100), 'received': n, 'total': len(entries)})
    return tree


def _check_tree(remote, link, listing, tree, plan):
    """Before anyone can see it: the new tree holds exactly what we mean to push."""
    new = remote.folder_of(tree, link.folder, missing_ok=True)
    skipped = {s['path'] for s in listing.skipped}
    now = {p: (e.sha, e.mode) for p, e in new.files.items() if p not in skipped}
    if now != {p: (e['sha'], e['mode']) for p, e in plan.entries.items() if p not in skipped}:
        raise GitHubError('GitHub did not store the files as they were sent. Nothing was pushed. Try again.', 'damaged')


def _record_push(job, link, commit, files, changes):
    """The commit is on GitHub: write that down whatever else happened to the job or the person's role meanwhile."""
    with transaction.atomic():
        live = Job.objects.select_for_update().filter(pk=job.pk, status=Job.RUNNING).first()
        ProjectRepo.objects.filter(pk=link.pk).update(last_commit=commit, files=files, pending=None, full_name=link.full_name,
                                                      synced_at=timezone.now(), synced_by=job.user)
        if live:
            succeed(live, {'pushed': True, 'upToDate': False, 'commit': commit, 'changes': changes})


def status(project, user):
    """What a sync would find, for the panel: {changes, newCommits}. `changes` is None before the first sync, when there
    is nothing to compare with. Reads one thing from GitHub: where the branch is."""
    link = ProjectRepo.objects.select_related('project').filter(project=project).first()
    if link is None:
        raise GitHubError('This project is not linked to a repository.', 'not_linked')
    with connect(link, user) as remote:
        remote.info()
        head = remote.head(link.branch)
        if link.pending:
            with syncing(project):
                link.refresh_from_db()
                settle(link, remote, head)
    out = {'newCommits': head != link.last_commit, 'changes': None}
    if link.last_commit:
        save_live(project)
        skipped = {s['path'] for s in link.skipped}
        local = read_local(project, link.files, {})
        out['changes'] = [
            {'path': p, 'change': 'added' if p not in link.files else 'deleted' if p not in local else 'changed'}
            for p in sorted({*local, *link.files} - skipped)
            if p not in local or p not in link.files or local[p].sha != link.files[p]['local']]
    return out
