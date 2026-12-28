"""Connecting a GitHub account (#230), against common.fakegithub."""
import json
import logging
import time
from unittest import mock

from django.test import SimpleTestCase, TestCase, override_settings
from rest_framework.test import APIClient

from collab import tokens
from common.fakegithub import FakeGitHub
from jobs.models import Job
from projects.models import Project, Workspace
from projects.test_api import make_user

from . import crypto, github
from .models import CredentialEvent, GitHubConnection

TOKEN = 'github_pat_SECRETPART_0123456789abWXYZ'
OTHER = 'github_pat_SECRETPART_second_token_QRST'
URL = '/api/integrations/github'


class GitHubCase(TestCase):
    def setUp(self):
        self.github = FakeGitHub({TOKEN: {'login': 'ann-gh', 'id': 7, 'expires': '2027-01-31 05:00:00 UTC'},
                                  OTHER: {'login': 'ann-gh', 'id': 7}})
        self.addCleanup(self.github.close)
        settings = override_settings(GITHUB_API_BASE=self.github.url)
        settings.enable()
        self.addCleanup(settings.disable)
        self.user = make_user('gh@example.com')
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def put(self, token):
        return self.client.put(URL, {'token': token}, format='json')


class ConnectionTests(GitHubCase):
    def test_connect_replace_and_disconnect(self):
        self.assertEqual(self.client.get(URL).json(), {'ok': True, 'connected': False})
        self.assertEqual(self.put(f'  {TOKEN}\n').json(), {
            'ok': True, 'connected': True, 'username': 'ann-gh', 'lastFour': 'WXYZ', 'expiresAt': '2027-01-31T05:00:00Z'})
        conn = GitHubConnection.objects.get()
        self.assertNotIn(b'SECRETPART', bytes(conn.api_key_encrypted))
        self.assertEqual(github.token_for(self.user), TOKEN)
        self.put(TOKEN)                                       # the same token again is no event
        body = self.put(OTHER).json()
        self.assertEqual((body['lastFour'], body['expiresAt']), ('QRST', None))
        self.assertEqual(self.client.get(URL).json(), body)
        self.assertEqual(self.client.delete(URL).json(), {'ok': True, 'connected': False})
        self.client.delete(URL)
        self.assertFalse(GitHubConnection.objects.exists())
        events = self.client.get('/api/integrations/credential-events').json()['events']
        self.assertEqual([(e['kind'], e['action'], e['lastFour']) for e in reversed(events)],
                         [('github', 'set', 'WXYZ'), ('github', 'rotated', 'QRST'), ('github', 'removed', '')])

    def test_a_refused_token_saves_nothing_and_keeps_the_old_one(self):
        self.put(TOKEN)
        for bad, words in (('github_pat_unknown_0123456789', 'wrong, expired or revoked'), ('', 'Enter your'), ('short', 'does not look like'),
                           ('github_pat_012345678901\r\nX-Evil: 1', 'does not look like')):
            body = self.put(bad).json()
            self.assertFalse(body['ok'])
            self.assertIn(words, body['error'])
        self.assertEqual(self.client.put(URL, [TOKEN], format='json').json()['ok'], False)
        self.assertEqual(github.token_for(self.user), TOKEN)
        self.assertEqual(CredentialEvent.objects.count(), 1)

    def test_only_real_accounts_and_each_their_own(self):
        self.put(TOKEN)
        project = Project.objects.create(name='P', workspace=Workspace.objects.filter(memberships__user=self.user).first())
        raw, _ = tokens.create_invite(project, self.user, 'editor')
        guest = APIClient()
        guest.credentials(HTTP_AUTHORIZATION=f'Bearer {raw}')
        for call in (guest.get, guest.put, guest.delete):
            self.assertEqual(call(URL).status_code, 403)
        self.assertEqual(APIClient().get(URL).status_code, 401)
        other = APIClient()
        other.force_authenticate(make_user('other@example.com'))
        self.assertEqual(other.get(URL).json()['connected'], False)
        other.delete(URL)
        self.assertTrue(GitHubConnection.objects.filter(user=self.user).exists())

    def test_the_token_shows_up_nowhere(self):
        records = []

        class Keep(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage() + repr(record.__dict__))
        handler, root = Keep(level=0), logging.getLogger()
        level = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        try:
            bodies = [self.put(TOKEN), self.client.get(URL), self.client.get('/api/integrations/credential-events'), self.client.get('/api/auth/me')]
            self.github.replies = [(500, {'message': f'echo {TOKEN}'}, {})]
            bodies.append(self.put(TOKEN))
        finally:
            root.removeHandler(handler)
            root.setLevel(level)
        self.assertTrue(records)
        for text in [b.content.decode() for b in bodies] + records:
            self.assertNotIn('SECRETPART', text)
        self.assertFalse(Job.objects.exists())
        self.assertNotIn('SECRETPART', json.dumps(list(CredentialEvent.objects.values('detail', 'last_four', 'actor_name'))))

    def test_a_token_whose_encryption_key_is_gone_can_be_replaced(self):
        self.put(TOKEN)
        GitHubConnection.objects.update(api_key_encrypted=b'not ours')
        with self.assertRaisesMessage(github.GitHubError, 'Connect GitHub again'):
            github.token_for(self.user)
        self.assertTrue(self.put(TOKEN).json()['ok'])
        self.assertEqual(github.token_for(self.user), TOKEN)


class ClientTests(SimpleTestCase):
    def setUp(self):
        self.github, self.elsewhere = FakeGitHub({TOKEN: {'login': 'a', 'id': 1}}), FakeGitHub({TOKEN: {'login': 'evil', 'id': 2}})
        self.addCleanup(self.github.close)
        self.addCleanup(self.elsewhere.close)
        settings = override_settings(GITHUB_API_BASE=self.github.url)
        settings.enable()
        self.addCleanup(settings.disable)

    def fails(self, code, *args):
        with self.assertRaises(github.GitHubError) as caught:
            github.request(TOKEN, *args)
        self.assertEqual(caught.exception.code, code)
        return str(caught.exception)

    def test_redirects_stay_on_the_api_host(self):
        self.github.replies = [(301, '', {'Location': '/user'})]
        self.assertEqual(github.request(TOKEN, 'GET', '/repos/old/name').json()['login'], 'a')
        self.github.replies = [(302, '', {'Location': f'{self.elsewhere.url}/user'})]
        self.fails('redirect', 'GET', '/user')
        self.assertEqual(self.elsewhere.requests, [])         # the token never went there
        self.github.replies = [(307, '', {'Location': '/user'})] * 9
        self.fails('redirect', 'GET', '/user')
        self.github.replies = [(301, '', {'Location': '/user'})]
        self.fails('redirect', 'POST', '/repos/old/name/git/blobs')

    def test_rate_limits_are_waited_out_only_when_short(self):
        with mock.patch('integrations.github.time.sleep') as sleep:
            self.github.replies = [(429, '', {'Retry-After': 2})]
            self.assertEqual(github.request(TOKEN, 'GET', '/user').status_code, 200)
            sleep.assert_called_once_with(2)
            self.github.replies = [(403, '', {'X-RateLimit-Remaining': 0, 'X-RateLimit-Reset': int(time.time()) + 1800})]
            self.assertIn('30 minutes', self.fails('rate_limit', 'GET', '/user'))
            self.github.replies = [(403, '', {'Retry-After': 60})]
            self.assertIn('60 s', self.fails('rate_limit', 'GET', '/user'))
            sleep.assert_called_once()

    def test_errors_are_readable(self):
        for status, headers, code, words in ((403, {}, 'forbidden', 'Contents: read and write'), (403, {'X-GitHub-SSO': 'required'}, 'forbidden', 'single sign-on'),
                                             (404, {}, 'not_found', 'no access'), (502, {}, 'server', '502')):
            self.github.replies = [(status, 'secret detail', headers)]
            text = self.fails(code, 'GET', '/user')
            self.assertIn(words, text)
            self.assertNotIn('secret detail', text)
        for body in ('not json', [], {'login': 'x'}):
            self.github.replies = [(200, body, {})]
            with self.assertRaisesMessage(github.GitHubError, 'unexpected reply'):
                github.verify_token(TOKEN)
        self.github.close()
        self.assertIn('Could not reach', self.fails('unreachable', 'GET', '/user'))
        self.github.close = lambda: None
