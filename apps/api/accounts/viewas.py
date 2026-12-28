"""View as another person (v0.2.0, #119-#123): a superadmin opens the app exactly as a user sees it, to check roles and
troubleshoot. It can look, never change.

The flow: the admin's *View as this person* page (accounts/admin.py) asks for a reason, writes a `ViewAsSession` row and
sends the browser to `/view-as#<code>` in a new tab. The code is random, lives CODE_SECONDS, works once and only its hash
is kept; in the fragment it never reaches a server or a log. `POST /api/admin/impersonate {code}` exchanges it for an
access token for the *target* account that names the superadmin in an `act` claim (RFC 8693) and the session in `vas`.
There is no refresh token, so it ends by itself after VIEW_AS_MINUTES; `DELETE` on the same URL ends it at once.

The limits live in the authentication class, not in the views, so no view can forget them. Every request with such a
token re-checks the session row, the superadmin and the target (`live()`), and `guard()` then refuses everything that is
not on a short list: `READABLE` for GET, `WRITABLE` for the rest. A new endpoint is refused until someone adds it here.
URL tokens minted on the way (common/urltokens.py) name the session too and get the same treatment; live editing rooms
refuse them (collab/consumers.py).

The endpoint is in viewasapi.py: DRF imports this module (its default authentication) while it loads its own views, so
nothing here may import `rest_framework.views`."""
import hashlib
import secrets
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.tokens import AccessToken

from . import mail
from .models import ViewAsSession

CODE_SECONDS = 60
MAX_REASON = 500
ACT, SESSION = 'act', 'vas'   # claims
REFUSED = 'You are viewing this account as an administrator: nothing can be changed.'
HIDDEN = 'This is not shown while you view an account as an administrator.'
ENDED = 'Viewing this account has ended.'

# What a viewing superadmin may read. Not here, on purpose: sign-in methods, sign-in history, two-factor status, the
# email change, credential history and everything about the person's Zotero or AI keys.
READABLE = {
    'api/health', 'api/config', 'api/status',
    'api/auth/me',
    'api/workspaces', 'api/workspaces/<uuid:pk>', 'api/workspaces/<uuid:pk>/storage',
    'api/workspaces/<uuid:pk>/ai', 'api/workspaces/<uuid:pk>/llm',   # answered as for a member who cannot manage them
    'api/templates',
    'api/projects', 'api/projects/<uuid:pk>/tree', 'api/projects/<uuid:pk>/file', 'api/projects/<uuid:pk>/files',
    'api/projects/<uuid:pk>/blob', 'api/projects/<uuid:pk>/export', 'api/projects/<uuid:pk>/ai',
    'api/projects/<uuid:pk>/comments', 'api/projects/<uuid:pk>/github',   # which repository, never whose token
    'api/projects/<uuid:pk>/collab/status', 'api/projects/<uuid:pk>/collab/invites',
    'api/projects/<uuid:pk>/versions', 'api/projects/<uuid:pk>/versions/diff',
    'api/projects/<uuid:pk>/versions/<uuid:version_id>', 'api/projects/<uuid:pk>/versions/<uuid:version_id>/pdf',
    'api/projects/<uuid:pk>/versions/<uuid:version_id>/file', 'api/projects/<uuid:pk>/versions/<uuid:version_id>/log',
    'api/jobs/<uuid:pk>', 'api/jobs/<uuid:pk>/pdf', 'api/transfer/status/<str:job_id>',
}
# The only requests other than GET: a link token for images and PDFs (it carries the same limits), and stopping.
WRITABLE = {('POST', 'api/url-token'), ('DELETE', 'api/admin/impersonate')}

User = get_user_model()


class ViewAsError(Exception):
    """The message is safe to show to the superadmin."""


def viewing(request):
    """The ViewAsSession behind this request, or None for everyone acting as themselves."""
    return getattr(getattr(request, 'user', None), 'view_as', None)


def refusal(actor, target):
    """Why `actor` may not view as `target`, or ''. Asked when starting and again on every request."""
    from .adminhandoff import allowed
    if actor is None or not (allowed(actor) and actor.is_staff):
        return 'Only superadmins can view the app as someone else.'
    if target is None or not target.is_active:
        return 'This account is not active.'
    if target.is_superuser or target.is_staff:
        return 'Superadmin and staff accounts cannot be viewed.'
    return ''


def _key(code):
    return 'view-as:' + hashlib.sha256(code.encode()).hexdigest()


def start(actor, target, reason):
    """Record the session and return its one-time code. The session's clock starts when the code is exchanged."""
    reason = ' '.join(str(reason or '').split())
    if not reason:
        raise ViewAsError('Say why you need to view this account.')
    if len(reason) > MAX_REASON:
        raise ViewAsError(f'Keep the reason under {MAX_REASON} characters.')
    why_not = refusal(actor, target)
    if why_not:
        raise ViewAsError(why_not)
    session = ViewAsSession.objects.create(actor=actor, actor_email=actor.email, target=target, target_email=target.email,
                                           reason=reason, expires_at=timezone.now() + timedelta(seconds=CODE_SECONDS))
    code = secrets.token_urlsafe(32)
    cache.set(_key(code), str(session.pk), CODE_SECONDS)
    return code, session


def redeem(code):
    """(access token, session) for a fresh code, once; None for anything else. Tells the person by mail."""
    key = _key(str(code or '')[:100])
    pk = cache.get(key)
    if pk is None or not cache.delete(key):  # whoever deletes it first wins: a second request finds nothing
        return None
    with transaction.atomic():
        session = (ViewAsSession.objects.select_for_update(of=('self',)).select_related('actor', 'target')
                   .filter(pk=pk, started_at=None, ended_at=None).first())
        if session is None or refusal(session.actor, session.target):
            return None
        session.started_at = timezone.now()
        session.expires_at = session.started_at + timedelta(minutes=settings.VIEW_AS_MINUTES)
        session.save(update_fields=['started_at', 'expires_at'])
        transaction.on_commit(lambda: mail.send_template(session.target_email, 'account_viewed', {
            'name': session.target.name or session.target_email, 'actor': session.actor_email, 'reason': session.reason,
            'minutes': settings.VIEW_AS_MINUTES}))
    token = AccessToken.for_user(session.target)
    token.set_exp(lifetime=timedelta(minutes=settings.VIEW_AS_MINUTES))
    token[ACT] = {'sub': str(session.actor_id)}
    token[SESSION] = str(session.pk)
    return str(token), session


def live(session_id, user):
    """The running session `session_id` in which `user` is being viewed, or None once it ended, ran out, or either
    account no longer qualifies."""
    session = (ViewAsSession.objects.select_related('actor')
               .filter(pk=session_id, target=user, started_at__isnull=False, ended_at=None, expires_at__gt=timezone.now()).first())
    return session if session and not refusal(session.actor, user) else None


def stop(session):
    ViewAsSession.objects.filter(pk=session.pk, ended_at=None).update(ended_at=timezone.now())


def guard(request):
    """Refuse what a viewing superadmin may not do. Matches the URL pattern, so it cannot be fooled by the path."""
    match = getattr(request, 'resolver_match', None)
    route = getattr(match, 'route', '')
    if request.method in ('GET', 'HEAD', 'OPTIONS'):
        if route not in READABLE:
            raise PermissionDenied(HIDDEN)
    elif (request.method, route) not in WRITABLE:
        raise PermissionDenied(REFUSED)


def attach(request, user, session_id):
    """Mark `user` (the principal of this request) as being viewed, and apply the limits."""
    session = live(session_id, user)
    if session is None:
        raise AuthenticationFailed(ENDED)
    user.view_as = session
    guard(request)


class Authentication(JWTAuthentication):
    """The API's bearer-token authentication. Use this, never simplejwt's class: that one would take a viewing token for
    the person's own."""

    def authenticate(self, request):
        result = super().authenticate(request)
        if result is not None:
            user, token = result
            if ACT in token or SESSION in token:
                attach(request, user, token.get(SESSION))
        return result
