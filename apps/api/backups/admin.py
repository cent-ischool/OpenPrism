from django.contrib import admin

from common.admin import ReadOnlyAdmin

from .models import BackupRun


@admin.register(BackupRun)
class BackupRunAdmin(ReadOnlyAdmin):
    list_display = ('name', 'started_at', 'finished_at', 'ok', 'object_count', 'copied_count', 'dump_bytes', 'object_bytes', 'error')
    fields = ('name', 'started_at', 'finished_at', 'ok', 'error', 'dump_bytes', 'object_count', 'object_bytes', 'copied_count')
    ordering = ('-started_at',)
