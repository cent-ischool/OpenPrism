"""A failed transfer leaves nothing behind: its half-built target project is deleted.

The job row is kept (it carries the error the panel shows), so it is detached from the project first: Job.project
cascades, and deleting the project would take the job with it."""
import logging

from django.db import transaction

from jobs.models import Job
from projects import files as pfiles, storage
from projects.models import Project

log = logging.getLogger(__name__)
NOTE = 'The unfinished project was removed.'


def discard_target(job):
    """Delete a failed transfer job's target project. Idempotent; a no-op for anything else."""
    if job.type != Job.TRANSFER or job.status != Job.FAILED or not job.project_id:
        return False
    with transaction.atomic():
        project = Project.objects.select_for_update().filter(pk=job.project_id).first()
        Job.objects.filter(pk=job.pk).update(project=None)
        job.project_id = None
        job.result = {**job.result, 'targetDeleted': True}
        job.progress_log = [*job.progress_log, NOTE]
        job.save(update_fields=['project', 'result', 'progress_log', 'updated_at'])
        if project is None:
            return False  # the user deleted it already
        project_id, prefixes = project.pk, pfiles.storage_prefixes(project)  # not this job's own: it is detached above
        project.delete()
    try:
        for prefix in prefixes:
            storage.delete_prefix(prefix)
    except Exception:  # the rows are gone; leftover objects only cost storage
        log.exception('could not delete storage of discarded transfer target %s', project_id)
    return True


def discard_failed_targets(job_ids):
    for job in Job.objects.filter(pk__in=job_ids, type=Job.TRANSFER, status=Job.FAILED).exclude(project=None):
        discard_target(job)
