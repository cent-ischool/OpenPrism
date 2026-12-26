from botocore.exceptions import BotoCoreError, ClientError
from django.core.management.base import BaseCommand, CommandError

from backups.service import run_backup
from backups.store import BackupError


class Command(BaseCommand):
    help = 'Back up the database and every stored file to the backup store (BACKUP_S3_*), then remove old backups.'

    def handle(self, **options):
        try:
            run = run_backup()
        except (BackupError, BotoCoreError, ClientError) as exc:
            raise CommandError(str(exc))
        self.stdout.write(f'Backup {run.name}: database {run.dump_bytes} bytes, {run.object_count} files '
                          f'({run.object_bytes} bytes, {run.copied_count} new).')
        if run.error:
            self.stderr.write(run.error)
