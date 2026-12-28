"""A stand-in for api.github.com, for tests and local browser tests (#230, #236).

In tests: `fake = FakeGitHub(); override_settings(GITHUB_API_BASE=fake.url)`. As a server: `python -m common.fakegithub [port]`
(compose service `fake-github`), which knows the token DEMO_TOKEN."""
import base64
import hashlib
import json
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

DEMO_TOKEN = 'github_pat_demo_0000000000_fake'


def git_id(kind, data):
    return hashlib.sha1(b'%s %d\0' % (kind.encode(), len(data)) + data).hexdigest()


class FakeRepo:
    """Real git objects: blobs, trees and commits by id, and branches. Content is addressed as git does it."""

    def __init__(self, name, repo_id, private=True):
        self.name, self.id, self.private = name, repo_id, private
        self.blobs, self.trees, self.commits, self.refs, self.protected = {}, {}, {}, {}, set()

    def add_blob(self, data):
        sha = git_id('blob', data)
        self.blobs[sha] = data
        return sha

    def add_tree(self, files):
        """`files`: {path: (mode, sha)}. Returns the id of the root tree."""
        here, below = {}, {}
        for path, (mode, sha) in files.items():
            head, _, rest = path.partition('/')
            if rest:
                below.setdefault(head, {})[rest] = (mode, sha)
            else:
                here[head] = (mode, sha)
        for name, inside in below.items():
            if name in here:
                raise ValueError(f'{name} is a file and a folder')
            here[name] = ('40000', self.add_tree(inside))
        order = sorted(here, key=lambda n: n + '/' if here[n][0] == '40000' else n)
        sha = git_id('tree', b''.join(f'{here[n][0]} {n}\0'.encode() + bytes.fromhex(here[n][1]) for n in order))
        self.trees[sha] = {n: here[n] for n in order}
        return sha

    def add_commit(self, tree, parents, message, author='someone'):
        text = f'tree {tree}\n' + ''.join(f'parent {p}\n' for p in parents) + f'author {author}\nn {len(self.commits)}\n\n{message}'
        sha = git_id('commit', text.encode())
        self.commits[sha] = {'tree': tree, 'parents': parents, 'message': message, 'author': author}
        return sha

    def flat(self, tree, prefix=''):
        """{path: (mode, sha)} of every file under a tree."""
        out = {}
        for name, (mode, sha) in self.trees[tree].items():
            out.update(self.flat(sha, f'{prefix}{name}/') if mode == '40000' else {prefix + name: (mode, sha)})
        return out

    # what a test does "on another computer"
    def files(self, branch='main'):
        return {p: self.blobs.get(sha) for p, (_, sha) in self.flat(self.commits[self.refs[branch]]['tree']).items()}

    def modes(self, branch='main'):
        return {p: mode for p, (mode, _) in self.flat(self.commits[self.refs[branch]]['tree']).items()}

    def commit(self, changes, branch='main', message='elsewhere', rewrite=False):
        """`changes`: {path: bytes or str, (mode, bytes), or None to delete}. `rewrite`: replace the history (a force push)."""
        old = self.refs.get(branch)
        files = self.flat(self.commits[old]['tree']) if old else {}
        for path, value in changes.items():
            if value is None:
                files.pop(path)
                continue
            mode, data = value if isinstance(value, tuple) else (files.get(path, ('100644',))[0], value)
            data = data.encode() if isinstance(data, str) else data
            files[path] = (mode, data.decode() if mode == '160000' else self.add_blob(data))
        self.refs[branch] = self.add_commit(self.add_tree(files), [] if rewrite or not old else [old], message)
        return self.refs[branch]

    def reachable(self, commit):
        seen, todo = set(), [commit]
        while todo:
            c = todo.pop()
            if c not in seen:
                seen.add(c)
                todo += self.commits[c]['parents']
        return seen


class FakeGitHub:
    """`tokens` maps a token to {'login', 'id', 'expires'?}. Every request is recorded in `requests` as {'method', 'path',
    'query', 'token', 'body'}. `replies` are given first, one per request: (status, body, headers), or None to answer normally."""

    def __init__(self, tokens=None, host='127.0.0.1', port=0):
        self.tokens = {DEMO_TOKEN: {'login': 'demo-user', 'id': 4242}} if tokens is None else tokens
        self.requests, self.replies, self.lock = [], [], threading.RLock()
        self.repos, self.truncate, self.before = {}, False, None   # `before(req)` runs ahead of each answer
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def _answer(self):
                raw = self.rfile.read(int(self.headers.get('Content-Length') or 0))
                url = urlsplit(self.path)
                token = (self.headers.get('Authorization') or '').removeprefix('Bearer ')
                req = {'method': self.command, 'path': url.path, 'query': {k: v[0] for k, v in parse_qs(url.query).items()},
                       'token': token, 'body': json.loads(raw) if raw else None, 'accept': self.headers.get('Accept') or ''}
                with outer.lock:
                    outer.requests.append(req)
                    if outer.before:
                        outer.before(req)
                    reply = outer.replies.pop(0) if outer.replies else None
                    status, body, headers = (tuple(reply or outer.answer(req)) + ({},))[:3]
                payload = body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body)).encode()
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, str(v))
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = _answer

            def log_message(self, *a):
                pass

        self.server = ThreadingHTTPServer((host, port), Handler)
        self.server.daemon_threads = True
        self.url = f'http://127.0.0.1:{self.server.server_port}'
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def repo(self, name, files=None, **kw):
        repo = self.repos[name] = FakeRepo(name, 1000 + len(self.repos), **kw)
        if files:
            repo.commit(files, message='first')
        return repo

    def answer(self, req):
        if req['path'].startswith('/_fake/'):
            return self.control(req)
        user = self.tokens.get(req['token'])
        if user is None:
            return 401, {'message': 'Bad credentials'}
        if req['method'] == 'GET' and req['path'] == '/user':
            expires = {'GitHub-Authentication-Token-Expiration': user['expires']} if user.get('expires') else {}
            return 200, {'login': user['login'], 'id': user['id']}, expires
        if req['method'] == 'GET' and req['path'] == '/user/repos':
            page = int(req['query'].get('page', 1))
            rows = [{'id': r.id, 'full_name': r.name, 'private': r.private} for r in self.repos.values()]
            return 200, rows[(page - 1) * 100:page * 100]
        m = re.fullmatch(r'/repos/([^/]+/[^/]+)(/.*)?', req['path'])
        repo = self.repos.get(m[1]) if m else None
        return self.repo_answer(repo, req, unquote(m[2] or ''), user) if repo else (404, {'message': 'Not Found'})

    def repo_answer(self, repo, req, path, user):
        method, body = req['method'], req['body']
        missing = 404, {'message': 'Not Found'}
        if method == 'GET' and path == '':
            return 200, {'id': repo.id, 'full_name': repo.name, 'private': repo.private, 'default_branch': 'main'}
        if method == 'GET' and path == '/branches':
            return 200, [{'name': b, 'protected': b in repo.protected} for b in sorted(repo.refs)]
        if not repo.refs:
            return 409, {'message': 'Git Repository is empty.'}
        kind, _, what = path.removeprefix('/git/').partition('/')
        if method == 'GET':
            if kind == 'ref':
                sha = repo.refs.get(what.removeprefix('heads/'))
                return (200, {'ref': f'refs/{what}', 'object': {'type': 'commit', 'sha': sha}}) if sha else missing
            if kind == 'commits' and what in repo.commits:
                c = repo.commits[what]
                return 200, {'sha': what, 'tree': {'sha': c['tree']}, 'parents': [{'sha': p} for p in c['parents']], 'message': c['message']}
            if kind == 'trees' and what in repo.trees:
                return 200, {'sha': what, 'truncated': self.truncate, 'tree': self.tree_rows(repo, what, 'recursive' in req['query'])}
            if kind == 'blobs' and what in repo.blobs:
                data = repo.blobs[what]
                return 200, data if 'raw' in req['accept'] else {'sha': what, 'encoding': 'base64', 'content': base64.b64encode(data).decode()}
            m = re.fullmatch(r'/compare/([0-9a-f]+)\.\.\.([0-9a-f]+)', path)
            if m and m[1] in repo.commits and m[2] in repo.commits:
                base, head = repo.reachable(m[1]), repo.reachable(m[2])
                ahead, behind = len(head - base), len(base - head)
                return 200, {'status': 'identical' if not ahead + behind else 'diverged' if ahead and behind else 'ahead' if ahead else 'behind',
                             'ahead_by': ahead, 'behind_by': behind}
            return missing
        if user.get('read_only'):
            return 403, {'message': 'Resource not accessible by personal access token'}
        if method == 'POST' and kind == 'blobs':
            data = base64.b64decode(body['content']) if body.get('encoding') == 'base64' else body['content'].encode()
            return 201, {'sha': repo.add_blob(data)}
        if method == 'POST' and kind == 'trees':
            files = repo.flat(body['base_tree']) if body.get('base_tree') else {}
            for e in body['tree']:
                if 'content' not in e and e['sha'] is None:
                    if files.pop(e['path'], None) is None:
                        return 422, {'message': 'GitRPC::BadObjectState'}
            for e in body['tree']:
                if 'content' in e or e['sha'] is not None:
                    files[e['path']] = (e['mode'], repo.add_blob(e['content'].encode()) if 'content' in e else e['sha'])
            return (201, {'sha': repo.add_tree(files)}) if files else missing   # GitHub refuses an empty tree like this
        if method == 'POST' and kind == 'commits':
            return 201, {'sha': repo.add_commit(body['tree'], body['parents'], body['message'], user['login'])}
        if method == 'PATCH' and kind == 'refs':
            branch, sha = what.removeprefix('heads/'), body['sha']
            if branch not in repo.refs:
                return 422, {'message': 'Reference does not exist'}
            if branch in repo.protected:
                return 422, {'message': 'Protected branch update failed for refs/heads/' + branch}
            if not body.get('force') and repo.refs[branch] not in repo.reachable(sha):
                return 422, {'message': 'Update is not a fast forward'}
            repo.refs[branch] = sha
            return 200, {'ref': f'refs/heads/{branch}', 'object': {'type': 'commit', 'sha': sha}}
        return missing

    def tree_rows(self, repo, tree, recursive, prefix=''):
        out = []
        for name, (mode, sha) in repo.trees[tree].items():
            kind = {'40000': 'tree', '160000': 'commit'}.get(mode, 'blob')
            row = {'path': prefix + name, 'mode': mode.zfill(6), 'type': kind, 'sha': sha}
            out.append({**row, 'size': len(repo.blobs[sha])} if kind == 'blob' else row)
            if recursive and kind == 'tree':
                out += self.tree_rows(repo, sha, True, f'{prefix}{name}/')
        return out

    def control(self, req):
        """For browser tests: the other computer. Files are base64. POST /_fake/commit {repo, files: {path: base64 or
        null}, branch?, message?} (makes the repository if needed), GET /_fake/files?repo=&branch= -> {commit, files}."""
        if req['method'] == 'POST' and req['path'] == '/_fake/commit':
            b = req['body']
            repo = self.repos.get(b['repo']) or self.repo(b['repo'])
            files = {p: None if v is None else base64.b64decode(v) for p, v in b['files'].items()}
            return 200, {'commit': repo.commit(files, b.get('branch', 'main'), b.get('message', 'elsewhere'))}
        repo = self.repos.get(req['query'].get('repo'))
        if req['method'] == 'GET' and req['path'] == '/_fake/files' and repo:
            branch = req['query'].get('branch', 'main')
            commit = repo.refs[branch]
            return 200, {'commit': commit, 'message': repo.commits[commit]['message'], 'author': repo.commits[commit]['author'],
                         'files': {p: base64.b64encode(d or b'').decode() for p, d in repo.files(branch).items()}}
        return 404, {'message': 'Not Found'}

    def close(self):
        self.server.shutdown()
        self.server.server_close()


if __name__ == '__main__':
    fake = FakeGitHub(host='0.0.0.0', port=int(sys.argv[1]) if len(sys.argv) > 1 else 9098)
    print(f'fake GitHub on port {fake.server.server_port}', flush=True)
    threading.Event().wait()
