"""GitHub repositories and the link between a project and one of them (#231)."""
import re
from types import NoneType

from django.http import HttpResponse
from rest_framework.decorators import api_view
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.response import Response

from accounts.viewas import viewing
from common import ratelimit
from integrations.github import GitHubError
from jobs.models import Job
from jobs.tasks import ACTIVE
from projects.access import get_project
from projects.models import Membership

from . import engine, tasks
from . import remote as gh
from .models import ProjectRepo

PER_MINUTE = 60
MAX_MESSAGE = 5000


def _github(fn):
    """GitHub's refusals, and wrong input, become {ok: false, error, code}."""
    def wrapper(request, *args, **kwargs):
        if request.method != 'GET' or not args and not kwargs:   # reading a project's link does not call GitHub
            ratelimit.enforce('github', request.user, PER_MINUTE)
        try:
            return fn(request, *args, **kwargs)
        except GitHubError as exc:
            return Response({'ok': False, 'error': str(exc), 'code': exc.code})
    wrapper.__name__ = fn.__name__
    return wrapper


def _body(request):
    return request.data if isinstance(request.data, dict) else {}


@api_view(['GET'])
@_github
def repositories(request):
    return Response({'ok': True, 'repositories': gh.repositories(request.user)})


@api_view(['GET'])
@_github
def repository(request):
    """?repo=owner/name[&branch=]: its branches, and the folders of one (the default branch unless given)."""
    with gh.Remote(request.user, request.query_params.get('repo')) as remote:
        info = remote.info()
        branch = gh.clean_branch(request.query_params.get('branch')) or info['default_branch']
        folders, more = remote.folders(remote.head(branch))
        return Response({'ok': True, 'name': info['name'], 'private': info['private'], 'defaultBranch': info['default_branch'],
                         'branch': branch, 'branches': remote.branches(), 'folders': folders, 'moreFolders': more})


@api_view(['POST'])
@_github
def import_start(request):
    """New project from {repo, branch, folder?, name?, workspaceId?}. Poll GET /api/jobs/<jobId>: `progress`, then
    `result: {ok, projectId, skipped}`."""
    from projects.views import _default_workspace
    b = _body(request)
    repo, branch, folder = gh.parse_name(b.get('repo')), gh.clean_branch(b.get('branch')), gh.clean_folder(b.get('folder'))
    if not branch:
        raise GitHubError('Choose a branch.', 'bad_branch')
    gh.github.token_for(request.user)   # not connected: say so now
    name = str(b.get('name') or '').strip()[:200] or (folder.split('/')[-1] if folder else repo.split('/')[1])
    workspace = _default_workspace(request.user, b.get('workspaceId'))
    job = Job.objects.create(type=Job.IMPORT, user=request.user, params={
        'repo': repo, 'branch': branch, 'folder': folder, 'name': name, 'workspaceId': str(workspace.id)})
    tasks.import_project.delay(str(job.id))
    return Response({'ok': True, 'jobId': str(job.id), 'status': job.status})


def _access(request, pk):
    """(project, can link). Everyone in the workspace sees the link; its owners and admins, and the project's creator
    with a write role, change it. Invite guests get nothing."""
    if getattr(request.user, 'is_guest', False):
        raise PermissionDenied('Only workspace members can use GitHub.')
    project = get_project(request, pk)
    role = Membership.objects.get(workspace=project.workspace_id, user=request.user).role
    can_link = role in Membership.ADMIN_ROLES or (project.created_by_id == request.user.id and role in Membership.WRITE_ROLES)
    return project, can_link and not viewing(request)


def _iso(when):
    return when.isoformat().replace('+00:00', 'Z') if when else None


def _running(project):
    return Job.objects.filter(project=project, type=Job.GITHUB, status__in=ACTIVE).first()


def link_json(link, can_link):
    if link is None:
        return {'ok': True, 'linked': False, 'canLink': can_link}
    by, running = link.synced_by, _running(link.project)
    return {'ok': True, 'linked': True, 'canLink': can_link, 'repo': link.full_name, 'branch': link.branch, 'folder': link.folder,
            'lastCommit': link.last_commit or None, 'syncedAt': _iso(link.synced_at),
            'syncedBy': (by.name or by.email) if by else None, 'skipped': link.skipped,
            'runningJob': str(running.id) if running else None}


@api_view(['GET', 'PUT', 'DELETE'])
@_github
def project_link(request, pk):
    """The project's link. PUT {repo, branch, folder?} makes it (nothing is copied: the first pull or push compares both
    sides); DELETE removes it. No files change on either side."""
    project, can_link = _access(request, pk)
    link = ProjectRepo.objects.select_related('synced_by', 'project').filter(project=project).first()
    if request.method == 'GET':
        return Response(link_json(link, can_link))
    if not can_link:
        raise PermissionDenied('Only workspace admins and the project\'s creator can change the GitHub link.')
    if request.method == 'DELETE':
        ProjectRepo.objects.filter(project=project).delete()
        return Response(link_json(None, can_link))
    if link is not None:
        raise GitHubError('This project is already linked. Unlink it first.', 'linked')
    b = _body(request)
    branch, folder = gh.clean_branch(b.get('branch')), gh.clean_folder(b.get('folder'))
    with gh.Remote(request.user, b.get('repo')) as remote:
        info = remote.info()
        branch = branch or info['default_branch']
        remote.listing(remote.head(branch), folder)   # exists, and is not too large to sync
    link, created = ProjectRepo.objects.get_or_create(project=project, defaults={
        'github_id': info['id'], 'full_name': info['name'], 'branch': branch, 'folder': folder, 'linked_by': request.user})
    if not created:
        raise GitHubError('This project is already linked. Unlink it first.', 'linked')
    return Response(link_json(link, can_link))


def _start(request, pk, task, params):
    """Queue a sync of a linked project for someone who may write to it and has a connection of their own."""
    project, _ = _access(request, pk)
    get_project(request, pk, write=True)
    if not ProjectRepo.objects.filter(project=project).exists():
        raise GitHubError('This project is not linked to a repository.', 'not_linked')
    gh.github.token_for(request.user)
    running = _running(project)
    if running:
        return Response({'ok': False, 'code': 'busy', 'jobId': str(running.id),
                         'error': 'This project is being synced already. Wait for that to finish.'})
    job = Job.objects.create(type=Job.GITHUB, user=request.user, project=project, params=params)
    task.delay(str(job.id))
    return Response({'ok': True, 'jobId': str(job.id), 'status': job.status})


@api_view(['POST'])
@_github
def pull(request, pk):
    """Bring GitHub's changes in. Poll GET /api/jobs/<jobId>; `result` is {ok, pulled: true, upToDate, added, updated,
    deleted, merged, unpushed, skipped, versionId, versionNumber, commit}, or {pulled: false, conflicts} and nothing was
    written. For the next try {choices: {path: {keep: "mine"|"theirs", mine, theirs}}} says which side to keep, with
    `mine` and `theirs` as the conflict named them: a choice about content that changed since is asked again."""
    raw, choices = _body(request).get('choices') or {}, {}
    if not isinstance(raw, dict) or len(raw) > gh.MAX_FILES:
        raise GitHubError('The choices are not valid.', 'bad_choices')
    for path, choice in raw.items():
        if not isinstance(choice, dict) or choice.get('keep') not in ('mine', 'theirs') or len(path) > 1024 or any(
                not isinstance(choice.get(k), (str, NoneType)) or len(choice.get(k) or '') > 200 for k in ('mine', 'theirs')):
            raise GitHubError('The choices are not valid.', 'bad_choices')
        choices[path] = {k: choice.get(k) for k in ('keep', 'mine', 'theirs')}
    return _start(request, pk, tasks.pull, {'choices': choices} if choices else {})


@api_view(['GET'])
@_github
def file(request, pk):
    """GitHub's side of a conflict: the content ?sha= (a conflict's `theirs`) as a pull would write it to ?path=. Read
    with the person's own token, so it shows nothing they could not read on GitHub."""
    ratelimit.enforce('github', request.user, PER_MINUTE)
    project, _ = _access(request, pk)
    get_project(request, pk, write=True)
    link = ProjectRepo.objects.filter(project=project).first()
    if link is None:
        raise GitHubError('This project is not linked to a repository.', 'not_linked')
    path, sha = str(request.query_params.get('path') or ''), str(request.query_params.get('sha') or '')
    if not re.fullmatch(r'[0-9a-f]{40}', sha):
        raise NotFound('File not found')
    with engine.connect(link, request.user) as remote:
        remote.info()   # still the same repository
        data = remote.blob(sha)
    if len(data) > gh.MAX_FILE_BYTES:
        raise NotFound('File not found')
    return HttpResponse(engine.local_form(path, data)[0], content_type='application/octet-stream', headers={
        'Content-Security-Policy': 'sandbox', 'X-Content-Type-Options': 'nosniff', 'Content-Disposition': 'attachment'})


@api_view(['POST'])
@_github
def push(request, pk):
    """Send the project's changes as one commit with this {message}. Poll GET /api/jobs/<jobId>; `result` is {ok, pushed,
    upToDate, changes, commit}. Refused with code `behind` when GitHub has commits that were not pulled."""
    message = str(_body(request).get('message') or '').strip()
    if not message:
        raise GitHubError('Write a short message that says what you changed.', 'no_message')
    if len(message) > MAX_MESSAGE:
        raise GitHubError(f'Keep the message under {MAX_MESSAGE} characters.', 'no_message')
    return _start(request, pk, tasks.push, {'message': message})


@api_view(['POST'])
@_github
def check(request, pk):
    """What a pull or push would find now: {ok, newCommits, changes: [{path, change}] or null before the first sync}."""
    project, _ = _access(request, pk)
    get_project(request, pk, write=True)
    return Response({'ok': True, **engine.status(project, request.user)})
