"""Telling people about comments (#135): a mail at once to whoever is @mentioned, a digest at most once a day to the
people taking part in a discussion, and which comments a person has not read yet.

Mail goes only to verified addresses of active workspace members. Invite-link guests have no address, cannot mention
anyone (a link would otherwise be a way to send mail to the members) and have no unread count."""
import re
from collections import Counter
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from accounts import mail
from common import ratelimit
from projects.models import Membership

from .models import Comment, CommentDigest, CommentMention, CommentRead

MENTION_MAILS_PER_HOUR = 60  # per author; beyond it a mention still counts, and arrives with the digest
DIGEST_EVERY = timedelta(hours=24)
DIGEST_WINDOW = timedelta(days=3)  # never mail about anything older, e.g. after the task did not run for a while
DIGEST_ITEMS = 20
SETTLE = timedelta(minutes=1)  # leave the newest comments for the next run: their transaction may still be open


def names(project):
    """{label: user} for everyone who can be mentioned in `project`: the name the app shows, told apart where two
    members share one."""
    users = [m.user for m in Membership.objects.filter(workspace_id=project.workspace_id, user__is_active=True)
             .select_related('user').order_by('id')]
    local = {u.id: u.email.split('@')[0] for u in users}
    label = {u.id: ' '.join(u.name.split()) or local[u.id] for u in users}
    for better in (lambda u: f'{label[u.id]} ({local[u.id]})', lambda u: u.email):
        count = Counter(v.lower() for v in label.values())
        label = {u.id: better(u) if count[label[u.id].lower()] > 1 else label[u.id] for u in users}
    return {label[u.id]: u for u in users}


def mentioned(body, people):
    """The users of `people` (from names()) that `body` mentions as @label; the longest label wins."""
    if '@' not in body or not people:
        return []
    by_lower = {label.lower(): user for label, user in people.items()}
    pattern = '|'.join(re.escape(label) for label in sorted(by_lower, key=len, reverse=True))
    found = re.findall(rf'(?<![\w@])@({pattern})(?!\w)', body, re.IGNORECASE)
    return list({by_lower[f.lower()].id: by_lower[f.lower()] for f in found if f.lower() in by_lower}.values())


def _short(text, limit):
    text = ' '.join(text.split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'


def _link(thread):
    return mail.app_link(f'/editor/{thread.project_id}?comment={thread.id}')


def notify_mentions(comment, project):
    """Record who `comment` mentions and mail those not told about it yet. Call it after the comment is committed."""
    if comment.author_id is None:
        return
    for user in mentioned(comment.body, names(project)):
        if user.id == comment.author_id:
            continue
        row, created = CommentMention.objects.get_or_create(comment=comment, user=user)
        if not created or not user.email_verified_at:
            continue
        if ratelimit.hit('mention-mail', comment.author_id, MENTION_MAILS_PER_HOUR, 3600):
            continue
        CommentMention.objects.filter(pk=row.pk).update(mailed=True)
        mail.send_template(user.email, 'comment_mention', {
            'author': comment.author_name, 'project': project.name, 'path': comment.thread.path,
            'quote': _short(comment.thread.quote, 200), 'comment': comment.body, 'link': _link(comment.thread)})


def read_ids(user, threads):
    """Ids of the comments in `threads` that `user` has read."""
    return set(CommentRead.objects.filter(user=user, comment__thread__in=threads).values_list('comment_id', flat=True))


def mark_read(user, project, comment_ids):
    ids = Comment.objects.filter(thread__project=project, pk__in=comment_ids).values_list('pk', flat=True)
    CommentRead.objects.bulk_create([CommentRead(comment_id=pk, user=user) for pk in ids], ignore_conflicts=True)


def digest_comments(user, since, until):
    """Comments by others that `user` has not read, in discussions they take part in: threads they wrote in or were
    mentioned in, and every thread of a project they created."""
    taking_part = (Q(thread__project__created_by=user)
                   | Q(thread__in=Comment.objects.filter(author=user).values('thread'))
                   | Q(thread__in=CommentMention.objects.filter(user=user).values('comment__thread')))
    return (Comment.objects.filter(taking_part, created_at__gt=since, created_at__lte=until, thread__project__trashed=False,
                                   thread__project__workspace__in=Membership.objects.filter(user=user).values('workspace'))
            .exclude(author=user)
            .exclude(pk__in=CommentRead.objects.filter(user=user).values('comment'))
            .exclude(pk__in=CommentMention.objects.filter(user=user, mailed=True).values('comment'))
            .select_related('thread__project').order_by('thread__project__name', 'thread__project_id', 'created_at'))


def _digest(user, now):
    """Queue `user`'s digest if one is due and there is something in it."""
    until = now - SETTLE
    with transaction.atomic():
        CommentDigest.objects.get_or_create(user=user)
        state = CommentDigest.objects.select_for_update().get(user=user)  # a second run waits here, then finds it sent
        if not state.enabled or (state.sent_through and state.sent_through > now - DIGEST_EVERY):
            return False
        since = max(filter(None, (state.sent_through, now - DIGEST_WINDOW)))
        comments = list(digest_comments(user, since, until))
        if not comments:
            return False
        state.sent_through = until
        state.save(update_fields=['sent_through'])
    projects = {}
    for c in comments[:DIGEST_ITEMS]:
        projects.setdefault(c.thread.project_id, {'name': c.thread.project.name, 'comments': []})['comments'].append(
            {'author': c.author_name, 'path': c.thread.path, 'quote': _short(c.thread.quote, 80), 'body': _short(c.body, 300),
             'link': _link(c.thread)})
    mail.send_template(user.email, 'comment_digest', {
        'count': len(comments), 'more': max(0, len(comments) - DIGEST_ITEMS), 'projects': list(projects.values()),
        'settings_link': mail.app_link('/account')})
    return True


def send_digests(now=None):
    """Hourly. The first comment is mailed within about an hour, then whatever follows once a day at most."""
    now = now or timezone.now()
    users = (get_user_model().objects.filter(is_active=True, email_verified_at__isnull=False, pk__in=Membership.objects.filter(
        workspace__projects__comment_threads__comments__created_at__gt=now - DIGEST_WINDOW).values('user'))
        .exclude(pk__in=CommentDigest.objects.filter(Q(enabled=False) | Q(sent_through__gt=now - DIGEST_EVERY)).values('user')))
    return sum(_digest(user, now) for user in users)
