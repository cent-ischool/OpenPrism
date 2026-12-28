"""Projects made from, and linked to, a GitHub folder (#231), against common.fakegithub."""
import threading
from unittest import mock

from django.db import connection
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from collab import tokens
from common import fakegithub
from common.fakegithub import FakeGitHub
from common.locks import try_lock
from integrations import crypto
from integrations.models import GitHubConnection
from jobs.models import Job
from projects import files as pfiles
from projects import storage
from projects.models import Membership, Project, Workspace
from projects.test_api import make_user

from . import remote as gh
from . import tasks
from .models import ProjectRepo

TOKEN = 'github_pat_test_SECRETPART_0000000001'
PNG = b'\x89PNG\r\n\x1a\n\x00\x00binary\xff'
LFS = 'version https://git-lfs.github.com/spec/v1\noid sha256:' + 'a' * 64 + '\nsize 12345\n'
FILES = {
    'README.md': 'About', 'R/run.R': 'plot(1)', 'data/raw.csv': 'a,b',
    'paper/main.tex': '\\documentclass{article}\r\n\\begin{document}Hé\\end{document}\r\n', 'paper/figs/fig1.png': PNG,
    'paper/latin1.tex': 'caf\xe9'.encode('latin-1'), 'paper/nul.txt': b'a\0b', 'paper/refs.bib': '', 'paper/build.sh': ('100755', b'#!/bin/sh\n'),
}


class SyncCase(TestCase):
    def setUp(self):
        self.github = FakeGitHub({TOKEN: {'login': 'ann-gh', 'id': 7}})
        self.addCleanup(self.github.close)
        settings = override_settings(GITHUB_API_BASE=self.github.url)
        settings.enable()
        self.addCleanup(settings.disable)
        self.user = make_user('sync@example.com')
        self.ws = Workspace.objects.get(memberships__user=self.user)
        self.client = self.api(self.user)
        self.connect(self.user, TOKEN)
        self.repo = self.github.repo('ann/study', FILES)
        for name in ('import_project',):
            patch = mock.patch.object(getattr(tasks, name), 'delay', side_effect=getattr(tasks, name))
            patch.start()
            self.addCleanup(patch.stop)

    def api(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def connect(self, user, token):
        GitHubConnection.objects.create(user=user, github_user_id=7, username='x', api_key_encrypted=crypto.encrypt(token), last_four='0001')

    def member(self, email, role):
        user = make_user(email)
        Membership.objects.create(workspace=self.ws, user=user, role=role)
        return user

    def job(self, body):
        self.assertTrue(body.get('jobId'), body)
        return self.client.get(f"/api/jobs/{body['jobId']}").json()

    def start_import(self, **kw):
        return self.client.post('/api/projects/import-github', {'repo': 'ann/study', 'branch': 'main', 'folder': 'paper', **kw}, format='json').json()

    def imported(self, **kw):
        job = self.job(self.start_import(**kw))
        self.assertEqual(job['status'], 'success', job)
        return Project.objects.get(pk=job['result']['projectId'])

    def contents(self, project):
        return {f.path: pfiles.read_bytes(project, f.path) for f in project.files.exclude(kind='dir')}


class ImportTests(SyncCase):
    def test_the_folder_becomes_a_project_byte_for_byte(self):
        """Except line endings: the live editor cannot work with Windows ones, so text gets plain ones here."""
        project = self.imported()
        raw = {p.removeprefix('paper/'): d for p, d in self.repo.files().items() if p.startswith('paper/')}
        expected = {**raw, 'main.tex': raw['main.tex'].replace(b'\r\n', b'\n')}
        self.assertNotEqual(raw, expected)
        self.assertEqual(self.contents(project), expected)
        self.assertEqual({f.path: f.kind for f in project.files.all()}, {
            'main.tex': 'text', 'figs/fig1.png': 'binary', 'latin1.tex': 'binary', 'nul.txt': 'binary', 'refs.bib': 'text', 'build.sh': 'binary'})
        self.assertEqual((project.name, project.workspace, project.created_by), ('paper', self.ws, self.user))
        link = project.github_repo
        self.assertEqual((link.full_name, link.branch, link.folder, link.last_commit, link.skipped),
                         ('ann/study', 'main', 'paper', self.repo.refs['main'], []))
        self.assertEqual(link.files['build.sh']['mode'], '100755')
        for path, data in expected.items():
            entry = link.files[path]
            self.assertEqual((entry['sha'], entry['local'], entry['size']), (gh.blob_sha(raw[path]), gh.blob_sha(data), len(data)))
            self.assertEqual(entry.get('crlf', False), path == 'main.tex')
            self.assertEqual(entry['key'], project.files.get(path=path).s3_key)
        asked = {r['path'].rsplit('/', 1)[1] for r in self.github.requests if '/git/blobs/' in r['path']}
        self.assertEqual(asked, {gh.blob_sha(d) for d in raw.values()})     # nothing outside the folder was fetched
        self.assertNotIn('SECRETPART', str(list(Job.objects.values('params', 'result', 'progress_log', 'error'))))

    def test_a_whole_repository_and_a_nested_folder(self):
        self.assertEqual(set(self.contents(self.imported(folder='', name='All'))), set(self.repo.files()))
        self.assertEqual(set(self.contents(self.imported(folder='/paper/figs/'))), {'fig1.png'})

    def test_what_a_project_cannot_hold_is_named_not_imported(self):
        self.repo.commit({'paper/big.dat': b'x' * 2000, 'paper/link.tex': ('120000', b'../secret'), 'paper/sub': ('160000', b'a' * 40),
                          'paper/plot.pdf': LFS, 'paper/back\\slash.tex': 'x'})
        with mock.patch.object(gh, 'MAX_FILE_BYTES', 1500):
            job = self.job(self.start_import())
        self.assertEqual({(s['path'], s['reason']) for s in job['result']['skipped']}, {
            ('big.dat', 'too_large'), ('link.tex', 'symlink'), ('sub', 'submodule'), ('plot.pdf', 'lfs'), ('back\\slash.tex', 'name')})
        project = Project.objects.get(pk=job['result']['projectId'])
        self.assertEqual(set(self.contents(project)), {'main.tex', 'figs/fig1.png', 'latin1.tex', 'nul.txt', 'refs.bib', 'build.sh'})
        self.assertEqual(set(project.github_repo.files), set(self.contents(project)))

    def test_failures_leave_no_project_and_no_stored_file(self):
        def refused(words, **kw):
            job = self.job(self.start_import(**kw))
            self.assertEqual(job['status'], 'failed')
            self.assertIn(words, job['error'])
        refused('does not exist on this branch', folder='nope')
        refused('does not exist on this branch', folder='paper/main.tex')
        refused('branch nope does not exist', branch='nope')
        refused('Not found on GitHub', repo='ann/other')
        self.github.repo('ann/empty')
        refused('empty', repo='ann/empty', folder='')
        self.github.truncate = True
        refused('too many files')
        self.github.truncate = False
        for limit, value, words in (('MAX_FILES', 3, 'at most 3'), ('MAX_TOTAL_BYTES', 10, 'larger than')):
            with mock.patch.object(gh, limit, value):
                refused(words)
        with mock.patch.object(gh, 'is_lfs', return_value=True):
            refused('no files')
        png = gh.blob_sha(PNG)
        self.github.before = lambda req: req['path'].endswith(png) and self.github.replies.append((200, b'damaged', {}))
        refused('damaged')
        self.github.before = lambda req: req['path'].endswith(png) and self.github.replies.append((500, '', {}))
        refused('GitHub error (500)')
        self.github.before = None
        kept = []
        with mock.patch.object(ProjectRepo.objects, 'create', side_effect=lambda **kw: kept.append(kw['project'].id) or 1 / 0):
            refused('Something went wrong')
        self.assertEqual(len(kept), 1)
        self.assertIsNone(storage.last_modified(f'projects/{kept[0]}/'))
        self.assertFalse(Project.objects.exists())

    def test_a_second_delivery_makes_no_second_project(self):
        body = self.start_import()
        before = Job.objects.values().get()
        tasks.import_project(body['jobId'])
        self.assertEqual((Project.objects.count(), Job.objects.values().get()), (1, before))

    def test_a_job_that_was_reaped_meanwhile_makes_nothing(self):
        real = gh.Remote.listing

        def listing(remote, *a, **kw):
            Job.objects.update(status=Job.FAILED, error='reaped')
            return real(remote, *a, **kw)
        with mock.patch.object(gh.Remote, 'listing', listing):
            job = self.job(self.start_import())
        self.assertEqual((job['status'], job['error'], Project.objects.count()), ('failed', 'reaped', 0))

    def test_rights_are_checked_again_when_the_project_is_made(self):
        real = gh.Remote.listing

        def listing(remote, *a, **kw):
            Membership.objects.update(role='viewer')
            return real(remote, *a, **kw)
        with mock.patch.object(gh.Remote, 'listing', listing):
            job = self.job(self.start_import())
        self.assertIn('no longer', job['error'])
        self.assertFalse(Project.objects.exists())

    def test_starting_needs_a_connection_and_sound_input(self):
        for kw, words in (({'repo': 'nonsense'}, 'owner/name'), ({'folder': '../x'}, 'valid folder'), ({'branch': ''}, 'Choose a branch'),
                          ({'branch': 'a..b'}, 'valid branch')):
            self.assertIn(words, self.start_import(**kw)['error'])
        GitHubConnection.objects.all().delete()
        body = self.start_import()
        self.assertEqual((body['ok'], body['code']), (False, 'not_connected'))
        self.assertFalse(Job.objects.exists())


class LockTests(SyncCase):
    def test_a_delivery_while_the_first_still_runs_does_nothing(self):
        job = Job.objects.create(type=Job.IMPORT, user=self.user, status=Job.RUNNING, params={
            'repo': 'ann/study', 'branch': 'main', 'folder': 'paper', 'name': 'x', 'workspaceId': str(self.ws.id)})
        held, release = threading.Event(), threading.Event()

        def first():
            with try_lock(f'gitsync-job:{job.id}') as mine:
                self.assertTrue(mine)
                held.set()
                release.wait(10)
            connection.close()
        worker = threading.Thread(target=first)
        worker.start()
        held.wait(10)
        try:
            tasks.import_project(str(job.id))
        finally:
            release.set()
            worker.join()
        self.assertEqual((Project.objects.count(), len(self.github.requests)), (0, 0))
        tasks.import_project(str(job.id))
        self.assertEqual(Project.objects.count(), 1)


class LinkTests(SyncCase):
    def setUp(self):
        super().setUp()
        self.project = Project.objects.create(name='P', workspace=self.ws, created_by=self.user)
        pfiles.write_text(self.project, 'main.tex', 'mine')
        self.url = f'/api/projects/{self.project.id}/github'

    def link(self, client=None, **kw):
        return (client or self.client).put(self.url, {'repo': 'https://github.com/ann/study.git', 'branch': 'main', 'folder': 'paper', **kw}, format='json')

    def test_link_and_unlink_change_no_file_on_either_side(self):
        before = self.repo.refs['main']
        self.assertEqual(self.client.get(self.url).json(), {'ok': True, 'linked': False, 'canLink': True})
        body = self.link().json()
        self.assertEqual((body['linked'], body['repo'], body['branch'], body['folder'], body['lastCommit']), (True, 'ann/study', 'main', 'paper', None))
        self.assertEqual(self.client.get(self.url).json(), body)
        self.assertIn('already linked', self.link().json()['error'])
        self.assertEqual(self.client.delete(self.url).json()['linked'], False)
        self.assertFalse(ProjectRepo.objects.exists())
        self.assertEqual(self.contents(self.project), {'main.tex': b'mine'})
        self.assertEqual(self.repo.refs['main'], before)
        self.assertEqual({r['method'] for r in self.github.requests}, {'GET'})

    def test_a_link_to_nothing_is_refused(self):
        for kw in ({'repo': 'ann/none'}, {'branch': 'none'}, {'folder': 'none'}, {'repo': ''}):
            self.assertFalse(self.link(**kw).json()['ok'])
        self.assertFalse(ProjectRepo.objects.exists())
        self.assertEqual(self.link(branch='').json()['branch'], 'main')

    def test_who_may_link(self):
        for role, may in (('admin', True), ('editor', False), ('commenter', False), ('viewer', False)):
            user = self.member(f'{role}@example.com', role)
            self.connect(user, TOKEN)
            client = self.api(user)
            self.assertEqual(client.get(self.url).json()['canLink'], may)
            self.assertEqual(self.link(client).status_code, 200 if may else 403, role)
            self.assertEqual(client.delete(self.url).status_code, 200 if may else 403, role)
            if role == 'editor':
                self.project.created_by = user
                self.project.save()
                self.assertTrue(client.get(self.url).json()['canLink'])
        raw, _ = tokens.create_invite(self.project, self.user, 'editor')
        guest = APIClient()
        guest.credentials(HTTP_AUTHORIZATION=f'Bearer {raw}')
        outsider = self.api(make_user('out@example.com'))
        for call in ('get', 'put', 'delete'):
            self.assertEqual(getattr(guest, call)(self.url).status_code, 403)
            self.assertEqual(getattr(outsider, call)(self.url).status_code, 404)

    def test_a_viewing_superadmin_sees_the_link_but_cannot_change_it(self):
        self.link()
        with mock.patch('gitsync.views.viewing', return_value=True):
            self.assertFalse(self.client.get(self.url).json()['canLink'])
            self.assertEqual(self.client.delete(self.url).status_code, 403)

    def test_a_copy_has_no_link_and_deleting_leaves_the_repository_alone(self):
        self.link()
        before = self.repo.refs['main']
        copy = self.client.post(f'/api/projects/{self.project.id}/copy', {}, format='json').json()['project']['id']
        self.assertFalse(self.client.get(f'/api/projects/{copy}/github').json()['linked'])
        pfiles.delete_project(self.project)
        self.assertFalse(ProjectRepo.objects.exists())
        self.assertEqual(self.repo.refs['main'], before)

    def test_choosing_a_repository(self):
        self.repo.commit({'x.txt': 'x'}, branch='draft/one')
        self.assertEqual(self.client.get('/api/integrations/github/repositories').json()['repositories'], [{'name': 'ann/study', 'private': True}])
        body = self.client.get('/api/integrations/github/repository?repo=ann/study').json()
        self.assertEqual((body['branch'], body['branches'], body['folders'], body['moreFolders']),
                         ('main', ['draft/one', 'main'], ['R', 'data', 'paper', 'paper/figs'], False))
        body = self.client.get('/api/integrations/github/repository?repo=ann/study&branch=draft/one').json()
        self.assertEqual((body['branch'], body['folders']), ('draft/one', []))


class NameTests(TestCase):
    def test_what_people_paste(self):
        for raw in ('ann/study', ' https://github.com/ann/study ', 'https://github.com/ann/study.git', 'git@github.com:ann/study.git',
                    'github.com/ann/study/tree/main/paper', 'https://www.github.com/ann/study?tab=readme', 'https://github.com/ann/study#top'):
            self.assertEqual(gh.parse_name(raw), 'ann/study', raw)
        for raw in ('', 'ann', 'ann/..', 'https://evil.example/ann/study', '../ann/x', 'ann/st udy', 'a%2fb/c'):
            with self.assertRaises(gh.GitHubError, msg=raw):
                gh.parse_name(raw)

    def test_the_fake_hashes_like_git(self):
        self.assertEqual(gh.blob_sha(b'hello\n'), 'ce013625030ba8dba906f756967f9e9ca394464a')
        repo = fakegithub.FakeRepo('a/b', 1)
        self.assertEqual(repo.add_tree({'hello.txt': ('100644', repo.add_blob(b'hello\n'))}), 'aaa96ced2d9a1c8e72c56b253a0e2fe78393feb7')

    def test_a_name_that_now_belongs_to_another_repository_is_refused(self):
        fake = FakeGitHub({TOKEN: {'login': 'a', 'id': 1}})
        self.addCleanup(fake.close)
        fake.repo('ann/study', {'a': 'b'})
        user = make_user('id@example.com')
        GitHubConnection.objects.create(user=user, github_user_id=7, username='x', api_key_encrypted=crypto.encrypt(TOKEN), last_four='0001')
        with override_settings(GITHUB_API_BASE=fake.url), gh.Remote(user, 'ann/study', expected_id=5) as remote:
            with self.assertRaisesMessage(gh.GitHubError, 'another repository'):
                remote.info()
