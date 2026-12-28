"""One repository on GitHub, read through the Git Data API: no git program, no clone (#231). Content is untrusted."""
import base64
import hashlib
import re
from dataclasses import dataclass, field
from urllib.parse import quote

import httpx

from integrations import github
from integrations.github import GitHubError
from projects.paths import InvalidPath, safe_path

MAX_TOTAL_BYTES = 500 * 1024 * 1024   # as for the other imports
MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_FILES = 4000   # fewer than other imports allow: one request per file, and GitHub allows a person 5000 an hour
MAX_PATH = 1024
LFS = b'version https://git-lfs.github.com/spec/v1'
FULL_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+')


def blob_sha(data):
    """The id git gives this content."""
    return hashlib.sha1(b'blob %d\0' % len(data) + data, usedforsecurity=False).hexdigest()


def parse_name(raw):
    """owner/name from what a person types or pastes: also https://github.com/owner/name(.git)(/tree/…)."""
    text = re.sub(r'^(https?://|git@)?(www\.)?github\.com[/:]', '', str(raw or '').strip(), flags=re.I)
    name = '/'.join(text.split('/')[:2]).split('?')[0].split('#')[0].removesuffix('.git')
    if not FULL_NAME.fullmatch(name) or name.split('/')[1] in ('.', '..') or len(name) > 200:
        raise GitHubError('Enter a repository as owner/name.', 'bad_name')
    return name


def clean_folder(raw):
    text = str(raw or '').strip().strip('/')
    if not text or text == '.':
        return ''
    try:
        folder = safe_path(text)
    except InvalidPath:
        folder = None
    if not folder or len(folder) > MAX_PATH:
        raise GitHubError('That is not a valid folder.', 'bad_folder')
    return folder


def clean_branch(raw):
    branch = str(raw or '').strip()
    if len(branch) > 255 or '..' in branch or branch.startswith('/') or any(c in branch for c in ' ~^:?*[\\') or not branch.isprintable():
        raise GitHubError('That is not a valid branch.', 'bad_branch')
    return branch


@dataclass
class Entry:
    sha: str
    mode: str
    size: int


@dataclass
class Listing:
    """A folder of one commit. `files` has paths relative to it; `skipped` is what a project cannot hold."""
    commit: str
    root_tree: str
    files: dict = field(default_factory=dict)
    skipped: list = field(default_factory=list)

    def skip(self, path, reason):
        entry = self.files.pop(path, None)
        self.skipped.append({'path': path, 'reason': reason, **({'sha': entry.sha} if entry else {})})

    def skip_known(self, skipped):
        """LFS pointers are recognised by their content; one that was seen before need not be fetched again."""
        for s in skipped:
            if s.get('sha') and s['path'] in self.files and self.files[s['path']].sha == s['sha']:
                self.skip(s['path'], s['reason'])


class Remote:
    """Use as a context manager. `expected_id`: refuse when the name now belongs to another repository. `patient`: in a
    worker, sit out GitHub's one-minute limits (it allows about 80 writes a minute)."""

    def __init__(self, user, full_name, expected_id=None, patient=False):
        self.waits = {'retries': 4, 'max_wait': 65} if patient else {}
        self.token, self.name, self.expected_id = github.token_for(user), parse_name(full_name), expected_id
        self.client = httpx.Client()
        self._info = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.client.close()

    def call(self, method, path, **kw):
        return github.request(self.token, method, f'/repos/{self.name}{path}', client=self.client, **self.waits, **kw)

    def info(self):
        if self._info is None:
            data = github.json_of(self.call('GET', ''))
            if not isinstance(data.get('id'), int) or not FULL_NAME.fullmatch(str(data.get('full_name'))):
                raise GitHubError('GitHub returned an unexpected reply.')
            if self.expected_id is not None and data['id'] != self.expected_id:
                raise GitHubError(f'{self.name} is now another repository than the one this project was linked to.', 'other_repo')
            self._info = {'id': data['id'], 'name': data['full_name'], 'private': bool(data.get('private')),
                          'default_branch': str(data.get('default_branch') or 'main')}
            self.name = data['full_name']   # it may have been renamed
        return self._info

    def branches(self):
        out = []
        for page in range(1, 4):
            rows = github.json_of(self.call('GET', '/branches', params={'per_page': 100, 'page': page}), list)
            out += [r['name'] for r in rows if isinstance(r, dict) and isinstance(r.get('name'), str)]
            if len(rows) < 100:
                break
        return out

    def head(self, branch):
        try:
            data = github.json_of(self.call('GET', f'/git/ref/heads/{quote(branch, safe="/")}'))
        except GitHubError as exc:
            if exc.code == 'conflict':
                raise GitHubError('This repository is empty. Make a first commit on GitHub, then try again.', 'empty') from None
            if exc.code == 'not_found':
                raise GitHubError(f'The branch {branch} does not exist on GitHub.', 'no_branch') from None
            raise
        return _sha((data.get('object') or {}).get('sha'))

    def _tree(self, sha, recursive=False):
        """(entries, truncated)"""
        data = github.json_of(self.call('GET', f'/git/trees/{sha}', params={'recursive': 1} if recursive else None, timeout=60))
        rows = data.get('tree')
        if not isinstance(rows, list):
            raise GitHubError('GitHub returned an unexpected reply.')
        return [r for r in rows if isinstance(r, dict) and isinstance(r.get('path'), str)], bool(data.get('truncated'))

    def root_tree(self, commit):
        data = github.json_of(self.call('GET', f'/git/commits/{commit}'))
        return _sha((data.get('tree') or {}).get('sha'))

    def folders(self, commit):
        """(folder paths, whether there are more than GitHub or we list)"""
        rows, truncated = self._tree(self.root_tree(commit), recursive=True)
        names = sorted(r['path'] for r in rows if r.get('type') == 'tree')
        return names[:1000], truncated or len(names) > 1000

    def listing(self, commit, folder, missing_ok=False):
        """The files of `folder` at `commit`, checked against our limits before anything is downloaded. `missing_ok`: a
        folder that is not there (any more) is an empty one."""
        return self.folder_of(self.root_tree(commit), folder, missing_ok, commit)

    def folder_of(self, root_tree, folder, missing_ok=False, commit=''):
        out = Listing(commit, root_tree)
        sha = out.root_tree
        for part in folder.split('/') if folder else []:
            rows, _ = self._tree(sha)
            sha = next((r.get('sha') for r in rows if r['path'] == part and r.get('type') == 'tree'), None)
            if sha is None:
                if missing_ok:
                    return out
                raise GitHubError(f'The folder {folder} does not exist on this branch.', 'no_folder')
            sha = _sha(sha)
        rows, truncated = self._tree(sha, recursive=True)
        if truncated:
            raise GitHubError('This folder has too many files for GitHub to list completely. Link a smaller folder.', 'truncated')
        for r in rows:
            path, mode = r['path'], str(r.get('mode'))
            if r.get('type') == 'tree':
                continue
            try:
                fits = safe_path(path) == path and len(path) <= MAX_PATH
            except InvalidPath:
                fits = False
            size = r.get('size') if isinstance(r.get('size'), int) else 0
            if r.get('type') == 'commit':
                out.skip(path, 'submodule')
            elif mode == '120000':
                out.skip(path, 'symlink')
            elif not fits:
                out.skip(path, 'name')
            elif size > MAX_FILE_BYTES:
                out.skip(path, 'too_large')
            else:
                out.files[path] = Entry(_sha(r.get('sha')), mode, size)
        if len(out.files) > MAX_FILES:
            raise GitHubError(f'This folder has {len(out.files)} files; at most {MAX_FILES} can be synced. Link a smaller folder.', 'too_many')
        if sum(e.size for e in out.files.values()) > MAX_TOTAL_BYTES:
            raise GitHubError('This folder is larger than 500 MB. Link a smaller folder.', 'too_large')
        return out

    def blob(self, sha):
        data = self.call('GET', f'/git/blobs/{sha}', accept='application/vnd.github.raw+json', timeout=40).content
        if blob_sha(data) != sha:
            raise GitHubError('A file arrived damaged from GitHub. Try again.', 'damaged')
        return data


    # ---- writing (#234) ----

    def add_blob(self, data):
        body = {'content': base64.b64encode(data).decode(), 'encoding': 'base64'}
        if _sha(github.json_of(self.call('POST', '/git/blobs', body=body, timeout=120)).get('sha')) != blob_sha(data):
            raise GitHubError('A file arrived damaged at GitHub. Try again.', 'damaged')

    def add_tree(self, base, entries):
        """A tree like `base` with `entries` ({path, mode, sha | content}; sha None deletes) changed. Nothing else is."""
        rows = [{'type': 'blob', **e} for e in entries]
        return _sha(github.json_of(self.call('POST', '/git/trees', body={'base_tree': base, 'tree': rows}, timeout=60)).get('sha'))

    def add_commit(self, tree, parent, message):
        """The author and committer are the token's owner: GitHub fills them in."""
        return _sha(github.json_of(self.call('POST', '/git/commits', body={'message': message, 'tree': tree, 'parents': [parent]})).get('sha'))

    def move_branch(self, branch, commit):
        """Fast forward only: GitHub refuses when the branch has a commit that `commit` does not include."""
        self.call('PATCH', f'/git/refs/heads/{quote(branch, safe="/")}', body={'sha': commit, 'force': False})

    def contains(self, head, commit):
        if head == commit:
            return True
        try:
            return github.json_of(self.call('GET', f'/compare/{commit}...{head}', params={'per_page': 1})).get('status') == 'ahead'
        except GitHubError as exc:
            if exc.code == 'not_found':   # never arrived, or was cleaned up
                return False
            raise


def _sha(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{40}', value):
        raise GitHubError('GitHub returned an unexpected reply.')
    return value


def is_lfs(data):
    return len(data) < 1024 and data.startswith(LFS)


def repositories(user):
    """What the person's token can reach, most recently pushed first."""
    token, out = github.token_for(user), []
    for page in range(1, 4):
        rows = github.json_of(github.request(token, 'GET', '/user/repos', params={'per_page': 100, 'page': page, 'sort': 'pushed'}), list)
        out += [{'name': r['full_name'], 'private': bool(r.get('private'))} for r in rows
                if isinstance(r, dict) and isinstance(r.get('full_name'), str)]
        if len(rows) < 100:
            break
    return out
