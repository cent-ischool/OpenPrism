"""Backup and restore (#127), against real Postgres, pg_dump and object storage: the round trip is the test that matters."""
import copy
import io
import uuid
from datetime import datetime, timedelta, timezone as tz
from unittest import mock, skipUnless

from django.conf import settings
from django.core import mail as outbox
from django.core.cache import cache
from django.core.management import CommandError, call_command
from django.db import connection, connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from accounts.models import User
from integrations import crypto
from integrations.models import AiProfile
from projects import files, storage
from projects.models import Project, Workspace

from . import postgres, service, tasks
from .models import BackupRun
from .store import BackupError, Store

SCRATCH = 'openprism-scratch'  # stands in for the app's bucket: these tests empty it (deploy/garage-init.sh makes it)


@skipUnless(settings.BACKUP_S3_BUCKET, 'needs a backup store (BACKUP_S3_*; compose has one)')
class BackupCase(TransactionTestCase):
    def setUp(self):
        prefix = f'test-{uuid.uuid4().hex}'
        overrides = override_settings(S3_BUCKET=SCRATCH, BACKUP_S3_PREFIX=prefix, BACKUP_KEEP_DAYS=30)
        overrides.enable()
        self.addCleanup(overrides.disable)
        self.store = Store()
        self.empty_bucket()
        self.addCleanup(self.empty_bucket)
        self.addCleanup(lambda: self.store.delete(self.store.list()))
        self.user = User.objects.create_user('ann@example.com', 'correct-horse-battery')
        ws = Workspace.objects.create(name='Lab')
        self.project = Project.objects.create(workspace=ws, name='Paper')
        self.text = 'Ünïcode, a tab\t, a \\backslash\nSET transaction_timeout = 0;\n'
        files.write_text(self.project, 'main.tex', self.text)
        self.png = bytes(range(256)) * 400
        files.write_binary(self.project, 'figs/a.png', self.png)
        AiProfile.objects.create(workspace=ws, profile='llm', api_key_encrypted=crypto.encrypt('sk-secret'), last_four='cret')

    def empty_bucket(self):
        storage.delete_keys(service.app_objects())

    def new_database(self):
        """An empty database next to the test one, as a Django connection alias."""
        name = f'restore_{uuid.uuid4().hex[:12]}'
        with connection.cursor() as cur:
            cur.execute(f'CREATE DATABASE {name}')
        connections.databases['restored'] = {**copy.deepcopy(connection.settings_dict), 'NAME': name}

        cls = type(self)     # Django refuses connections a test class did not declare, and cannot declare one made here
        declared, cls.databases = cls.databases, frozenset(cls.databases) | {'restored'}

        def drop():
            cls.databases = declared
            connections['restored'].close()
            del connections['restored']
            del connections.databases['restored']
            with connection.cursor() as cur:
                cur.execute(f'DROP DATABASE {name} WITH (FORCE)')
        self.addCleanup(drop)
        return 'restored'


class RoundTripTests(BackupCase):
    def test_everything_lost_and_restored(self):
        run = service.run_backup()
        self.assertTrue(run.ok, run.error)
        self.assertEqual((run.object_count, run.copied_count), (1, 1))
        self.empty_bucket()
        target = self.new_database()
        self.assertEqual(service.restore(run.name, using=target), [])

        project = Project.objects.using(target).get()
        rows = {f.path: f for f in project.files.using(target).exclude(kind='dir')}
        self.assertEqual(rows['main.tex'].content, self.text)
        self.assertEqual(storage.get_bytes(rows['figs/a.png'].s3_key), self.png)
        self.assertTrue(User.objects.using(target).get().check_password('correct-horse-battery'))
        self.assertEqual(crypto.decrypt(AiProfile.objects.using(target).get().api_key_encrypted), 'sk-secret')
        # Every table came back with every row (the run records itself after the dump).
        for model in connection.introspection.installed_models(connection.introspection.table_names()):
            if model is not BackupRun:
                self.assertEqual(model._base_manager.using(target).count(), model._base_manager.count(), model.__name__)
        # The restored database is complete for this release, and usable: sequences continue, constraints are there.
        call_command('migrate', database=target, check_unapplied=True, stdout=io.StringIO())
        Workspace.objects.using(target).create(name='New')

    def test_a_second_backup_copies_only_what_is_new(self):
        first = service.run_backup()
        with mock.patch.object(service, 'datetime', wraps=datetime) as clock:
            clock.now.return_value = datetime.now(tz.utc) + timedelta(seconds=5)
            files.write_binary(self.project, 'figs/b.png', b'\x89PNG new')
            second = service.run_backup()
        self.assertEqual((second.object_count, second.copied_count), (2, 1))
        self.assertEqual(self.store.runs(), [first.name, second.name])

    def test_a_file_deleted_while_the_dump_runs_is_still_in_the_backup(self):
        real = postgres.dump

        def dump(db, sink):
            real(db, sink)
            files.delete(self.project, 'figs/a.png')   # the dump still names it
        with mock.patch.object(postgres, 'dump', dump):
            run = service.run_backup()
        self.empty_bucket()
        self.assertEqual(service.restore(run.name, using=self.new_database()), [])


class RefusalTests(BackupCase):
    def test_a_restore_never_overwrites(self):
        run = service.run_backup()
        with self.assertRaisesMessage(BackupError, 'is not empty'):
            service.restore(run.name)                                 # the live database
        storage.put_bytes('projects/other', b'x')
        target = self.new_database()
        with self.assertRaisesMessage(BackupError, 'not in this backup'):
            service.restore(run.name, using=target)
        self.assertEqual(postgres.tables(connections[target]), 0)

    def test_the_command_asks_for_the_target_by_name(self):
        run = service.run_backup()
        with self.assertRaisesMessage(CommandError, '--into'):
            call_command('restore_backup', run.name, stdout=io.StringIO())
        out = io.StringIO()
        call_command('restore_backup', stdout=out)
        self.assertEqual(out.getvalue().strip(), run.name)

    def test_a_damaged_dump_is_refused_and_a_broken_one_leaves_nothing(self):
        run = service.run_backup()
        good = self.store.open('runs', run.name, 'db.dump').read()
        target = self.new_database()
        self.store.upload(io.BytesIO(good[:-100] + b'x' * 100), 'runs', run.name, 'db.dump')
        with self.assertRaisesMessage(BackupError, 'checksum'):
            service.restore(run.name, using=target)
        with self.assertRaisesMessage(BackupError, 'nothing was kept'):
            postgres.load(connections[target].settings_dict, io.BytesIO(good[:len(good) // 2]))
        self.assertEqual(postgres.tables(connections[target]), 0)

    def test_missing_files_and_a_wrong_key_are_reported(self):
        self.assertEqual(service.check(), [])
        self.empty_bucket()
        with override_settings(CREDENTIAL_ENCRYPTION_KEY='MDEyMzQ1Njc4OTAxMjM0NTY3ODkwMTIzNDU2Nzg5MDE='):
            problems = service.check()
        self.assertEqual(len(problems), 2)
        self.assertIn('is missing', problems[0])
        self.assertIn('CREDENTIAL_ENCRYPTION_KEY', problems[1])
        self.assertNotIn('sk-secret', str(problems))

    def test_the_apps_own_bucket_is_not_a_backup_store(self):
        with override_settings(BACKUP_S3_BUCKET=SCRATCH), self.assertRaisesMessage(BackupError, 'own bucket'):
            Store()
        with override_settings(BACKUP_S3_BUCKET=''), self.assertRaisesMessage(BackupError, 'No backup store'):
            Store()


class FailureTests(BackupCase):
    def test_a_failed_dump_is_recorded_and_never_offered(self):
        with mock.patch.dict(connection.settings_dict, {'PASSWORD': 'wrong-pw-secret'}), self.assertRaises(CommandError):
            call_command('backup', stdout=io.StringIO())
        run = BackupRun.objects.get()
        self.assertFalse(run.ok)
        self.assertIn('pg_dump failed', run.error)
        self.assertNotIn('wrong-pw-secret', run.error)
        self.assertIsNotNone(run.finished_at)
        self.assertEqual(self.store.runs(), [])

    def test_only_one_at_a_time(self):
        other = connection.copy()
        self.addCleanup(other.close)
        with other.cursor() as cur:
            cur.execute('SELECT pg_advisory_lock(%s)', [service.LOCK])
        with self.assertRaisesMessage(BackupError, 'Another backup'):
            service.run_backup()

    def test_pruning_keeps_the_newest_three_and_every_file_they_need(self):
        names = []
        for day in range(5):
            when = datetime(2026, 1, 1 + day, tzinfo=tz.utc)
            files.write_binary(self.project, f'figs/{day}.png', b'image %d' % day)
            if day:
                files.delete(self.project, f'figs/{day - 1}.png')
            with mock.patch.object(service, 'datetime', wraps=datetime) as clock, mock.patch.object(service, 'prune'):
                clock.now.return_value = when
                names.append(service.run_backup().name)
        self.store.upload(io.BytesIO(b'half'), 'runs', '20260101T120000Z', 'db.dump')   # a run that died
        self.assertEqual(len(self.store.list('objects/')), 6)
        with override_settings(BACKUP_KEEP_DAYS=0):
            self.assertEqual(service.prune(self.store), [])
        self.assertEqual(service.prune(self.store), [names[0], '20260101T120000Z', names[1]])
        self.assertEqual(self.store.runs(), names[2:])
        self.assertEqual(len(self.store.list('objects/')), 4)      # a.png and the files of days 2, 3 and 4
        self.empty_bucket()
        self.assertEqual(service.restore(names[2], using=self.new_database()), [])


@override_settings(BACKUP_MAX_AGE_HOURS=30)
class MonitoringTests(TestCase):
    def setUp(self):
        cache.clear()
        User.objects.create_superuser('root@example.com', 'correct-horse-battery')
        User.objects.create_user('ann@example.com', 'correct-horse-battery')

    def run_at(self, hours_ago, ok=True, error=''):
        run = BackupRun.objects.create(name='x', ok=ok, error=error, finished_at=timezone.now())
        BackupRun.objects.filter(pk=run.pk).update(started_at=timezone.now() - timedelta(hours=hours_ago))

    def check(self):
        with self.captureOnCommitCallbacks(execute=True):
            tasks.check_backups()
        return [(m.to, m.body) for m in outbox.outbox]

    def test_a_fresh_backup_is_silent(self):
        self.run_at(20)
        self.assertEqual(self.check(), [])

    def test_never_overdue_and_failed_are_mailed_to_superadmins_once_a_day(self):
        self.assertIn('No backup has been made yet', self.check()[0][1])
        self.assertEqual(outbox.outbox[0].to, ['root@example.com'])
        self.run_at(40)
        self.assertEqual(len(self.check()), 1)                       # the same day: no second mail
        cache.clear()
        self.assertIn('more than 30 hours ago', self.check()[1][1])
        self.run_at(1, ok=False, error='pg_dump failed: no')
        cache.clear()
        self.assertIn('pg_dump failed: no', self.check()[2][1])
        self.run_at(0)                                               # fixed, then broken again: news
        self.assertEqual(len(self.check()), 3)
        self.run_at(-1, ok=False, error='again')
        self.assertEqual(len(self.check()), 4)

    def test_a_run_that_was_killed_shows_as_overdue(self):
        self.run_at(40)
        BackupRun.objects.create(name='y')                           # started, never finished
        self.assertIn('hours ago', self.check()[0][1])

    @override_settings(BACKUP_MAX_AGE_HOURS=0)
    def test_off_where_no_backups_are_scheduled(self):
        self.assertEqual(self.check(), [])
