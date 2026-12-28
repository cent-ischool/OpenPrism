import asyncio
import tempfile
from pathlib import Path
from unittest import mock

from asgiref.sync import sync_to_async
from django.test import override_settings

from collab.tests import CollabTestBase, settle
from jobs import compile as tex
from jobs.tests import make_png
from projects import files, storage
from projects.models import Membership, Project, ProjectFile
from projects.test_api import client_for, make_user

from . import snapshot
from .models import ProjectVersion, VersionBlob
from .test_api import VersionApiBase
from .test_retention import exists


def state(project):
    """Every row as (path, kind, text or the bytes), for comparing the project before and after."""
    out = {}
    for row in project.files.order_by('path'):
        out[row.path] = (row.kind, row.content if row.kind == ProjectFile.TEXT else storage.get_bytes(row.s3_key) if row.s3_key else '')
    return out


def tex_entries(project):
    """The project's files as a compile hands them to version history."""
    with tempfile.TemporaryDirectory() as tmp:
        return tex.materialise(project, Path(tmp))


class RestoreTests(VersionApiBase):
    def restore(self, version, client=None, pid=None):
        return (client or self.c).post(self.url(version.id, 'restore', pid=pid), {}, format='json')

    def build_v1(self):
        files.write_text(self.project, 'main.tex', 'version one')
        files.write_text(self.project, 'sec/a.tex', 'section a')
        files.write_binary(self.project, 'figs/dot.png', make_png(), 'image/png')
        files.mkdir(self.project, 'empty')
        return self.save_version(pdf=b'%PDF-one')

    def drift(self):
        files.write_text(self.project, 'main.tex', 'version two')
        files.delete(self.project, 'sec/a.tex')  # deleted since
        files.write_binary(self.project, 'figs/dot.png', b'other bytes', 'image/png')
        files.write_text(self.project, 'extra.tex', 'did not exist in v1')
        files.write_binary(self.project, 'extra.png', b'png2', 'image/png')
        files.delete(self.project, 'empty')

    def test_restoring_makes_the_project_byte_identical_and_records_a_new_version(self):
        v1 = self.build_v1()
        expected = state(self.project)
        self.drift()
        v2 = self.save_version(pdf=b'%PDF-two')
        self.assertNotEqual(state(self.project), expected)

        with self.captureOnCommitCallbacks(execute=True):
            res = self.restore(v1)
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual((res.data['restored'], res.data['versionNumber']), (True, 3))
        self.assertEqual(state(self.project), expected)

        created = ProjectVersion.objects.get(number=3)
        self.assertEqual((created.restored_from, created.manifest_hash), (v1, v1.manifest_hash))
        self.assertEqual(self.c.get(self.url()).data['versions'][0]['restoredFrom'], 1)
        # history is untouched, and the restore has its own copy of the PDF
        self.assertEqual(list(ProjectVersion.objects.order_by('number').values_list('number', flat=True)), [1, 2, 3])
        self.assertNotEqual(created.pdf_key, v1.pdf_key)
        self.assertEqual(storage.get_bytes(created.pdf_key), b'%PDF-one')
        self.assertEqual(storage.get_bytes(v2.pdf_key), b'%PDF-two')

    def test_a_text_and_a_binary_file_with_the_same_content_both_come_back(self):
        """They share one stored content, whichever was saved first (#319)."""
        same = 'x,y\n1,é\n'
        texts, binaries = ('a.csv', 'z.csv'), ('a.dat', 'z.dat')
        for first in ('text', 'binary'):
            with self.subTest(first=first):
                project = Project.objects.create(workspace=self.project.workspace, name=first)
                self.addCleanup(files.delete_project_files, project)
                if first == 'text':
                    files.write_text(project, 'a.csv', same)
                else:
                    files.write_binary(project, 'a.dat', same.encode())
                snapshot.record_saved(project, tex_entries(project))   # decides how the content is stored
                for path in texts:
                    files.write_text(project, path, same)
                for path in binaries:
                    files.write_binary(project, path, same.encode())
                version, _ = snapshot.record_saved(project, tex_entries(project))
                self.assertEqual(VersionBlob.objects.get(project=project).kind, first)
                expected = state(project)
                for path in (*texts, *binaries):
                    files.delete(project, path)
                self.assertEqual(self.restore(version, pid=project.id).status_code, 200)
                self.assertEqual(state(project), expected)

                for path in ('z.csv', 'z.dat'):
                    seen = self.c.get(self.url(version.id, 'file', pid=project.id), {'path': path})
                    self.assertEqual(seen.data['content'] if path == 'z.csv' else seen.content.decode(), same, path)
                    files.delete(project, path)
                    res = self.c.post(self.url(version.id, 'restore-file', pid=project.id), {'path': path}, format='json')
                    self.assertTrue(res.data['ok'], res.data)
                self.assertEqual(state(project), expected)

    def test_the_replaced_binaries_are_deleted_only_after_the_commit(self):
        v1 = self.build_v1()
        old_key = self.project.files.get(path='figs/dot.png').s3_key
        files.write_binary(self.project, 'figs/dot.png', b'changed', 'image/png')
        changed_key = self.project.files.get(path='figs/dot.png').s3_key
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            self.assertEqual(self.restore(v1).status_code, 200)
            self.assertTrue(exists(changed_key))  # still there until the transaction commits
        for callback in callbacks:
            callback()
        self.assertFalse(exists(changed_key))
        self.assertFalse(exists(old_key) and old_key == changed_key)

    def test_restoring_an_identical_state_writes_nothing(self):
        v1 = self.build_v1()
        res = self.restore(v1)
        self.assertEqual((res.status_code, res.data['restored']), (200, False))
        self.assertEqual(ProjectVersion.objects.count(), 1)

    def test_a_compile_after_a_restore_does_not_duplicate_the_version(self):
        v1 = self.build_v1()
        self.drift()
        self.save_version()
        self.restore(v1)
        import shutil
        import tempfile
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        _, created = snapshot.record(self.project, tex.materialise(self.project, root), b'%PDF', 'main.tex', 'pdflatex')
        self.assertFalse(created)
        self.assertEqual(ProjectVersion.objects.count(), 3)

    def test_a_file_can_turn_into_a_folder_and_back(self):
        files.write_text(self.project, 'a', 'I am a file')
        files.write_text(self.project, 'z/inner.tex', 'inner')
        file_version = self.save_version()
        files.delete(self.project, 'a')
        files.delete(self.project, 'z')
        files.write_text(self.project, 'a/b.tex', 'now a folder')
        files.write_text(self.project, 'z', 'now a file')
        folder_version = self.save_version()
        self.assertEqual(self.restore(file_version).status_code, 200)
        self.assertEqual(state(self.project), {'a': ('text', 'I am a file'), 'z/inner.tex': ('text', 'inner')})
        self.assertEqual(self.restore(folder_version).status_code, 200)
        self.assertEqual(state(self.project), {'a/b.tex': ('text', 'now a folder'), 'z': ('text', 'now a file')})

    def test_a_failed_binary_copy_leaves_the_project_unchanged(self):
        v1 = self.build_v1()
        self.drift()
        before = state(self.project)
        keys_before = set(self.project.files.exclude(s3_key='').values_list('s3_key', flat=True))
        real = storage.copy
        calls = []

        def flaky(src, dst):
            calls.append(dst)
            if len(calls) == 2:
                raise RuntimeError('s3 hiccup')
            real(src, dst)

        with mock.patch('projects.files.storage.copy', side_effect=flaky):
            res = self.restore(v1)
        self.assertEqual(res.status_code, 500)
        self.assertIn('nothing was changed', res.data['error'])
        self.assertEqual(state(self.project), before)
        self.assertEqual(ProjectVersion.objects.count(), 1)
        self.assertEqual(set(self.project.files.exclude(s3_key='').values_list('s3_key', flat=True)), keys_before)
        self.assertFalse(exists(calls[0]))  # the object staged before the failure was cleaned up

    def test_a_failure_recording_the_version_rolls_everything_back(self):
        v1 = self.build_v1()
        self.drift()
        before = state(self.project)
        staged = []
        real = pfiles_apply = __import__('projects.files', fromlist=['apply_changes']).apply_changes

        def spy(*args, **kwargs):
            applied = real(*args, **kwargs)
            staged.extend(applied.keys.values())
            return applied

        with mock.patch('versions.views.pfiles.apply_changes', side_effect=spy), \
                mock.patch('versions.views.snapshot.record_restore', side_effect=RuntimeError('db hiccup')):
            res = self.restore(v1)
        self.assertEqual(res.status_code, 500)
        self.assertEqual(state(self.project), before)
        self.assertTrue(staged)
        self.assertFalse(any(exists(k) for k in staged))
        del pfiles_apply

    def test_a_version_whose_content_was_lost_cannot_be_restored(self):
        v1 = self.build_v1()
        self.drift()
        before = state(self.project)
        VersionBlob.objects.filter(project=self.project, text='version one').delete()
        res = self.restore(v1)
        self.assertEqual(res.status_code, 409)
        self.assertEqual(state(self.project), before)

    def test_permissions(self):
        v1 = self.build_v1()
        self.drift()
        before = state(self.project)
        viewer = make_user('viewer@example.com')
        Membership.objects.create(workspace=self.project.workspace, user=viewer, role=Membership.VIEWER)
        for c in (client_for(viewer), self.guest('viewer')):
            self.assertEqual(self.restore(v1, c).status_code, 403)
        self.assertEqual(self.restore(v1, client_for(make_user('stranger@example.com'))).status_code, 404)
        other = Project.objects.get(pk=self.new_project('Other'))
        files.write_text(other, 'main.tex', 'x')
        theirs = self.save_version(other)
        self.assertEqual(self.restore(theirs).status_code, 404)
        self.assertEqual(state(self.project), before)
        self.assertEqual(self.restore(v1, self.guest('editor')).status_code, 200)  # an editor guest may

    def test_live_edits_that_cannot_be_saved_block_the_restore(self):
        v1 = self.build_v1()
        self.drift()
        before = state(self.project)
        with mock.patch('versions.views.flush_room', return_value=False):
            res = self.restore(v1)
        self.assertEqual(res.status_code, 409)
        self.assertEqual(state(self.project), before)


class RestoreFileTests(VersionApiBase):
    """POST …/versions/:vid/restore-file {path}: one file back, nothing else touched, no version recorded."""
    build_v1, drift = RestoreTests.build_v1, RestoreTests.drift

    def restore_file(self, version, path, client=None):
        return (client or self.c).post(self.url(version.id, 'restore-file'), {'path': path}, format='json')

    def test_one_modified_file_comes_back_and_the_others_keep_their_changes(self):
        v1 = self.build_v1()
        self.drift()
        before = state(self.project)
        res = self.restore_file(v1, 'main.tex')
        self.assertEqual((res.status_code, res.data['restored']), (200, True), res.content)
        after = state(self.project)
        self.assertEqual(after['main.tex'], ('text', 'version one'))
        self.assertEqual({k: v for k, v in after.items() if k != 'main.tex'}, {k: v for k, v in before.items() if k != 'main.tex'})
        self.assertEqual(ProjectVersion.objects.count(), 1)  # no version recorded

    def test_a_deleted_file_comes_back_and_a_binary_is_byte_identical(self):
        v1 = self.build_v1()
        self.drift()
        self.assertEqual(self.restore_file(v1, 'sec/a.tex').status_code, 200)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.restore_file(v1, 'figs/dot.png').data['restored'], True)
        after = state(self.project)
        self.assertEqual(after['sec/a.tex'], ('text', 'section a'))
        self.assertEqual(after['figs/dot.png'], ('binary', make_png()))
        self.assertEqual(after['extra.tex'], ('text', 'did not exist in v1'))

    def test_a_file_that_already_matches_writes_nothing(self):
        v1 = self.build_v1()
        self.drift()
        files.write_text(self.project, 'main.tex', 'version one')
        res = self.restore_file(v1, 'main.tex')
        self.assertEqual((res.status_code, res.data['restored']), (200, False))

    def test_paths_must_be_files_of_the_version(self):
        v1 = self.build_v1()
        self.assertEqual(self.restore_file(v1, 'extra.tex').status_code, 404)  # not in the version
        self.assertEqual(self.restore_file(v1, 'empty').status_code, 404)  # a folder is not a file
        self.assertEqual(self.restore_file(v1, '../etc/passwd').status_code, 400)
        self.assertEqual(self.restore_file(v1, '').status_code, 400)

    def test_a_folder_now_at_that_path_is_not_replaced(self):
        v1 = self.build_v1()
        files.delete(self.project, 'main.tex')
        files.write_text(self.project, 'main.tex/inner.tex', 'a folder now')
        before = state(self.project)
        res = self.restore_file(v1, 'main.tex')
        self.assertFalse(res.data['ok'])
        self.assertEqual(state(self.project), before)

    def test_lost_content_is_refused(self):
        v1 = self.build_v1()
        self.drift()
        VersionBlob.objects.filter(project=self.project, text='version one').delete()
        self.assertEqual(self.restore_file(v1, 'main.tex').status_code, 409)

    def test_file_permissions(self):
        v1 = self.build_v1()
        self.drift()
        before = state(self.project)
        for role in (Membership.VIEWER, Membership.COMMENTER):
            user = make_user(f'{role}@example.com')
            Membership.objects.create(workspace=self.project.workspace, user=user, role=role)
            self.assertEqual(self.restore_file(v1, 'main.tex', client_for(user)).status_code, 403)
        self.assertEqual(self.restore_file(v1, 'main.tex', self.guest('viewer')).status_code, 403)
        self.assertEqual(self.restore_file(v1, 'main.tex', client_for(make_user('stranger@example.com'))).status_code, 404)
        self.assertEqual(state(self.project), before)
        self.assertEqual(self.restore_file(v1, 'main.tex', self.guest('editor')).status_code, 200)


@override_settings(COLLAB_ROOM_EVICT_SECONDS=30)  # a room whose last client left stays for a long time
class RestoreWithRealRoomsTests(CollabTestBase):
    async def setup_versions(self):
        def build():
            files.write_text(self.project, 'main.tex', 'the first version')
            import shutil
            import tempfile
            root = tempfile.mkdtemp()
            try:
                v1, _ = snapshot.record(self.project, tex.materialise(self.project, root), b'%PDF-1', 'main.tex', 'pdflatex')
            finally:
                shutil.rmtree(root, True)
            files.write_text(self.project, 'main.tex', 'the second version')
            return v1
        return await self.db(build)

    async def restore(self, version):
        client = await self.db(client_for, self.user)
        return await sync_to_async(client.post, thread_sensitive=False)(
            f'/api/projects/{self.pid}/versions/{version.id}/restore', {}, format='json')

    async def restore_file(self, version, path):
        client = await self.db(client_for, self.user)
        return await sync_to_async(client.post, thread_sensitive=False)(
            f'/api/projects/{self.pid}/versions/{version.id}/restore-file', {'path': path}, format='json')

    async def test_open_editors_on_every_replica_get_the_restored_text(self):
        for restore in (self.restore, lambda v: self.restore_file(v, 'main.tex')):
            v1 = await self.setup_versions()
            alice, bob = await self.join(self.manager(), name='alice'), await self.join(self.manager(), name='bob')
            await settle(alice, bob)
            self.assertEqual(str(alice.text), 'the second version')
            done = await restore(v1)
            self.assertEqual((done.status_code, done.data['restored']), (200, True), done.content)
            await settle(alice, bob)
            self.assertEqual((str(alice.text), str(bob.text)), ('the first version',) * 2)
            self.assertIsNone(alice.close)
            alice.insert(0, 'typed after: ')  # and it stays: the next live save does not bring the old text back
            await settle(alice, bob)
            await asyncio.sleep(0.3)
            self.assertEqual(await self.db(self.file_text), 'typed after: the first version')
            await alice.disconnect()
            await bob.disconnect()

    async def test_an_idle_room_does_not_bring_the_old_text_back(self):
        v1 = await self.setup_versions()
        m = self.manager()
        alice = await self.join(m, name='alice')
        await settle(alice)
        await alice.disconnect()
        await asyncio.sleep(0.3)
        self.assertEqual((await self.restore(v1)).status_code, 200)  # the room is still there, with nobody in it
        bob = await self.join(m, name='bob')
        await settle(bob)
        self.assertEqual(str(bob.text), 'the first version')
        await bob.disconnect()

    async def test_unsaved_live_edits_count_as_the_current_text(self):
        v1 = await self.setup_versions()
        await self.db(files.write_text, self.project, 'main.tex', 'the first version')
        alice = await self.join(self.manager(), name='alice')
        await settle(alice)
        with override_settings(COLLAB_FLUSH_DEBOUNCE_MS=60_000):
            alice.insert(0, '>> ')  # only the live document differs from the version
            await settle(alice)
            done = await self.restore(v1)
        self.assertEqual((done.status_code, done.data['restored']), (200, True), done.content)
        await settle(alice)
        self.assertEqual(str(alice.text), 'the first version')
        await alice.disconnect()

    async def test_a_removed_file_closes_and_a_folder_row_does_not_close_its_files(self):
        v1 = await self.setup_versions()
        await self.db(files.write_text, self.project, 'extra.tex', 'not in v1')
        m = self.manager()
        alice, bob = await self.join(m, name='alice', path='extra.tex'), await self.join(m, name='bob')
        await settle(alice, bob)
        self.assertEqual((await self.restore(v1)).status_code, 200)
        await settle(alice, bob)
        self.assertEqual(alice.close, (4404, 'File deleted'))
        await asyncio.sleep(0.3)
        self.assertEqual(await self.db(lambda: list(self.project.files.values_list('path', flat=True))), ['main.tex'])
        self.assertIsNone(bob.close)
        await bob.disconnect()

        def with_folder_row():
            files.write_text(self.project, 'sec/a.tex', 'section')
            self.project.files.create(path='sec', kind='dir')
        await self.db(with_folder_row)
        carol = await self.join(m, name='carol', path='sec/a.tex')
        await settle(carol)
        await self.db(files.apply_changes, self.project, [], ['sec'])
        await settle(carol)
        self.assertIsNone(carol.close)
        await carol.disconnect()

    async def test_a_binary_file_open_in_the_app_is_replaced(self):
        """Binary files have no live document, so there is nothing to block or tell."""
        def build():
            files.write_binary(self.project, 'fig.png', b'one')
        await self.db(build)
        v1 = await self.setup_versions()
        await self.db(files.write_binary, self.project, 'fig.png', b'two!')
        self.assertEqual((await self.restore(v1)).status_code, 200)
        from projects import storage
        row = await self.db(lambda: self.project.files.get(path='fig.png'))
        self.assertEqual(await self.db(lambda: storage.get_bytes(row.s3_key)), b'one')
