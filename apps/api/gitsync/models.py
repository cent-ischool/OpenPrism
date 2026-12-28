from django.conf import settings
from django.db import models


class ProjectRepo(models.Model):
    """The GitHub branch and folder a project is synced with (#231). The access token is not here: each person syncs with
    their own (integrations.GitHubConnection)."""
    project = models.OneToOneField('projects.Project', on_delete=models.CASCADE, related_name='github_repo')
    github_id = models.PositiveBigIntegerField()   # the repository itself: another one can take over a name
    full_name = models.CharField(max_length=200)   # owner/name, as GitHub last gave it
    branch = models.CharField(max_length=255)
    folder = models.CharField(max_length=1024, blank=True)   # '' = the whole repository
    linked_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    # The last sync. '' and {} until the first one: both sides are then compared without a common starting point.
    last_commit = models.CharField(max_length=64, blank=True)
    synced_at = models.DateTimeField(null=True, blank=True)
    synced_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name='+')
    # {path: {sha, mode, local, size, key, sha256, crlf?}}: GitHub's blob hash and file mode, and the hash (made the same way) and size of
    # our copy at the last sync. `key` is a binary's object then: the same key still holds the same bytes, so an untouched
    # binary is recognised without reading it. It may be gone since, so a backup's check does not look at it.
    # `crlf`: the file has Windows line endings on GitHub and plain ones here, so the two hashes differ (engine.local_form).
    files = models.JSONField(default=dict)
    # {commit, files, by}: a commit we made, written down before the branch was asked to move to it. If the answer got
    # lost, the next sync finds out whether it arrived (engine.settle).
    pending = models.JSONField(null=True, blank=True)
    skipped = models.JSONField(default=list)   # [{path, reason, sha?}]: on GitHub, but not something a project can hold
