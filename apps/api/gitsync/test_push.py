"""Pushing a linked project's changes to GitHub (#234)."""
from unittest import mock

from collab import tokens
from jobs.models import Job
from projects import files as pfiles
from projects.models import Membership
from rest_framework.test import APIClient

from . import engine, tasks
from . import remote as gh
from .models import ProjectRepo
from .test_link import LFS, PNG, TOKEN
from .test_pull import TEXT, PullCase


class PushCase(PullCase):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(tasks.push, 'delay', side_effect=tasks.push)
        patch.start()
        self.addCleanup(patch.stop)
        self.head = self.repo.refs['main']
        self.before = self.repo.files()

    def send(self, message='Edit', client=None):
        return (client or self.client).post(f'{self.url}/push', {'message': message}, format='json').json()

    def pushed(self, message='Edit'):
        job = self.job(self.send(message))
        self.assertEqual(job['status'], 'success', job)
        return job['result']

    def refused(self):
        body = self.send()
        job = self.job(body)
        self.assertEqual(job['status'], 'failed', job)
        return job['error']

    def check(self, client=None):
        return (client or self.client).post(f'{self.url}/check', {}, format='json').json()

    def commits(self):
        return len(self.repo.reachable(self.repo.refs['main']))


class PushTests(PushCase):
    def test_one_commit_with_exactly_the_changes(self):
        pfiles.write_text(self.project, 'main.tex', 'mine é')
        pfiles.write_text(self.project, 'sec/new.tex', 'new')
        pfiles.write_binary(self.project, 'fig.png', PNG + b'2')
        pfiles.write_binary(self.project, 'figs/b.png', PNG + b'3')
        pfiles.delete(self.project, 'other.tex')
        pfiles.mkdir(self.project, 'empty')
        out = self.pushed('My message\n\nwith a body')
        self.assertEqual(self.repo.files(), {'R/run.R': b'plot(1)', 'paper/win.tex': b'a\r\nb\r\nc\r\n', 'paper/main.tex': 'mine é'.encode(),
                                             'paper/sec/new.tex': b'new', 'paper/fig.png': PNG + b'2', 'paper/figs/b.png': PNG + b'3'})
        self.assertEqual({(c['path'], c['change']) for c in out['changes']}, {
            ('main.tex', 'changed'), ('fig.png', 'changed'), ('sec/new.tex', 'added'), ('figs/b.png', 'added'), ('other.tex', 'deleted')})
        commit = self.repo.commits[self.repo.refs['main']]
        self.assertEqual((commit['parents'], commit['message'], commit['author'], out['commit']),
                         ([self.head], 'My message\n\nwith a body', 'ann-gh', self.repo.refs['main']))
        self.assertFalse([r for r in self.github.requests if (r['body'] or {}).get('force')])
        link = self.link()
        self.assertEqual((link.last_commit, link.pending, link.synced_by), (out['commit'], None, self.user))
        self.assertEqual((self.check()['changes'], self.check()['newCommits']), ([], False))
        self.assertTrue(self.pulled()['upToDate'])
        self.assertFalse(self.pushed()['pushed'])
        self.assertEqual(self.commits(), 2)

    def test_a_file_nobody_edited_is_never_in_a_commit(self):
        """Whatever its encoding, line endings or mode; and an edit keeps the last two."""
        self.push({'latin.tex': 'caf\xe9'.encode('latin-1'), 'mixed.tex': 'a\r\nb\nc', 'bom.tex': b'\xef\xbb\xbfhi', 'run.sh': ('100755', b'#!/bin/sh'), 'tool.txt': ('100755', b'x')})
        self.pulled()
        before = self.repo.files()
        self.assertFalse(self.pushed()['pushed'])
        pfiles.write_text(self.project, 'win.tex', 'a\nB\nc\n')
        pfiles.write_text(self.project, 'tool.txt', 'y')
        self.pushed()
        self.assertEqual(self.repo.files(), {**before, 'paper/win.tex': b'a\r\nB\r\nc\r\n', 'paper/tool.txt': b'y'})
        self.assertEqual({p: m for p, m in self.repo.modes().items() if m != '100644'}, {'paper/run.sh': '100755', 'paper/tool.txt': '100755'})
        self.assertFalse(self.pushed()['pushed'])

    def test_it_is_refused_when_github_has_commits_that_were_not_pulled(self):
        pfiles.write_text(self.project, 'main.tex', 'mine')
        head = self.repo.commit({'R/run.R': 'plot(2)'})   # even one outside the folder
        self.assertEqual(self.refused(), engine.BEHIND)
        self.assertEqual((self.repo.refs['main'], self.check()['newCommits']), (head, True))
        self.pulled()
        self.pushed()
        self.assertEqual(self.repo.commits[self.repo.refs['main']]['parents'], [head])

    def test_a_linked_project_must_pull_before_its_first_push(self):
        ProjectRepo.objects.all().delete()
        self.client.put(self.url, {'repo': 'ann/study', 'branch': 'main', 'folder': 'paper'}, format='json')
        self.assertEqual(self.check()['changes'], None)
        self.assertEqual(self.refused(), engine.BEHIND)
        self.pulled()
        self.assertFalse(self.pushed()['pushed'])

    def test_someone_else_pushes_at_the_same_moment(self):
        pfiles.write_text(self.project, 'main.tex', 'mine')

        def race(req):
            if req['method'] == 'PATCH':
                self.github.before = None
                self.theirs = self.repo.commit({'paper/main.tex': 'theirs'})
        self.github.before = race
        self.assertEqual(self.refused(), engine.BEHIND)
        self.assertEqual((self.repo.refs['main'], self.repo.files()['paper/main.tex']), (self.theirs, b'theirs'))
        self.assertIsNone(self.link().pending)
        self.assertEqual([c['path'] for c in self.pulled()['conflicts']], ['main.tex'])

    def test_what_github_refuses_is_said_clearly(self):
        pfiles.write_text(self.project, 'main.tex', 'mine')
        before = self.everything()
        self.repo.protected.add('main')
        self.assertIn('main: the branch is protected', self.refused())
        self.repo.protected.clear()
        self.github.tokens[TOKEN]['read_only'] = True
        self.assertIn('Contents: read and write', self.refused())
        del self.github.tokens[TOKEN]['read_only']
        self.project.files.filter(path='main.tex').update(size=gh.MAX_FILE_BYTES + 1)
        self.assertIn('main.tex is larger than 50 MB', self.refused())
        self.project.files.filter(path='main.tex').update(size=4)
        pfiles.write_text(self.project, '.git/config', 'x')
        self.assertIn('.git/config cannot be pushed', self.refused())
        pfiles.delete(self.project, '.git')
        self.assertEqual((self.repo.refs['main'], self.everything()), (self.head, before))

    def test_files_that_cannot_be_held_here_stay_as_they_are_on_github(self):
        self.push({'big.pdf': LFS, 'alias': ('120000', b'main.tex'), 'mod': ('160000', b'a' * 40)})
        self.pulled()
        before = self.repo.files()
        pfiles.write_text(self.project, 'main.tex', 'mine')
        self.pushed()
        self.assertEqual(self.repo.files(), {**before, 'paper/main.tex': b'mine'})
        self.assertEqual(self.repo.modes()['paper/mod'], '160000')
        pfiles.write_text(self.project, 'mod/x.tex', 'x')
        self.assertIn('mod is not a folder', self.refused())

    def test_a_file_becomes_a_folder_and_the_whole_folder_goes(self):
        pfiles.delete(self.project, 'other.tex')
        pfiles.write_text(self.project, 'other.tex/a.tex', 'a')
        self.pushed()
        self.assertEqual(self.repo.files()['paper/other.tex/a.tex'], b'a')
        for path in self.contents(self.project):
            pfiles.delete(self.project, path)
        self.pushed()
        self.assertEqual(self.repo.files(), {'R/run.R': b'plot(1)'})

    def test_a_push_that_would_empty_the_repository_is_refused(self):
        self.repo.commit({'R/run.R': None})
        self.pulled()
        for path in self.contents(self.project):
            pfiles.delete(self.project, path)
        self.assertIn('would delete every file', self.refused())

    def test_many_files_need_few_requests(self):
        for n in range(30):
            pfiles.write_text(self.project, f't{n}.tex', f'{n}' * 100)
        self.github.requests.clear()
        with mock.patch.object(engine, 'TREE_BYTES', 2000):
            self.pushed()
        writes = [r['path'].rsplit('/', 1)[1] for r in self.github.requests if r['method'] == 'POST']
        self.assertEqual((writes.count('blobs'), writes.count('commits')), (0, 1))
        self.assertTrue(1 < writes.count('trees') < 5, writes)
        self.assertEqual(len(self.repo.files()), len(self.before) + 30)

    def test_a_tree_that_is_not_what_was_meant_is_not_pushed(self):
        pfiles.write_text(self.project, 'main.tex', 'mine')
        real = gh.Remote.add_tree
        with mock.patch.object(gh.Remote, 'add_tree', lambda self, base, rows: real(self, base, [{**r, 'content': 'other'} for r in rows])):
            self.assertIn('Nothing was pushed', self.refused())
        self.assertEqual(self.repo.refs['main'], self.head)


class LostAnswerTests(PushCase):
    def lose(self, arrives):
        """GitHub's answer to the branch update never comes, whether or not the update did."""
        real = gh.Remote.move_branch

        def move(remote, branch, commit):
            if arrives:
                real(remote, branch, commit)
            raise gh.GitHubError('Could not reach GitHub.', 'unreachable')
        return mock.patch.object(gh.Remote, 'move_branch', move)

    def test_a_push_that_arrived_after_all_is_recognised(self):
        pfiles.write_text(self.project, 'main.tex', 'mine')
        with self.lose(arrives=True):
            self.assertIn('not certain', self.refused())
        pfiles.write_text(self.project, 'other.tex', 'later')
        self.assertEqual(self.check(), {'ok': True, 'newCommits': False, 'changes': [{'path': 'other.tex', 'change': 'changed'}]})
        self.pushed()
        self.assertEqual(self.commits(), 3)

    def test_also_when_someone_pushed_on_top_of_it(self):
        pfiles.write_text(self.project, 'main.tex', TEXT.replace('one', 'ONE'))
        with self.lose(arrives=True):
            self.refused()
        self.push({'main.tex': TEXT.replace('one', 'ONE').replace('two', 'theirs')})
        out = self.pulled()   # their edit is of our line's neighbour, and not a conflict with our own push
        self.assertEqual((out['updated'], out['unpushed']), (['main.tex'], []))

    def test_a_push_that_did_not_arrive_is_sent_again(self):
        pfiles.write_text(self.project, 'main.tex', 'mine')
        with self.lose(arrives=False):
            self.refused()
        self.assertEqual(self.repo.refs['main'], self.head)
        self.assertTrue(self.pushed()['pushed'])
        self.assertEqual(self.commits(), 2)

    def test_delivering_the_job_again_makes_no_second_commit(self):
        pfiles.write_text(self.project, 'main.tex', 'mine')
        body = self.send()
        tasks.push(body['jobId'])
        self.assertEqual(self.commits(), 2)
        # the worker dies right after GitHub took the commit, and the task is delivered again
        pfiles.write_text(self.project, 'main.tex', 'mine 2')
        with mock.patch('gitsync.engine._record_push', side_effect=SystemExit), self.assertRaises(SystemExit):
            self.send()
        job = Job.objects.get(status=Job.RUNNING)
        self.assertEqual(self.commits(), 3)
        tasks.push(str(job.id))
        job.refresh_from_db()
        self.assertEqual((job.status, job.result['body']['pushed'], job.result['body']['commit'], self.commits()),
                         ('success', True, self.repo.refs['main'], 3))
        self.assertEqual([c['path'] for c in job.result['body']['changes']], ['main.tex'])


class WhoMayPushTests(PushCase):
    def test_it_needs_a_message_a_write_role_and_an_own_connection(self):
        self.assertEqual((self.send('  ')['code'], self.send('x' * 5001)['code']), ('no_message', 'no_message'))
        viewer, editor = self.member('viewer@example.com', 'viewer'), self.member('editor@example.com', 'editor')
        self.connect(viewer, TOKEN)
        raw, _ = tokens.create_invite(self.project, self.user, 'editor')
        guest = APIClient()
        guest.credentials(HTTP_AUTHORIZATION=f'Bearer {raw}')
        for client in (self.api(viewer), guest):
            for call in ('push', 'check'):
                self.assertEqual(client.post(f'{self.url}/{call}', {'message': 'x'}, format='json').status_code, 403)
        self.assertEqual((self.send(client=self.api(editor))['code'], self.check(self.api(editor))['code']), ('not_connected',) * 2)
        self.assertEqual(self.commits(), 1)

    def test_a_role_lost_during_the_push_stops_it(self):
        pfiles.write_text(self.project, 'main.tex', 'mine')
        with mock.patch('gitsync.engine._check_tree', side_effect=lambda *a: Membership.objects.update(role='viewer')):
            self.assertIn('no longer change', self.refused())
        self.assertEqual(self.repo.refs['main'], self.head)
