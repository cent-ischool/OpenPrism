"""Viewing the app as someone else (v0.2.0, #119-#123, #125): who may, that it is read-only and hides credentials, that it
ends, and that it is logged. The URL list test is the important one: it walks every route the project has."""
import datetime
import re
import uuid
from unittest.mock import patch

from django.core import mail as outbox
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.urls import URLPattern, URLResolver, get_resolver, resolve
from django.utils import timezone
from rest_framework.authentication import BaseAuthentication
from rest_framework.test import APIClient
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.tokens import AccessToken

from accounts import viewas
from accounts.models import User, ViewAsSession
from accounts.test_admin import PASSWORD
from collab.consumers import Reject, authorize
from comments.models import CommentThread
from common import urltokens
from integrations.models import AiProfile, ZoteroConnection
from projects.models import Membership, Project, ProjectFile, Workspace

UUID = '11111111-1111-4111-8111-111111111111'


def api_routes(patterns=None, prefix=''):
    """(route, callback) of every pattern below /api/."""
    for p in get_resolver().url_patterns if patterns is None else patterns:
        route = prefix + str(p.pattern)
        if isinstance(p, URLResolver):
            if not route.startswith('admin/'):
                yield from api_routes(p.url_patterns, route)
        elif isinstance(p, URLPattern) and route.startswith('api/'):
            yield route, p.callback


def path_of(route):
    return '/' + re.sub(r'<(\w+):\w+>', lambda m: UUID if m[1] == 'uuid' else 'x', route)


class ViewAsCase(TestCase):
    def setUp(self):
        cache.clear()
        self.root = User.objects.create_superuser('root@example.com', PASSWORD)
        self.ann = User.objects.create_user('ann@example.com', PASSWORD, name='Ann')
        self.ws = Workspace.objects.create(name='Lab')
        self.member = Membership.objects.create(workspace=self.ws, user=self.ann, role=Membership.OWNER)
        self.project = Project.objects.create(workspace=self.ws, name='Paper', created_by=self.ann)
        ProjectFile.objects.create(project=self.project, path='main.tex', content='hello', size=5)

    def view(self, target=None, actor=None):
        """An API client viewing as `target`."""
        code, self.session = viewas.start(actor or self.root, target or self.ann, 'ticket 12')
        res = APIClient().post('/api/admin/impersonate', {'code': code}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        self.access = res.data['access']
        self.exchange = res
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f'Bearer {self.access}')
        return client

    def as_user(self, user):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f'Bearer {AccessToken.for_user(user)}')
        return client


class StartTests(ViewAsCase):
    def admin(self, user):
        client = Client()
        client.force_login(user)
        return client

    def url(self, target):
        return f'/admin/accounts/user/{target.pk}/view-as/'

    def test_from_the_admin_page_to_the_app_as_that_person(self):
        browser = self.admin(self.root)
        self.assertContains(browser.get(f'/admin/accounts/user/{self.ann.pk}/change/'), 'View as this person')
        res = browser.post(self.url(self.ann), {'reason': 'cannot open a project'})
        self.assertEqual(res.status_code, 302)
        path, code = res['Location'].split('#')
        self.assertEqual((path, res['Cache-Control']), ('/view-as', res['Cache-Control']))
        self.assertIn('no-store', res['Cache-Control'])
        out = APIClient().post('/api/admin/impersonate', {'code': code}, format='json')
        self.assertEqual(out.status_code, 200)
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {out.data['access']}")
        me = client.get('/api/auth/me').data['user']
        self.assertEqual((me['email'], me['viewAs']['actor'], me['isSuperuser']), ('ann@example.com', 'root@example.com', False))
        self.assertIsNone(self.as_user(self.ann).get('/api/auth/me').data['user']['viewAs'])

    def test_a_reason_is_required(self):
        browser = self.admin(self.root)
        for reason in ('', '   \n'):
            self.assertContains(browser.post(self.url(self.ann), {'reason': reason}), 'This field is required')
            with self.assertRaises(viewas.ViewAsError):
                viewas.start(self.root, self.ann, reason)
        self.assertEqual(ViewAsSession.objects.count(), 0)

    def test_only_superadmins_may_start(self):
        staff = User.objects.create_user('staff@example.com', PASSWORD, is_staff=True)
        for user in (staff, self.ann):
            self.assertEqual(self.admin(user).post(self.url(self.ann), {'reason': 'x'}).status_code, 302)  # to the login form
            with self.assertRaises(viewas.ViewAsError):
                viewas.start(user, self.ann, 'x')
        self.assertEqual(ViewAsSession.objects.count(), 0)

    @override_settings(SUPERADMIN_REQUIRE_MFA=True)
    def test_a_superadmin_without_the_required_second_factor_may_not(self):
        with self.assertRaises(viewas.ViewAsError):
            viewas.start(self.root, self.ann, 'x')

    def test_never_a_superadmin_a_staff_account_or_an_inactive_one(self):
        other = User.objects.create_superuser('other@example.com', PASSWORD)
        staff = User.objects.create_user('staff@example.com', PASSWORD, is_staff=True)
        gone = User.objects.create_user('gone@example.com', PASSWORD, is_active=False)
        browser = self.admin(self.root)
        for target in (self.root, other, staff, gone):
            self.assertNotContains(browser.get(f'/admin/accounts/user/{target.pk}/change/'), 'View as this person')
            self.assertEqual(browser.post(self.url(target), {'reason': 'x'}).status_code, 200)  # the refusal, no redirect
            with self.assertRaises(viewas.ViewAsError):
                viewas.start(self.root, target, 'x')
        self.assertEqual(ViewAsSession.objects.count(), 0)

    def test_the_code_works_once_and_not_after_a_minute(self):
        code, _ = viewas.start(self.root, self.ann, 'x')
        self.assertIsNone(cache.get('view-as:' + code))   # only its hash is kept
        self.assertIsNotNone(viewas.redeem(code))
        self.assertIsNone(viewas.redeem(code))
        with patch.object(viewas, 'CODE_SECONDS', 0):
            late, _ = viewas.start(self.root, self.ann, 'x')
        for junk in (late, '', None, 'x' * 500):
            self.assertEqual(APIClient().post('/api/admin/impersonate', {'code': junk}, format='json').status_code, 403)

    def test_a_code_is_void_once_either_account_no_longer_qualifies(self):
        code, _ = viewas.start(self.root, self.ann, 'x')
        User.objects.filter(pk=self.ann.pk).update(is_staff=True)
        self.assertIsNone(viewas.redeem(code))


class EndTests(ViewAsCase):
    def test_no_refresh_token_is_ever_given(self):
        self.view()
        self.assertEqual(set(self.exchange.data), {'ok', 'access', 'expiresIn'})
        self.assertFalse(self.exchange.cookies)
        token = AccessToken(self.access)
        self.assertEqual(token['act'], {'sub': str(self.root.pk)})
        self.assertAlmostEqual(token['exp'] - token['iat'], 30 * 60, delta=2)

    def test_it_ends_by_itself(self):
        client = self.view()
        self.assertEqual(client.get('/api/projects').status_code, 200)
        ViewAsSession.objects.update(expires_at=timezone.now() - datetime.timedelta(seconds=1))
        self.assertEqual(client.get('/api/projects').status_code, 401)

    def test_stop_ends_it_at_once(self):
        client = self.view()
        self.assertEqual(client.delete('/api/admin/impersonate').status_code, 200)
        self.assertEqual(client.get('/api/projects').status_code, 401)
        self.assertIsNotNone(ViewAsSession.objects.get().ended_at)
        self.assertEqual(self.as_user(self.ann).delete('/api/admin/impersonate').status_code, 400)

    @override_settings(REQUIRE_EMAIL_VERIFICATION=True)
    def test_an_unverified_account_can_be_viewed_and_left(self):
        client = self.view()
        self.assertTrue(client.get('/api/auth/me').data['user']['verificationRequired'])
        self.assertEqual(client.delete('/api/admin/impersonate').status_code, 200)

    def test_it_ends_when_the_superadmin_is_demoted_or_the_person_promoted(self):
        for who, change in ((self.root, {'is_superuser': False}), (self.root, {'is_active': False}),
                            (self.ann, {'is_superuser': True}), (self.ann, {'is_staff': True})):
            client = self.view()
            User.objects.filter(pk=who.pk).update(**change)
            self.assertEqual(client.get('/api/projects').status_code, 401, change)
            User.objects.filter(pk=who.pk).update(**{k: not v for k, v in change.items()})

    def test_a_token_that_only_names_an_actor_opens_nothing(self):
        token = AccessToken.for_user(self.ann)
        token['act'] = {'sub': str(self.root.pk)}
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f'Bearer {token}')
        self.assertEqual(client.get('/api/projects').status_code, 401)


class LimitTests(ViewAsCase):
    # Views that ignore the bearer token altogether (sign-in, links from mails, invite links): what they do does not
    # depend on who is being viewed. A new one must be looked at before it is added here.
    NO_CREDENTIAL = {
        'api/auth/register', 'api/auth/login', 'api/auth/refresh', 'api/auth/logout', 'api/auth/login/mfa',
        'api/auth/verify-email', 'api/auth/email/confirm', 'api/auth/passkeys/login/options', 'api/auth/passkeys/login',
        'api/auth/social/<str:name>/start', 'api/auth/social/<str:name>/callback', 'api/auth/password/forgot',
        'api/auth/password/reset', 'api/auth/e2e/superuser', 'api/collab/resolve',
    }

    # Plain public pages that answer any method and change nothing.
    PUBLIC = {'api/health', 'api/config', 'api/status'}

    def test_every_route_refuses_every_change(self):
        client = self.view()
        before = self.counts()
        checked = 0
        for route, _ in api_routes():
            if route in self.NO_CREDENTIAL | self.PUBLIC:
                continue
            for method in ('POST', 'PUT', 'PATCH', 'DELETE'):
                if (method, route) in viewas.WRITABLE or (method, route) == ('POST', 'api/admin/impersonate'):
                    continue
                res = client.generic(method, path_of(route), '{}', content_type='application/json')
                self.assertEqual(res.status_code, 403, f'{method} {route} -> {res.status_code}')
                self.assertEqual(res.json()['error'], viewas.REFUSED, f'{method} {route}')
                checked += 1
        self.assertGreater(checked, 300)
        self.assertEqual(self.counts(), before)

    def counts(self):
        return [m.objects.count() for m in (User, Workspace, Membership, Project, ProjectFile, CommentThread, AiProfile)]

    def test_only_the_listed_routes_can_be_read(self):
        client = self.view()
        for route, _ in api_routes():
            if route in self.NO_CREDENTIAL:
                continue
            res = client.get(path_of(route))
            if route in viewas.READABLE:
                self.assertNotEqual(res.status_code, 403, route)
            else:
                self.assertEqual((res.status_code, res.json()['error']), (403, viewas.HIDDEN), route)

    def test_the_lists_name_real_routes(self):
        routes = {r for r, _ in api_routes()}
        self.assertEqual((viewas.READABLE | {r for _, r in viewas.WRITABLE} | self.NO_CREDENTIAL) - routes, set())

    def test_the_views_that_ignore_the_token_are_the_known_ones(self):
        found = set()
        for route, callback in api_routes():
            view = getattr(callback, 'cls', None) or getattr(callback, 'view_class', None)
            if view is not None and view.authentication_classes == []:
                found.add(route)
        self.assertLessEqual(found, self.NO_CREDENTIAL)

    def test_no_view_uses_an_authentication_that_skips_the_limits(self):
        from collab.auth import InviteAuthentication
        for route, callback in api_routes():
            view = getattr(callback, 'cls', None)
            for cls in getattr(view, 'authentication_classes', []):
                self.assertTrue(issubclass(cls, BaseAuthentication))
                self.assertTrue(issubclass(cls, (viewas.Authentication, InviteAuthentication)), f'{route}: {cls}')
                self.assertIsNot(cls, JWTAuthentication)

    def test_key_details_are_hidden_even_from_an_owners_view(self):
        AiProfile.objects.create(workspace=self.ws, profile='llm', model='m1', endpoint='https://llm.example', api_key_encrypted=b'x', last_four='L4ZZ')
        AiProfile.objects.create(project=self.project, profile='search', api_key_encrypted=b'x', last_four='P4ZZ')
        ZoteroConnection.objects.create(user=self.ann, zotero_user_id=1, api_key_encrypted=b'x', last_four='Z4ZZ')
        client, own = self.view(), self.as_user(self.ann)
        for url, secret in ((f'/api/workspaces/{self.ws.pk}/ai', 'L4ZZ'), (f'/api/workspaces/{self.ws.pk}/llm', 'L4ZZ'),
                            (f'/api/projects/{self.project.pk}/ai', 'P4ZZ')):
            self.assertIn(secret, own.get(url).content.decode())      # the owner sees it
            res = client.get(url)
            self.assertEqual(res.status_code, 200)
            self.assertNotIn(secret, res.content.decode())
            self.assertFalse(res.json()['canManage'])
        self.assertEqual(client.get('/api/integrations/zotero').status_code, 403)


class RoleTests(ViewAsCase):
    def test_each_role_sees_exactly_what_the_person_sees(self):
        pid = self.project.pk
        urls = ['/api/workspaces', '/api/projects', f'/api/projects/{pid}/tree', f'/api/projects/{pid}/file?path=main.tex',
                f'/api/projects/{pid}/comments', f'/api/projects/{pid}/versions', f'/api/projects/{pid}/collab/invites',
                f'/api/workspaces/{self.ws.pk}/storage']
        expected = {Membership.OWNER: (True, True), Membership.EDITOR: (True, True), 'commenter': (False, True), Membership.VIEWER: (False, False)}
        for role, (can_write, can_comment) in expected.items():
            Membership.objects.filter(pk=self.member.pk).update(role=role)
            client, own = self.view(), self.as_user(self.ann)
            for url in urls:
                a, b = client.get(url), own.get(url)
                self.assertEqual((a.status_code, a.json()), (b.status_code, b.json()), f'{role} {url}')
            self.assertEqual(client.get(urls[2]).json()['canWrite'], can_write, role)
            self.assertEqual(client.get(urls[4]).json()['canComment'], can_comment, role)

    def test_other_peoples_projects_stay_hidden(self):
        other = Project.objects.create(workspace=Workspace.objects.create(name='Other'), name='Secret')
        self.assertEqual(self.view().get(f'/api/projects/{other.pk}/tree').status_code, 404)

    def test_losing_membership_while_viewed_takes_effect(self):
        client = self.view()
        self.member.delete()
        self.assertEqual(client.get(f'/api/projects/{self.project.pk}/tree').status_code, 404)


class UrlTokenTests(ViewAsCase):
    def setUp(self):
        super().setUp()
        self.viewer = self.view()
        res = self.viewer.post('/api/url-token', {'scope': 'project', 'projectId': str(self.project.pk)}, format='json')
        self.assertEqual(res.status_code, 200)
        self.token = res.data['token']

    def test_it_reads_the_project_only_while_viewing_lasts(self):
        url = f'/api/projects/{self.project.pk}/export?check=1&token={self.token}'
        self.assertEqual(APIClient().get(url).status_code, 200)
        viewas.stop(self.session)
        self.assertEqual(APIClient().get(url).status_code, 401)

    def test_no_import_token_and_no_import(self):
        self.assertEqual(self.viewer.post('/api/url-token', {'scope': 'import'}, format='json').status_code, 403)
        self.ann.view_as = self.session
        token, _ = urltokens.mint(self.ann, urltokens.IMPORT)
        self.assertEqual(APIClient().get(f'/api/projects/import-arxiv-sse?arxivIdOrUrl=2301.00001&token={token}').status_code, 403)

    def test_a_live_editing_room_is_refused(self):
        join = authorize.func.__wrapped__   # the function itself: its thread pool does not see this test's transaction
        own, _ = urltokens.mint(User.objects.get(pk=self.ann.pk), urltokens.PROJECT, self.project.pk)
        self.assertTrue(join(own, str(self.project.pk), 'main.tex')[2])
        with self.assertRaisesMessage(Reject, 'viewing as someone else'):
            join(self.token, str(self.project.pk), 'main.tex')


class LogTests(ViewAsCase):
    def test_who_whom_why_and_how_long_are_kept_and_shown_read_only(self):
        client = self.view()
        client.delete('/api/admin/impersonate')
        ViewAsSession.objects.update(ended_at=self.session.created_at + datetime.timedelta(seconds=125),
                                     started_at=self.session.created_at, expires_at=self.session.created_at + datetime.timedelta(minutes=30))
        browser = Client()
        browser.force_login(self.root)
        page = browser.get('/admin/accounts/viewassession/')
        for text in ('root@example.com', 'ann@example.com', 'ticket 12', 'Stopped', '2 min 5 s'):
            self.assertContains(page, text)
        self.assertEqual(browser.get('/admin/accounts/viewassession/add/').status_code, 403)
        self.assertEqual(browser.post(f'/admin/accounts/viewassession/{self.session.pk}/delete/').status_code, 403)

    def test_the_log_outlives_both_accounts(self):
        self.view()
        User.objects.filter(pk__in=[self.root.pk, self.ann.pk]).delete()
        row = ViewAsSession.objects.get()
        self.assertEqual((row.actor_email, row.target_email, row.actor, row.target), ('root@example.com', 'ann@example.com', None, None))

    def test_the_person_is_told_by_mail_when_it_starts(self):
        with self.captureOnCommitCallbacks(execute=True):
            code, _ = viewas.start(self.root, self.ann, 'ticket <12> & more')
        self.assertEqual(len(outbox.outbox), 0)          # nothing was opened yet
        with self.captureOnCommitCallbacks(execute=True):
            viewas.redeem(code)
        message, = outbox.outbox
        self.assertEqual(message.to, ['ann@example.com'])
        self.assertIn('root@example.com', message.body)
        self.assertIn('ticket <12> & more', message.body)
        self.assertNotIn('<12>', message.alternatives[0][0])   # escaped in the HTML part
        self.assertNotIn(code, message.body)

    def test_viewing_is_not_a_sign_in_of_the_person(self):
        self.view().get('/api/projects')
        self.assertEqual(self.ann.sign_ins.count(), 0)
