"""Bringing a folder of a GitHub repository into a project (#231)."""
import os
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from django.db import transaction
from django.utils import timezone

from integrations import github
from integrations.github import GitHubError
from jobs.models import Job
from projects import files as pfiles
from projects import storage
from projects.models import Membership, Project, ProjectFile, Workspace

from . import remote as gh
from .models import ProjectRepo

PARALLEL = 6
BIG = 4 * 1024 * 1024   # larger files are fetched one at a time, to bound memory


class Superseded(Exception):
    """The job ended meanwhile (reaped, or its project deleted): there is nothing to report."""


def fetch(remote, listing, directory, progress, only=None):
    """Download the listing's files (or the paths in `only`) into `directory`, one file per content. LFS pointers become
    `skipped`. Returns {path: file on disk}."""
    wanted = {p: e for p, e in listing.files.items() if only is None or p in only}
    shas = {e.sha: e.size for e in wanted.values()}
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


def synced_entry(entry, row):
    """What ProjectRepo.files keeps for a file whose copy here (`row`) equals the one on GitHub."""
    return {'sha': entry.sha, 'mode': entry.mode, 'local': entry.sha, 'size': row.size, 'key': row.s3_key}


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
                rows = pfiles.fill_new_project(project, got, staged)
                ProjectRepo.objects.create(
                    project=project, github_id=info['id'], full_name=info['name'], branch=p['branch'], folder=p['folder'],
                    linked_by=user, last_commit=listing.commit, synced_at=timezone.now(), synced_by=user, skipped=listing.skipped,
                    files={path: synced_entry(listing.files[path], row) for path, row in rows.items()})
                live.status, live.error = Job.SUCCESS, ''
                live.result = {'body': {'ok': True, 'projectId': str(project.id), 'skipped': listing.skipped}}
                live.save(update_fields=['status', 'error', 'result', 'updated_at'])
        except BaseException:
            storage.delete_keys(staged)
            raise
    github.touch(user)
