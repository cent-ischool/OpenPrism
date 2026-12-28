"""Who pays for an AI job and whether they may: the key-source decision, the server-key policy (SERVER_LLM_KEY_USERS),
the per-user daily quota on the server key, the per-workspace daily limit, and the usage counts (integrations.LlmUsage).

Views call resolve() to pick the key, then charge() just before they create the Job, so a refused request never queues
anything. Limits count requests (jobs). The worker runs the job inside metered(), which adds the tokens the provider
reports to the row the request was counted in; tokens are for accounting and limit nothing."""
import logging
from contextlib import nullcontext
from datetime import datetime, time as dtime, timedelta

from django.conf import settings
from django.db import DatabaseError, connection
from django.db.models import F, Sum
from django.utils import timezone
from rest_framework.exceptions import APIException, PermissionDenied

from integrations.models import AiProfile, LlmUsage

from . import llm

log = logging.getLogger(__name__)

OWN_KEY_HINT = 'Add your own key in Settings.'


class LimitReached(APIException):
    status_code = 429

    def __init__(self, detail, wait):
        super().__init__(detail)
        self.wait = wait  # DRF's handler turns this into Retry-After


def today():
    return timezone.now().date()  # UTC (USE_TZ)


def _seconds_to_midnight():
    now = timezone.now()
    midnight = datetime.combine(now.date() + timedelta(days=1), dtime.min, tzinfo=now.tzinfo)
    return max(1, int((midnight - now).total_seconds()))


class Paid(tuple):
    """(public, secrets, source) as before, plus which project and setting the request was resolved for, so charge() can
    find the daily limit of the setting that actually pays."""
    def __new__(cls, public, secrets, source, project=None, profile='llm'):
        self = super().__new__(cls, (public, secrets, source))
        self.project, self.profile = project, profile
        return self


def resolve(request, workspace, public, secrets, project=None):
    """(public, secrets, source): the project's own setting for `public['profile']` (llm, search, vision; blank = llm),
    else the workspace's, replace the browser's whole config (endpoint, model and key belong together) when the user
    may use them; else the request's config if it carries a key (API clients); else the worker's OPENPRISM_LLM_*
    defaults, and then nothing of the request's config is kept (the worker never sends its key to a request's endpoint
    either). Search and Vision follow the AI model when unset. Personal keys are not a layer (#78): they are the
    settings of the person's personal workspace."""
    from integrations import aiprofiles
    public = dict(public)
    profile = public.pop('profile', '') or aiprofiles.LLM
    profile = profile if profile in aiprofiles.PROFILES else aiprofiles.LLM
    found = aiprofiles.usable(request.user, project, workspace, profile)
    if found:
        return Paid(found[0], {'apiKey': found[1]}, LlmUsage.PROJECT if found[2] == 'project' else LlmUsage.WORKSPACE,
                    project, profile)
    if secrets.get('apiKey'):
        return Paid(public, secrets, LlmUsage.BROWSER, project, profile)
    return Paid({}, {'apiKey': ''}, LlmUsage.SERVER, project, profile)


def may_use_server_key(user):
    policy = settings.SERVER_LLM_KEY_USERS
    if policy == 'all':
        return True
    if policy == 'verified':
        return bool(getattr(user, 'email_verified_at', None))
    if policy == 'staff':
        return bool(user.is_staff)
    return False


def _bump(user_id, workspace_id, source, project_id=None, profile=''):
    """Count one job, atomically (one upsert, so concurrent first requests of the day cannot collide). Returns the row's id."""
    table = LlmUsage._meta.db_table
    with connection.cursor() as cur:
        cur.execute(
            f'INSERT INTO {table} (day, user_id, workspace_id, project_id, profile, source, count) VALUES (%s, %s, %s, %s, %s, %s, 1) '
            f'ON CONFLICT ON CONSTRAINT llm_usage_unique_row DO UPDATE SET count = {table}.count + 1 RETURNING id',
            [today(), user_id, workspace_id, project_id, profile, source])
        return cur.fetchone()[0]


def _unbump(user_id, workspace_id, source, project_id=None, profile=''):
    LlmUsage.objects.filter(day=today(), user_id=user_id, workspace_id=workspace_id, project_id=project_id, profile=profile,
                            source=source, count__gt=0).update(count=F('count') - 1)


def _count(**filters):
    return LlmUsage.objects.filter(day=today(), **filters).aggregate(n=Sum('count'))['n'] or 0


def charge(request, source, workspace, paid=None):
    """Apply the policy and the daily limits for one job paid by `source`, and count it. Raises 403/429. Given the
    request's `paid` (from resolve()), a project or workspace setting is held to its own daily limit, at its own level and
    for that setting only, and a refusal never falls back to another key. Returns the id of the usage row, which
    the view keeps as the job's params['usageId'] for metered()."""
    from integrations import aiprofiles
    user, workspace_id = request.user, workspace.id if workspace is not None else None
    if source == LlmUsage.SERVER and not may_use_server_key(user):
        raise PermissionDenied(f"The server's AI key is not available to your account. {OWN_KEY_HINT}")
    served = None
    if source in (LlmUsage.PROJECT, LlmUsage.WORKSPACE):
        project = getattr(paid, 'project', None)
        served = aiprofiles.serving_row(project, workspace, getattr(paid, 'profile', aiprofiles.LLM))
    row, level = served if served else (None, None)
    profile = row.profile if row else ''
    project_id = row.project_id if (row is not None and level == 'project') else None
    usage_id = _bump(user.id, workspace_id, source, project_id, profile)  # count first, then check: concurrent requests cannot both slip under
    if source == LlmUsage.SERVER and settings.SERVER_LLM_DAILY_QUOTA and \
            _count(user=user, source=LlmUsage.SERVER) > settings.SERVER_LLM_DAILY_QUOTA:
        _unbump(user.id, workspace_id, source, project_id, profile)
        raise LimitReached(f"You have used today's AI requests on the server's key. {OWN_KEY_HINT}", _seconds_to_midnight())
    if row is not None and row.daily_limit:
        if level == 'project':
            used = _count(project_id=row.project_id, source=LlmUsage.PROJECT, profile=profile)
        else:
            used = _count(workspace_id=workspace_id, source=LlmUsage.WORKSPACE, profile=profile)
        if used > row.daily_limit:
            _unbump(user.id, workspace_id, source, project_id, profile)
            raise LimitReached(f"This {'project' if level == 'project' else 'workspace'}'s daily AI limit is used up.",
                               _seconds_to_midnight())
    return usage_id


def metered(job):
    """While this context lasts, the tokens of every model call are added to the row `job` was counted in, call by call, so
    a job that fails or is cancelled halfway has still counted what it used."""
    usage_id = job.params.get('usageId')
    if not usage_id:  # queued by a release that did not record it
        return nullcontext()

    def add(input_tokens, output_tokens):
        try:
            LlmUsage.objects.filter(pk=usage_id).update(input_tokens=F('input_tokens') + input_tokens,
                                                        output_tokens=F('output_tokens') + output_tokens)
        except DatabaseError:  # the answer matters more than the count
            log.exception('could not record the tokens of job %s', job.pk)
    return llm.metered(add)


def _window(rows):
    def total(rows):
        s = rows.aggregate(n=Sum('count'), i=Sum('input_tokens'), o=Sum('output_tokens'))
        return s['n'] or 0, {'input': int(s['i'] or 0), 'output': int(s['o'] or 0)}
    now, now_tokens = total(rows.filter(day=today()))
    month, month_tokens = total(rows.filter(day__gte=today() - timedelta(days=29)))
    return {'today': now, 'last30Days': month, 'tokens': {'today': now_tokens, 'last30Days': month_tokens}}


def workspace_usage(workspace_id, profile=None):
    """Jobs paid by the workspace's settings: {today, last30Days, tokens: {today, last30Days: {input, output}}} (the 30
    days include today). `profile` narrows it to one
    setting; rows from before profiles were recorded (blank) count as the AI model's."""
    rows = LlmUsage.objects.filter(workspace_id=workspace_id, source=LlmUsage.WORKSPACE)
    if profile == 'llm':
        rows = rows.filter(profile__in=['llm', ''])
    elif profile:
        rows = rows.filter(profile=profile)
    return _window(rows)


def project_usage(project_id, profile=None):
    """Jobs paid by a project's own settings, like workspace_usage()."""
    rows = LlmUsage.objects.filter(project_id=project_id, source=LlmUsage.PROJECT)
    return _window(rows.filter(profile=profile) if profile else rows)
