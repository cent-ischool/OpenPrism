from botocore.exceptions import BotoCoreError, ClientError
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from backups.service import restore
from backups.store import BackupError, Store


class Command(BaseCommand):
    help = ('Restore a backup into the configured database and bucket, which must be empty. Without a name: list the '
            'backups. See deploy/backup/README.md.')

    def add_arguments(self, parser):
        parser.add_argument('name', nargs='?', help='a backup, or "latest"')
        parser.add_argument('--into', help='the name of the target database, to confirm where this goes')

    def handle(self, name=None, into=None, **options):
        db = connection.settings_dict
        try:
            names = Store().runs()
            if not name:
                self.stdout.write('\n'.join(names) or 'No finished backups.')
                return
            if name == 'latest':
                if not names:
                    raise CommandError('No finished backups.')
                name = names[-1]
            if into != db['NAME']:
                raise CommandError(f"This restores {name} into database {db['NAME']} on {db['HOST']} and bucket "
                                   f"{settings.S3_BUCKET} at {settings.S3_ENDPOINT_URL}. To go ahead add: --into {db['NAME']}")
            problems = restore(name, say=self.stdout.write)
        except (BackupError, BotoCoreError, ClientError) as exc:
            raise CommandError(str(exc))
        if problems:
            raise CommandError(f'Restored {name}, but {len(problems)} things are wrong:\n' + '\n'.join(problems[:50]))
        self.stdout.write(f'Restored {name}: every file the database names is there and every stored key can be read.')
