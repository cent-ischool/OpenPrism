from datetime import timedelta

from celery import shared_task
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.utils import timezone

from accounts import mail

from .models import BackupRun

KEEP_RUNS_DAYS = 400


def problem():
    """What is wrong with the backups, or ''. Silence counts: a job that never ran is a problem too."""
    last = BackupRun.objects.filter(finished_at__isnull=False).order_by('-started_at').first()
    good = BackupRun.objects.filter(ok=True).order_by('-started_at').first()
    if last and not last.ok:
        return f'The backup of {last.started_at:%Y-%m-%d %H:%M} UTC failed: {last.error}'
    limit = timezone.now() - timedelta(hours=settings.BACKUP_MAX_AGE_HOURS)
    if good is None:
        return 'No backup has been made yet.'
    if good.started_at < limit:
        return f'The last good backup is from {good.started_at:%Y-%m-%d %H:%M} UTC, more than {settings.BACKUP_MAX_AGE_HOURS} hours ago.'
    return ''


@shared_task(name='backups.tasks.check_backups', ignore_result=True)
def check_backups():
    """Hourly: mail every superadmin when the backups are not in order, at most once a day (#127). Off while
    BACKUP_MAX_AGE_HOURS is 0, i.e. where no backups are scheduled."""
    BackupRun.objects.filter(started_at__lt=timezone.now() - timedelta(days=KEEP_RUNS_DAYS)).delete()
    if settings.BACKUP_MAX_AGE_HOURS <= 0:
        return
    text = problem()
    if not text:
        cache.delete('backup-problem-mailed')  # the next problem is news again
    elif cache.add('backup-problem-mailed', 1, 24 * 3600):
        for user in get_user_model().objects.filter(is_active=True, is_superuser=True):
            mail.send_template(user.email, 'backup_problem', {'name': user.name or user.email, 'problem': text})
