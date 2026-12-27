import uuid

from django.conf import settings
from django.db import models


class CommentThread(models.Model):
    """A discussion anchored to a range of a text file. The anchor is the quoted text plus a little context either
    side; the character offsets are only a hint, because the file keeps changing (see anchor.py)."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey('projects.Project', on_delete=models.CASCADE, related_name='comment_threads')
    path = models.CharField(max_length=1024)
    anchor_from = models.PositiveIntegerField()
    anchor_to = models.PositiveIntegerField()
    quote = models.TextField()
    prefix = models.CharField(max_length=64, blank=True, default='')
    suffix = models.CharField(max_length=64, blank=True, default='')
    resolved = models.BooleanField(default=False)
    resolved_by_name = models.CharField(max_length=200, blank=True, default='')
    resolved_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=['project', 'path'])]


class Comment(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    thread = models.ForeignKey(CommentThread, on_delete=models.CASCADE, related_name='comments')
    # An account, or an invite-link guest (identified by the invite, so they can edit their own comment while it lasts).
    author = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    guest_invite_id = models.CharField(max_length=36, blank=True, default='')
    author_name = models.CharField(max_length=200)  # kept if the account is deleted
    body = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
    edited_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['created_at']


class CommentMention(models.Model):
    """`user` was named with @ in a comment. The row stays when the comment is edited, so nobody is mailed twice for one."""
    comment = models.ForeignKey(Comment, on_delete=models.CASCADE, related_name='mentions')
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='+')
    mailed = models.BooleanField(default=False)  # a mail of its own was queued: the digest leaves it out

    class Meta:
        constraints = [models.UniqueConstraint(fields=['comment', 'user'], name='uniq_comment_mention')]


class CommentRead(models.Model):
    """`user` has had the comment on screen in the Comments panel. One row per comment, not a "read until" time: a time
    would mark a comment read that arrived in between, or one written by a server whose clock is a little behind."""
    comment = models.ForeignKey(Comment, on_delete=models.CASCADE, related_name='reads')
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='+')

    class Meta:
        constraints = [models.UniqueConstraint(fields=['comment', 'user'], name='uniq_comment_read')]


class CommentDigest(models.Model):
    """A person's digest mail: on unless they turned it off (no row: on, never sent)."""
    user = models.OneToOneField(settings.AUTH_USER_MODEL, primary_key=True, on_delete=models.CASCADE, related_name='comment_digest')
    enabled = models.BooleanField(default=True)
    sent_through = models.DateTimeField(null=True, blank=True)  # comments up to here were in a digest already
