"""Pulling GitHub's changes into a linked project (#232)."""
import json
import random
import time
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase, TestCase
from rest_framework.test import APIClient

from collab import tokens
from common.locks import try_lock
from jobs.models import Job
from projects import files as pfiles
from projects import storage
from projects.models import Membership, Project, ProjectFile
from versions.models import ProjectVersion

from . import engine, tasks
from .merge3 import _matches, merge3
from .models import ProjectRepo
from .test_link import LFS, PNG, TOKEN, SyncCase

TEXT = 'one\ntwo\nthree\nfour\nfive\n'
PAPER = {'R/run.R': 'plot(1)', 'paper/main.tex': TEXT, 'paper/other.tex': 'other\n', 'paper/fig.png': PNG, 'paper/win.tex': 'a\r\nb\r\nc\r\n'}


class PullCase(SyncCase):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(tasks.pull, 'delay', side_effect=tasks.pull)
        patch.start()
        self.addCleanup(patch.stop)
        self.repo = self.github.repo('ann/study', PAPER)
        self.project = self.imported()
        self.url = f'/api/projects/{self.project.id}/github'

    def push(self, changes, **kw):
        return self.repo.commit({f'paper/{p}': v for p, v in changes.items()}, **kw)

    def pull(self, client=None, choices=None):
        return (client or self.client).post(f'{self.url}/pull', {'choices': choices} if choices else {}, format='json').json()

    def pulled(self, choices=None):
        job = self.job(self.pull(choices=choices))
        self.assertEqual(job['status'], 'success', job)
        return job['result']

    def failed(self):
        job = self.job(self.pull())
        self.assertEqual(job['status'], 'failed', job)
        return job['error']

    def link(self):
        return ProjectRepo.objects.get(project=self.project)

    def everything(self):
        """All a failed or refused pull must leave alone."""
        return (self.contents(self.project), ProjectRepo.objects.filter(project=self.project).values().first(),
                list(ProjectVersion.objects.values_list('id', flat=True)), sorted(self.stored()))

    def stored(self):
        client = storage.get_client()
        from django.conf import settings
        return [o['Key'] for o in client.list_objects_v2(Bucket=settings.S3_BUCKET, Prefix=f'projects/{self.project.id}/').get('Contents', [])]


class PullTests(PullCase):
    def test_new_changed_and_deleted_files_arrive(self):
        self.push({'main.tex': TEXT + 'six\n', 'other.tex': None, 'new/table.tex': 'T', 'fig.png': PNG + b'2', 'fig2.png': PNG + b'3', 'win.tex': 'a\r\nB\r\nc\r\n'})
        head = self.repo.commit({'R/run.R': 'plot(2)'})
        with self.captureOnCommitCallbacks(execute=True):
            out = self.pulled()
        self.assertEqual(self.contents(self.project), {
            'main.tex': (TEXT + 'six\n').encode(), 'new/table.tex': b'T', 'fig.png': PNG + b'2', 'fig2.png': PNG + b'3', 'win.tex': b'a\nB\nc\n'})
        self.assertEqual((out['added'], out['updated'], out['deleted'], out['merged'], out['unpushed'], out['upToDate']),
                         (['fig2.png', 'new/table.tex'], ['fig.png', 'main.tex', 'win.tex'], ['other.tex'], [], [], False))
        link = self.link()
        self.assertEqual((link.last_commit, out['commit'], link.synced_by), (head, head, self.user))
        self.assertEqual(set(link.files), set(self.contents(self.project)))
        for path, entry in link.files.items():
            self.assertEqual(entry['key'], self.project.files.get(path=path).s3_key)
        self.assertEqual(len(self.stored()), 2)   # the replaced picture is gone
        self.assertTrue(self.pulled()['upToDate'])

    def test_nothing_new_says_so_and_saves_no_version(self):
        out = self.pulled()
        self.assertEqual((out['pulled'], out['upToDate'], out['versionId']), (True, True, None))
        self.assertFalse(ProjectVersion.objects.exists())
        self.github.requests.clear()
        self.pulled()
        self.assertFalse([r for r in self.github.requests if '/blobs/' in r['path']])   # nor downloads anything

    def test_what_changed_only_here_stays_and_counts_as_unpushed(self):
        pfiles.write_text(self.project, 'main.tex', 'mine')
        pfiles.write_binary(self.project, 'mine.png', b'x')
        pfiles.write_binary(self.project, 'fig.png', PNG[::-1])   # the same size as the one on GitHub
        pfiles.delete(self.project, 'win.tex')
        self.push({'other.tex': 'theirs'})
        for _ in range(2):
            out = self.pulled()
            self.assertEqual(self.contents(self.project), {'main.tex': b'mine', 'mine.png': b'x', 'fig.png': PNG[::-1], 'other.tex': b'theirs'})
            self.assertEqual({(u['path'], u['change']) for u in out['unpushed']},
                             {('main.tex', 'changed'), ('fig.png', 'changed'), ('mine.png', 'added'), ('win.tex', 'deleted')})

    def test_different_lines_are_merged_and_the_merge_counts_as_unpushed(self):
        pfiles.write_text(self.project, 'main.tex', TEXT.replace('one', 'ONE'))
        pfiles.write_text(self.project, 'win.tex', 'A\nb\nc\n')   # the line endings are not a change
        self.push({'main.tex': TEXT.replace('five', 'FIVE'), 'win.tex': 'a\r\nb\r\nC\r\n'})
        out = self.pulled()
        self.assertEqual(out['merged'], ['main.tex', 'win.tex'])
        self.assertEqual([u['path'] for u in out['unpushed']], ['main.tex', 'win.tex'])
        self.assertEqual(pfiles.read_text(self.project, 'main.tex'), 'ONE\ntwo\nthree\nfour\nFIVE\n')
        self.assertEqual(pfiles.read_text(self.project, 'win.tex'), 'A\nb\nC\n')
        again = self.pulled()
        self.assertEqual((again['upToDate'], [u['path'] for u in again['unpushed']]), (True, ['main.tex', 'win.tex']))

    def test_conflicts_are_listed_and_nothing_is_written(self):
        pfiles.write_text(self.project, 'main.tex', TEXT.replace('two', 'mine'))
        pfiles.write_binary(self.project, 'fig.png', b'mine')
        pfiles.write_text(self.project, 'other.tex', 'mine')
        pfiles.delete(self.project, 'win.tex')
        self.push({'main.tex': TEXT.replace('two', 'theirs'), 'fig.png': PNG + b'theirs', 'other.tex': None, 'win.tex': 'z', 'new.tex': 'would be fine'})
        before = self.everything()
        out = self.pulled()
        self.assertEqual((out['pulled'], [(c['path'], c['kind']) for c in out['conflicts']]),
                         (False, [('fig.png', 'binary'), ('main.tex', 'text'), ('other.tex', 'text'), ('win.tex', 'text')]))
        by = {c['path']: c for c in out['conflicts']}
        self.assertEqual((by['other.tex']['theirs'], by['win.tex']['mine'], by['fig.png']['mineSize']), (None, None, 4))
        self.assertEqual(self.everything(), before)

    def test_the_same_change_on_both_sides_is_no_conflict(self):
        pfiles.write_text(self.project, 'main.tex', 'same')
        pfiles.write_text(self.project, 'win.tex', 'x\ny\n')
        pfiles.write_binary(self.project, 'fig.png', PNG + b'same')
        pfiles.delete(self.project, 'other.tex')
        self.push({'main.tex': 'same', 'win.tex': 'x\r\ny\r\n', 'fig.png': PNG + b'same', 'other.tex': None})
        out = self.pulled()
        self.assertEqual((out['upToDate'], out['unpushed'], set(self.link().files)), (True, [], {'main.tex', 'win.tex', 'fig.png'}))
        self.assertTrue(self.pulled()['upToDate'])

    def test_the_first_pull_of_a_linked_project(self):
        project = Project.objects.create(name='Old', workspace=self.ws, created_by=self.user)
        self.project, self.url = project, f'/api/projects/{project.id}/github'
        for path, data in {'main.tex': TEXT.encode(), 'fig.png': PNG, 'win.tex': b'a\nb\nc\n', 'only-here.tex': b'h', 'other.tex': b'differs'}.items():
            pfiles.write_file(project, path, data)
        self.client.put(self.url, {'repo': 'ann/study', 'branch': 'main', 'folder': 'paper'}, format='json')
        before = self.everything()
        self.assertEqual([c['path'] for c in self.pulled()['conflicts']], ['other.tex'])   # same content counts as synced
        self.assertEqual(self.everything(), before)
        pfiles.delete(project, 'other.tex')
        out = self.pulled()
        self.assertEqual((out['added'], [u['path'] for u in out['unpushed']]), (['other.tex'], ['only-here.tex']))

    def test_the_version_saved_before_the_pull_can_be_restored(self):
        pfiles.write_text(self.project, 'draft.tex', 'unpushed')
        before = self.contents(self.project)
        self.push({'main.tex': 'new', 'fig.png': PNG + b'2', 'other.tex': None})
        out = self.pulled()
        version = ProjectVersion.objects.get()
        self.assertEqual((str(version.id), version.number, version.status, version.pdf_key, version.log_key),
                         (out['versionId'], out['versionNumber'], 'saved', '', ''))
        self.assertEqual(self.client.get(f'/api/projects/{self.project.id}/versions/{version.id}/pdf').status_code, 404)
        res = self.client.post(f'/api/projects/{self.project.id}/versions/{version.id}/restore', {}, format='json')
        self.assertTrue(res.json()['restored'], res.content)
        self.assertEqual(self.contents(self.project), before)
        out = self.pulled()   # what was restored is now a change of this side
        self.assertEqual((out['upToDate'], [u['path'] for u in out['unpushed']]), (True, ['draft.tex', 'fig.png', 'main.tex', 'other.tex']))

    def test_rewritten_history_loses_nothing(self):
        pfiles.write_text(self.project, 'main.tex', TEXT.replace('one', 'ONE'))
        old = self.link().files['main.tex']['sha']
        self.push({'main.tex': TEXT.replace('five', 'FIVE'), 'other.tex': 'new'}, rewrite=True)
        self.assertEqual(self.pulled()['merged'], ['main.tex'])
        pfiles.write_text(self.project, 'other.tex', 'mine')
        lost = self.link().files['other.tex']['sha']
        self.push({'other.tex': 'theirs'}, rewrite=True)
        del self.repo.blobs[old], self.repo.blobs[lost]   # GitHub cleaned up: without a common text it is a conflict
        self.assertEqual([c['path'] for c in self.pulled()['conflicts']], ['other.tex'])
        self.assertEqual(pfiles.read_text(self.project, 'other.tex'), 'mine')

    def test_what_cannot_be_held_is_left_alone_on_both_sides(self):
        self.push({'fig.png': LFS, 'other.tex': ('120000', b'main.tex')})
        out = self.pulled()
        self.assertEqual({(s['path'], s['reason']) for s in out['skipped']}, {('fig.png', 'lfs'), ('other.tex', 'symlink')})
        self.assertEqual((out['upToDate'], self.contents(self.project)['fig.png'], self.contents(self.project)['other.tex']), (True, PNG, b'other\n'))
        self.github.requests.clear()
        self.assertEqual(self.pulled()['skipped'], out['skipped'])
        self.assertFalse([r for r in self.github.requests if '/blobs/' in r['path']])

    def test_a_file_becomes_a_folder(self):
        self.push({'other.tex': None, 'other.tex/a.tex': 'a'})
        self.pulled()
        self.assertEqual(self.contents(self.project)['other.tex/a.tex'], b'a')
        pfiles.write_text(self.project, 'sec/a.tex', 'here')
        self.push({'sec': 'a file'})
        before = self.everything()
        self.assertIn('sec is a file on one side and a folder on the other', self.failed())
        self.assertEqual(self.everything(), before)

    def test_a_linked_folder_that_is_gone_deletes_nothing(self):
        self.push({p.removeprefix('paper/'): None for p in PAPER if p.startswith('paper/')})
        before = self.everything()
        self.assertIn('does not exist on this branch', self.failed())
        self.assertEqual(self.everything(), before)


class ChoiceTests(PullCase):
    """Which side of a conflicting file to keep (#233)."""
    def conflicting(self):
        pfiles.write_text(self.project, 'main.tex', TEXT.replace('two', 'mine'))
        pfiles.write_binary(self.project, 'fig.png', b'my picture')
        pfiles.write_text(self.project, 'other.tex', 'mine')
        pfiles.delete(self.project, 'win.tex')
        self.push({'main.tex': TEXT.replace('two', 'theirs'), 'fig.png': PNG + b'theirs', 'other.tex': None, 'win.tex': 'z\r\n', 'new.tex': 'fine'})
        return {c['path']: c for c in self.pulled()['conflicts']}

    @staticmethod
    def choose(conflicts, **keep):
        return {p: {'keep': keep.get(p.split('.')[0], 'theirs'), 'mine': c['mine'], 'theirs': c['theirs']} for p, c in conflicts.items()}

    def test_githubs_side_everywhere(self):
        choices = self.choose(self.conflicting())
        with self.captureOnCommitCallbacks(execute=True):
            out = self.pulled(choices)
        self.assertEqual((out['pulled'], out['unpushed'], out['conflicts']), (True, [], []))
        self.assertEqual(self.contents(self.project), {
            'main.tex': TEXT.replace('two', 'theirs').encode(), 'fig.png': PNG + b'theirs', 'win.tex': b'z\n', 'new.tex': b'fine'})
        saved = {e['path'] for e in ProjectVersion.objects.get().manifest}   # what was replaced can be brought back
        self.assertEqual(saved, {'main.tex', 'fig.png', 'other.tex'})
        self.client.post(f'/api/projects/{self.project.id}/versions/{out["versionId"]}/restore')
        self.assertEqual(pfiles.read_text(self.project, 'main.tex'), TEXT.replace('two', 'mine'))
        self.assertEqual(pfiles.read_text(self.project, 'other.tex'), 'mine')

    def test_my_side_stays_as_an_unpushed_change(self):
        choices = self.choose(self.conflicting(), main='mine', fig='mine', other='mine', win='mine')
        out = self.pulled(choices)
        self.assertEqual({u['path']: u['change'] for u in out['unpushed']},
                         {'main.tex': 'changed', 'fig.png': 'changed', 'other.tex': 'added', 'win.tex': 'deleted'})
        self.assertEqual(self.contents(self.project), {
            'main.tex': TEXT.replace('two', 'mine').encode(), 'fig.png': b'my picture', 'other.tex': b'mine', 'new.tex': b'fine'})
        self.assertTrue(self.pulled()['upToDate'])   # decided: not asked again

    def test_a_choice_about_something_that_changed_since_is_asked_again(self):
        first = self.conflicting()
        choices = self.choose(first)
        pfiles.write_text(self.project, 'main.tex', TEXT.replace('two', 'mine again'))
        self.push({'fig.png': PNG + b'theirs again'})
        before = self.everything()
        out = self.pulled(choices)
        self.assertEqual((out['pulled'], [c['path'] for c in out['conflicts']]), (False, ['fig.png', 'main.tex']))
        self.assertEqual(self.everything(), before)
        now = {**first, **{c['path']: c for c in out['conflicts']}}
        self.assertTrue(self.pulled(self.choose(now))['pulled'])

    def test_a_missing_choice_applies_none(self):
        choices = self.choose(self.conflicting())
        del choices['fig.png']
        before = self.everything()
        self.assertEqual([c['path'] for c in self.pulled(choices)['conflicts']], ['fig.png'])
        self.assertEqual(self.everything(), before)

    def test_nonsense_choices_are_refused(self):
        for bad in ('x', ['x'], {'main.tex': 'mine'}, {'main.tex': {'keep': 'both'}}, {'main.tex': {'keep': 'mine', 'mine': {'a': 1}}},
                    {'main.tex': {'keep': 'mine', 'mine': 'x' * 201}}):
            self.assertEqual(self.pull(choices=bad).get('code'), 'bad_choices', bad)

    def test_githubs_side_of_a_file_can_be_read(self):
        conflicts = self.conflicting()

        def read(path, sha, client=None):
            return (client or self.client).get(f'{self.url}/file', {'path': path, 'sha': sha})
        self.assertEqual(read('win.tex', conflicts['win.tex']['theirs']).content, b'z\n')   # as it would be written
        res = read('fig.png', conflicts['fig.png']['theirs'])
        self.assertEqual((res.content, res['Content-Security-Policy'], res['X-Content-Type-Options']), (PNG + b'theirs', 'sandbox', 'nosniff'))
        for sha in ('', 'main', '../../../user', 'A' * 40):
            self.assertEqual(read('fig.png', sha).status_code, 404, sha)
        self.assertFalse(read('fig.png', 'a' * 40).json()['ok'])
        self.assertEqual(read('fig.png', conflicts['fig.png']['theirs'], APIClient()).status_code, 401)


class InterruptedTests(PullCase):
    def test_a_failure_at_any_step_leaves_everything_as_it_was(self):
        self.push({'main.tex': 'new', 'fig.png': PNG + b'2', 'other.tex': None})
        before = self.everything()
        for target in ('gitsync.engine.succeed', 'projects.files._touch', 'versions.snapshot._store_blobs', 'gitsync.engine.compare'):
            with mock.patch(target, side_effect=RuntimeError('boom')):
                self.assertEqual(self.failed(), 'Something went wrong. Nothing was changed.', target)
            self.assertEqual(self.everything(), before, target)
        self.assertEqual(self.pulled()['deleted'], ['other.tex'])

    def during(self, change, times=1):
        """Run `change(n)` after the pull compared, before its transaction."""
        real, count = engine.check_shape, []

        def check(*args):
            count.append(1)
            if len(count) <= times:
                change(len(count))
            return real(*args)
        return mock.patch('gitsync.engine.check_shape', side_effect=check)

    def test_what_is_saved_during_a_pull_is_kept(self):
        self.push({'main.tex': TEXT.replace('five', 'FIVE'), 'fig.png': PNG + b'theirs'})
        with self.during(lambda n: pfiles.write_text(self.project, 'main.tex', TEXT.replace('one', 'typed'))):
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self.pulled()['merged'], ['main.tex'])
        self.assertEqual(pfiles.read_text(self.project, 'main.tex'), 'typed\ntwo\nthree\nfour\nFIVE\n')
        self.assertEqual(ProjectVersion.objects.count(), 1)   # the one with the typed text
        self.assertEqual(len(self.stored()), 1)

    def test_a_new_conflict_or_file_during_a_pull_is_noticed(self):
        self.push({'main.tex': TEXT.replace('two', 'theirs')})
        with self.during(lambda n: pfiles.write_text(self.project, 'main.tex', TEXT.replace('two', 'typed'))):
            self.assertEqual([c['path'] for c in self.pulled()['conflicts']], ['main.tex'])
        self.assertIn('typed', pfiles.read_text(self.project, 'main.tex'))
        self.assertFalse(ProjectVersion.objects.exists())
        pfiles.write_text(self.project, 'main.tex', TEXT)
        self.push({'new.png': PNG})
        with self.during(lambda n: pfiles.write_binary(self.project, 'new.png', b'uploaded')):
            self.assertEqual([c['path'] for c in self.pulled()['conflicts']], ['new.png'])
        self.assertEqual(pfiles.read_bytes(self.project, 'new.png'), b'uploaded')

    def test_it_gives_up_when_the_files_never_stand_still(self):
        self.push({'main.tex': TEXT.replace('five', 'FIVE')})
        with self.during(lambda n: pfiles.write_text(self.project, 'main.tex', TEXT.replace('one', f'typed {n}')), times=99):
            self.assertIn('kept changing', self.failed())
        self.assertEqual(pfiles.read_text(self.project, 'main.tex'), TEXT.replace('one', f'typed {engine.ATTEMPTS}'))
        self.assertFalse(ProjectVersion.objects.exists())

    def test_unsaved_live_text_that_cannot_be_saved_stops_the_pull(self):
        self.push({'main.tex': 'new'})
        before = self.everything()
        with mock.patch('collab.views.flush_room', return_value=False):
            self.assertIn('Live edits could not be saved', self.failed())
        self.assertEqual(self.everything(), before)

    def test_rights_or_the_link_lost_during_a_pull(self):
        self.push({'main.tex': 'new'})
        with mock.patch('gitsync.engine.check_shape', side_effect=lambda *a: Membership.objects.update(role='viewer')):
            self.assertIn('no longer change', self.failed())
        Membership.objects.update(role='owner')
        with mock.patch('gitsync.engine.check_shape', side_effect=lambda *a: ProjectRepo.objects.all().delete()):
            self.assertIn('unlinked', self.failed())
        self.assertEqual(pfiles.read_text(self.project, 'main.tex'), TEXT)

    def test_a_second_delivery_does_nothing(self):
        self.push({'main.tex': 'new'})
        body = self.pull()
        self.push({'main.tex': 'newer'})
        tasks.pull(body['jobId'])
        self.assertEqual(pfiles.read_text(self.project, 'main.tex'), 'new')

    def test_one_sync_at_a_time(self):
        with mock.patch.object(tasks.pull, 'delay'):
            first = self.pull()
            second = self.pull()
        self.assertEqual((second['ok'], second['code'], second['jobId']), (False, 'busy', first['jobId']))
        self.assertEqual(self.client.get(self.url).json()['runningJob'], first['jobId'])
        with mock.patch('gitsync.engine.try_lock') as lock:
            lock.return_value.__enter__.return_value = False
            tasks.pull(first['jobId'])
        self.assertIn('synced already', Job.objects.get(pk=first['jobId']).error)


class WhoTests(PullCase):
    def test_it_needs_a_write_role_and_an_own_connection(self):
        for role, status in (('viewer', 403), ('commenter', 403)):
            user = self.member(f'{role}@example.com', role)
            self.connect(user, TOKEN)
            self.assertEqual(self.api(user).post(f'{self.url}/pull').status_code, status, role)
        editor = self.member('editor@example.com', 'editor')
        self.assertEqual(self.pull(self.api(editor))['code'], 'not_connected')
        self.connect(editor, TOKEN)
        self.assertTrue(self.pull(self.api(editor))['ok'])
        raw, _ = tokens.create_invite(self.project, self.user, 'editor')
        guest = APIClient()
        guest.credentials(HTTP_AUTHORIZATION=f'Bearer {raw}')
        self.assertEqual(guest.post(f'{self.url}/pull').status_code, 403)
        ProjectRepo.objects.all().delete()
        self.assertEqual(self.pull()['code'], 'not_linked')


class ExpectedStateTests(TestCase):
    """The check in projects.files.apply_changes on its own."""

    def test_nothing_is_written_when_one_file_is_not_what_was_expected(self):
        from projects.test_api import make_user
        project = Project.objects.create(name='P', workspace=make_user('e@example.com').memberships.get().workspace)
        self.addCleanup(pfiles.delete_project_files, project)
        for path in ('a.tex', 'b.tex'):
            pfiles.write_text(project, path, 'old')
        rows = {r.path: pfiles.state_of(r) for r in project.files.all()}
        write = [{'path': p, 'kind': 'text', 'text': 'new'} for p in ('a.tex', 'b.tex', 'c.tex')]
        pfiles.write_text(project, 'b.tex', 'typed')
        with self.assertRaises(pfiles.FileChanged):
            pfiles.apply_changes(project, write, [], {**rows, 'c.tex': None})
        self.assertEqual(sorted(project.files.values_list('path', 'content')), [('a.tex', 'old'), ('b.tex', 'typed')])
        pfiles.apply_changes(project, write, [], {**rows, 'b.tex': (ProjectFile.TEXT, 'typed'), 'c.tex': None})
        self.assertEqual(set(project.files.values_list('content', flat=True)), {'new'})


class MergeTests(SimpleTestCase):
    def test_the_cases_shared_with_the_browser(self):
        for c in json.loads((Path(__file__).parent / 'merge3_cases.json').read_text()):
            with self.subTest(c['name']):
                self.assertEqual(merge3(c['base'], c['mine'], c['theirs']), c['merged'])
                self.assertEqual(merge3(c['base'], c['theirs'], c['mine']), c['merged'])

    def test_matches_are_right_and_as_long_as_possible(self):
        rng = random.Random(1)
        for _ in range(400):
            a, b = ([rng.choice('abc') for _ in range(rng.randrange(12))] for _ in range(2))
            i = j = total = 0
            for x, y, n in _matches(a, b):
                self.assertTrue(x >= i and y >= j and a[x:x + n] == b[y:y + n], (a, b))
                i, j, total = x + n, y + n, total + n
            best = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
            for p in range(len(a)):
                for q in range(len(b)):
                    best[p + 1][q + 1] = best[p][q] + 1 if a[p] == b[q] else max(best[p][q + 1], best[p + 1][q])
            self.assertEqual(total, best[-1][-1], (a, b))

    def test_a_large_file_takes_little_time(self):
        lines = [f'line {i % 50}' for i in range(50_000)]
        mine, theirs = lines.copy(), lines.copy()
        mine[10], theirs[49_000] = 'mine', 'theirs'
        started = time.monotonic()
        merged = merge3('\n'.join(lines), '\n'.join(mine), '\n'.join(theirs))
        self.assertEqual((merged.split('\n')[10], merged.split('\n')[49_000]), ('mine', 'theirs'))
        merge3('\n'.join(lines), '\n'.join(f'x{i}' for i in range(50_000)), '\n'.join(theirs))
        self.assertLess(time.monotonic() - started, 20)
