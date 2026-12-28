"""GitHub REST API client (#230). The host is fixed (settings.GITHUB_API_BASE), so no SSRF guard; responses are untrusted.

The token is a person's own: decrypt it with token_for() where it is used, and never put it in a Job, a task argument, a log
line or an error message."""
import re
import time
from datetime import datetime, timezone as tz
from urllib.parse import urljoin, urlsplit

import httpx
from django.conf import settings
from django.utils import timezone

from . import crypto
from .models import GitHubConnection

MAX_WAIT = 5  # seconds we are willing to sleep for a rate limit before giving up with a friendly error
MAX_REDIRECTS = 3  # GitHub redirects a renamed or moved repository to its new address
TOKEN = re.compile(r'[A-Za-z0-9_]{20,255}')  # ghp_…, github_pat_…; also keeps line breaks out of the header


class GitHubError(Exception):
    """A message that is safe to show to the user. `code` is for callers that treat one case differently."""

    def __init__(self, message, code='error'):
        super().__init__(message)
        self.code = code


def token_for(user):
    conn = GitHubConnection.objects.filter(user=user).first()
    if conn is None:
        raise GitHubError('Connect your GitHub account first (Account settings, GitHub).', 'not_connected')
    try:
        return crypto.decrypt(conn.api_key_encrypted)
    except ValueError:
        raise GitHubError('The stored GitHub token cannot be read. Connect GitHub again.', 'not_connected') from None


def touch(user):
    GitHubConnection.objects.filter(user=user).update(last_used_at=timezone.now())


def request(token, method, path, params=None, body=None, retries=1, timeout=20, client=None, accept='application/vnd.github+json',
            max_wait=MAX_WAIT):
    """One API call; returns the httpx response of a success. Waits out a short rate limit, and follows redirects only on
    the API's own host, so the token is never sent anywhere else. `client`: an httpx.Client, to reuse its connections.
    `max_wait`: the longest rate limit to sit out, in seconds (a worker can wait longer than a web request)."""
    headers = {'Accept': accept, 'X-GitHub-Api-Version': '2022-11-28',
               'Authorization': f'Bearer {token}', 'User-Agent': 'openprism/1.0'}
    url, redirects, attempt = settings.GITHUB_API_BASE + path, 0, 0
    while True:
        try:
            res = (client or httpx).request(method, url, params=params, json=body, headers=headers, timeout=timeout)
        except httpx.HTTPError:
            raise GitHubError('Could not reach GitHub. Try again in a moment.', 'unreachable') from None
        if res.status_code in (301, 302, 307, 308):
            target = urljoin(url, res.headers.get('Location', ''))
            # 301 and 302 may turn a write into a GET: only 307 and 308 keep the method and the body
            if (redirects >= MAX_REDIRECTS or _origin(target) != _origin(settings.GITHUB_API_BASE)
                    or (method != 'GET' and res.status_code in (301, 302))):
                raise GitHubError('GitHub sent an unexpected redirect.', 'redirect')
            url, params, redirects = target, None, redirects + 1
            continue
        if res.status_code < 400:
            return res
        wait = _rate_limit_wait(res)
        if wait is not None:
            if wait <= max_wait and attempt < retries:
                attempt += 1
                time.sleep(max(wait, 1))
                continue
            raise GitHubError(f'GitHub asked us to slow down. Try again in {_duration(wait)}.', 'rate_limit')
        raise _error(res)


def _origin(url):
    parts = urlsplit(url)
    return parts.scheme, parts.netloc.lower()


def _rate_limit_wait(res):
    """Seconds until GitHub takes requests again, or None if this is not about a rate limit."""
    if res.status_code not in (403, 429):
        return None
    try:
        if 'Retry-After' in res.headers:
            return max(0, int(res.headers['Retry-After']))
        if res.headers.get('X-RateLimit-Remaining') == '0':
            return max(0, int(res.headers.get('X-RateLimit-Reset', 0)) - int(time.time()))
    except ValueError:
        return 60
    return 60 if res.status_code == 429 else None


def _duration(seconds):
    return f'{max(1, int(seconds))} s' if seconds < 120 else f'{round(seconds / 60)} minutes'


def _error(res):
    status = res.status_code
    if status == 401:
        return GitHubError('GitHub refused the token. It is wrong, expired or revoked: connect GitHub again.', 'unauthorized')
    if status == 403 and 'X-GitHub-SSO' in res.headers:
        return GitHubError('This organization wants the token authorized for single sign-on. Do that on GitHub, then try again.', 'forbidden')
    if status == 403:
        return GitHubError('The GitHub token is not allowed to do this. It needs "Contents: read and write" for the repository.', 'forbidden')
    if status == 404:
        return GitHubError('Not found on GitHub, or the token has no access to it.', 'not_found')
    if status == 409:
        return GitHubError('GitHub reports a conflict. Try again.', 'conflict')
    if status == 422:
        return GitHubError('GitHub did not accept the request.', 'unprocessable')
    return GitHubError(f'GitHub error ({status}). Try again in a moment.', 'server' if status >= 500 else 'error')


def json_of(res, kind=dict):
    try:
        data = res.json()
    except ValueError:
        data = None
    if not isinstance(data, kind):
        raise GitHubError('GitHub returned an unexpected reply.')
    return data


def verify_token(token):
    """(user id, username, expiry or None) of a token that GitHub accepts."""
    if not TOKEN.fullmatch(token):
        raise GitHubError('That does not look like a GitHub token. It starts with github_pat_.', 'unauthorized')
    try:
        res = request(token, 'GET', '/user')
    except GitHubError as exc:
        if exc.code == 'unauthorized':
            raise GitHubError('GitHub refused this token. It is wrong, expired or revoked.', exc.code) from None
        raise
    data = json_of(res)
    if not isinstance(data.get('id'), int) or not isinstance(data.get('login'), str):
        raise GitHubError('GitHub returned an unexpected reply.')
    return data['id'], data['login'][:100], _expiry(res.headers.get('GitHub-Authentication-Token-Expiration', ''))


def _expiry(value):
    """'2026-12-31 05:00:00 UTC' or '… +0000'; a token need not have one."""
    for fmt in ('%Y-%m-%d %H:%M:%S %z', '%Y-%m-%d %H:%M:%S UTC'):
        try:
            when = datetime.strptime(value, fmt)
        except ValueError:
            continue
        return when if when.tzinfo else when.replace(tzinfo=tz.utc)
    return None
