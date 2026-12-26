from django.db import models


class BackupRun(models.Model):
    """One run of `manage.py backup`: what the monitoring reads (tasks.check_backups, the admin). The backup itself lives
    in the backup store and does not need this row: a restore reads only the store."""
    name = models.CharField(max_length=40)  # its folder in the backup store, e.g. 20261226T073000Z
    started_at = models.DateTimeField(auto_now_add=True, db_index=True)
    finished_at = models.DateTimeField(null=True, blank=True)  # blank: running, or killed before it could say so
    ok = models.BooleanField(default=False)
    error = models.CharField(max_length=500, blank=True)
    dump_bytes = models.BigIntegerField(default=0)
    object_count = models.IntegerField(default=0)
    object_bytes = models.BigIntegerField(default=0)
    copied_count = models.IntegerField(default=0)  # objects that were not in the backup store yet

    def __str__(self):
        return self.name
