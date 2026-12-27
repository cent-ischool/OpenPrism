import uuid
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.test import SimpleTestCase
from django.utils import timezone
from rest_framework.test import APIClient

from collab import tokens
from projects import files
from projects.models import Membership, Project
from projects.test_api import ApiBase, client_for, make_user

from . import anchor, notify
from .models import Comment, CommentThread

User = get_user_model()

TEXT = 'Intro line.\nThe method is novel.\nThe method is fast.\n'


class AnchorTests(SimpleTestCase):
    def test_unchanged_shifted_repeated_and_gone(self):
        start = TEXT.index('novel')
        prefix, suffix = anchor.context_of(TEXT, start, start + 5)
        self.assertEqual(anchor.locate(TEXT, 'novel', prefix, suffix, start), (start, start + 5))
        shifted = 'NEW FIRST LINE\n' + TEXT
        self.assertEqual(anchor.locate(shifted, 'novel', prefix, suffix, start), (start + 15, start + 20))
        # "The method" appears twice: the context picks the second one even after a shift
        second = TEXT.index('The method is fast')
        p2, s2 = anchor.context_of(TEXT, second, second + 10)
        found = anchor.locate(shifted, 'The method', p2, s2, second)
        self.assertEqual(shifted[found[1]:found[1] + 8], ' is fast')
        self.assertIsNone(anchor.locate(TEXT.replace('novel', 'new'), 'novel', prefix, suffix, start))
        self.assertIsNone(anchor.locate(TEXT, '', '', '', 0))


class CommentBase(ApiBase):
    def setUp(self):
        super().setUp()
        self.pid = self.new_project()
        self.project = Project.objects.get(pk=self.pid)
        files.write_text(self.project, 'main.tex', TEXT)
        self.url = f'/api/projects/{self.pid}/comments'

    def member(self, email, role):
        user = make_user(email)
        Membership.objects.create(workspace=self.project.workspace, user=user, role=role)
        return client_for(user)

    def guest(self, role):
        token, _ = tokens.create_invite(self.project, self.user, role)
        c = APIClient()
        c.credentials(HTTP_AUTHORIZATION=f'Bearer {token}')
        return c

    def create(self, client=None, word='novel', body='Is it really?'):
        start = TEXT.index(word)
        prefix, suffix = anchor.context_of(TEXT, start, start + len(word))
        return (client or self.c).post(self.url, {'path': 'main.tex', 'from': start, 'to': start + len(word), 'quote': word,
                                                  'prefix': prefix, 'suffix': suffix, 'body': body}, format='json')


class CommentApiTests(CommentBase):
    def test_create_list_reply_resolve(self):
        res = self.create()
        self.assertEqual(res.status_code, 201)
        thread = res.data['thread']
        self.assertEqual((thread['quote'], thread['anchor'], thread['orphaned']), ('novel', {'from': TEXT.index('novel'), 'to': TEXT.index('novel') + 5}, False))
        self.assertEqual([c['body'] for c in thread['comments']], ['Is it really?'])
        self.assertTrue(thread['comments'][0]['mine'])
        tid = thread['id']
        commenter = self.member('c@example.com', Membership.COMMENTER)
        reply = commenter.post(f'{self.url}/{tid}/replies', {'body': 'Yes, see section 3.'}, format='json')
        self.assertEqual([c['author'] for c in reply.data['thread']['comments']], ['owner', 'c'])
        self.assertEqual(commenter.patch(f'{self.url}/{tid}', {'resolved': True}, format='json').data['thread']['resolvedBy'], 'c')
        listing = self.c.get(self.url, {'path': 'main.tex'}).data
        self.assertEqual((listing['canComment'], listing['canModerate']), (True, True))
        self.assertTrue(listing['threads'][0]['resolved'])
        self.assertFalse(self.c.patch(f'{self.url}/{tid}', {'resolved': False}, format='json').data['thread']['resolved'])

    def test_commenter_comments_but_cannot_write_files_and_viewer_only_reads(self):
        commenter = self.member('c@example.com', Membership.COMMENTER)
        self.assertEqual(self.create(commenter).status_code, 201)
        self.assertEqual(commenter.put(f'/api/projects/{self.pid}/file', {'path': 'main.tex', 'content': 'x'}, format='json').status_code, 403)
        viewer = self.member('v@example.com', Membership.VIEWER)
        self.assertEqual(len(viewer.get(self.url).data['threads']), 1)
        self.assertFalse(viewer.get(self.url).data['canComment'])
        self.assertEqual(self.create(viewer).status_code, 403)
        tid = CommentThread.objects.get().id
        self.assertEqual(viewer.post(f'{self.url}/{tid}/replies', {'body': 'x'}, format='json').status_code, 403)
        self.assertEqual(viewer.patch(f'{self.url}/{tid}', {'resolved': True}, format='json').status_code, 403)
        self.assertEqual(client_for(make_user('stranger@example.com')).get(self.url).status_code, 404)

    def test_invite_link_guests(self):
        editor, commenter, viewer = self.guest('editor'), self.guest('commenter'), self.guest('viewer')
        self.assertEqual(self.create(editor).status_code, 201)
        res = self.create(commenter, word='fast', body='from a commenter link')
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.data['thread']['comments'][0]['author'], 'Guest')
        self.assertEqual(self.create(viewer).status_code, 403)
        self.assertEqual(len(viewer.get(self.url).data['threads']), 2)
        tid, cid = res.data['thread']['id'], res.data['thread']['comments'][0]['id']
        self.assertEqual(editor.patch(f'{self.url}/{tid}/replies/{cid}', {'body': 'not mine'}, format='json').status_code, 403)
        self.assertEqual(commenter.patch(f'{self.url}/{tid}/replies/{cid}', {'body': 'edited'}, format='json').data['thread']['comments'][0]['body'], 'edited')
        self.assertEqual(commenter.put(f'/api/projects/{self.pid}/file', {'path': 'main.tex', 'content': 'x'}, format='json').status_code, 403)

    def test_edit_and_delete_rules(self):
        tid = self.create().data['thread']['id']
        commenter = self.member('c@example.com', Membership.COMMENTER)
        reply = commenter.post(f'{self.url}/{tid}/replies', {'body': 'mine'}, format='json').data['thread']['comments'][1]
        first = CommentThread.objects.get().comments.first()
        self.assertEqual(commenter.patch(f'{self.url}/{tid}/replies/{first.id}', {'body': 'x'}, format='json').status_code, 403)
        self.assertEqual(commenter.delete(f'{self.url}/{tid}').status_code, 403)       # not their thread
        edited = commenter.patch(f'{self.url}/{tid}/replies/{reply["id"]}', {'body': 'mine, edited'}, format='json').data['thread']
        self.assertTrue(edited['comments'][1]['editedAt'])
        self.assertTrue(self.c.delete(f'{self.url}/{tid}/replies/{reply["id"]}').data['ok'])  # editors moderate
        self.assertIsNone(self.c.delete(f'{self.url}/{tid}/replies/{first.id}').data['thread'])  # last comment: thread goes
        self.assertFalse(CommentThread.objects.exists())

    def test_validation(self):
        start = TEXT.index('novel')
        base = {'path': 'main.tex', 'from': start, 'to': start + 5, 'quote': 'novel', 'body': 'x'}
        for bad in ({**base, 'path': '../x'}, {**base, 'path': 'fig.png'}, {**base, 'quote': ''}, {**base, 'to': start + 3},
                    {**base, 'from': 'a'}, {**base, 'body': ' '}, {**base, 'body': 'x' * 5001}):
            self.assertEqual(self.c.post(self.url, bad, format='json').status_code, 400, bad)

    def test_anchor_follows_edits_and_orphans(self):
        tid = self.create().data['thread']['id']
        files.write_text(self.project, 'main.tex', 'Added at the top.\n' + TEXT)
        thread = self.c.get(self.url).data['threads'][0]
        self.assertEqual(thread['anchor']['from'], TEXT.index('novel') + len('Added at the top.\n'))
        files.write_text(self.project, 'main.tex', TEXT.replace('novel', 'new'))
        thread = self.c.get(self.url).data['threads'][0]
        self.assertTrue(thread['orphaned'])
        self.assertIsNone(thread['anchor'])
        self.assertEqual(thread['id'], tid)

    def test_rename_moves_threads_and_delete_removes_them(self):
        files.write_text(self.project, 'sec/a.tex', TEXT)
        start = TEXT.index('novel')
        self.c.post(self.url, {'path': 'sec/a.tex', 'from': start, 'to': start + 5, 'quote': 'novel', 'body': 'x'}, format='json')
        files.rename(self.project, 'sec', 'chapters')
        self.assertEqual(CommentThread.objects.get().path, 'chapters/a.tex')
        self.assertFalse(self.c.get(self.url).data['threads'][0]['orphaned'])  # same text, new path
        files.delete(self.project, 'chapters/a.tex')
        self.assertFalse(CommentThread.objects.exists())


class NotifyTests(CommentBase):
    """Mentions, the digest and unread counts (#135)."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.user.email_verified_at = timezone.now()
        self.user.save()
        mail.outbox.clear()

    def person(self, email, role=Membership.COMMENTER, name='', verified=True):
        client = self.member(email, role)
        user = User.objects.get(email=email)
        user.name, user.email_verified_at = name, timezone.now() if verified else None
        user.save()
        mail.outbox.clear()
        return client, user

    def reply(self, client, tid, body):
        return client.post(f'{self.url}/{tid}/replies', {'body': body}, format='json').data['thread']

    def to(self):
        return sorted(m.to[0] for m in mail.outbox)

    def later(self, **kw):
        return timezone.now() + timedelta(**kw)

    def test_mentioned_members_are_mailed_once(self):
        ada, ada_user = self.person('ada@example.com', name='Ada Lovelace')
        self.person('adam@example.com', name='Ada')
        self.person('raw@example.com', name='Raw', verified=False)
        res = self.create(body='<b>Look</b> @ada lovelace & @Raw, not x@Ada or @Adam. @owner')  # any case; the longest name
        self.assertEqual(self.to(), ['ada@example.com'])
        message = mail.outbox[0]
        self.assertEqual(message.subject, f'owner mentioned you in {self.project.name}')
        link = f"/editor/{self.pid}?comment={res.data['thread']['id']}"
        for text in ('<b>Look</b> @ada lovelace & @Raw', '"novel"', 'main.tex', link):
            self.assertIn(text, message.body)
        html = message.alternatives[0][0]
        self.assertIn('&lt;b&gt;Look&lt;/b&gt;', html)
        self.assertNotIn('<b>Look', html)
        # editing mails only the people the edit adds
        first = res.data['thread']['comments'][0]['id']
        self.c.patch(f"{self.url}/{res.data['thread']['id']}/replies/{first}", {'body': '@Ada Lovelace @Ada'}, format='json')
        self.assertEqual(self.to(), ['ada@example.com', 'adam@example.com'])

    def test_people_list_and_equal_names(self):
        self.person('one@example.com', name='Sam Lee')
        self.person('two@example.com', name='sam  lee')
        self.assertEqual(self.c.get(self.url).data['people'], ['Sam Lee (one)', 'sam lee (two)'])
        self.create(body='@Sam Lee (two) please')
        self.assertEqual(self.to(), ['two@example.com'])
        viewer, _ = self.person('v@example.com', Membership.VIEWER)
        self.assertEqual(viewer.get(self.url).data['people'], [])

    def test_guests_and_outsiders_cannot_be_used_to_send_mail(self):
        self.person('ada@example.com', name='Ada')
        make_user('out@example.com')
        mail.outbox.clear()
        guest = self.guest('commenter')
        self.assertEqual(self.create(guest, body='@Ada hello').status_code, 201)
        self.assertEqual(guest.get(self.url).data['people'], [])
        self.create(body='@out hello')
        self.assertEqual(self.to(), [])

    def test_mention_mails_are_limited_per_author(self):
        self.person('ada@example.com', name='Ada')
        with mock.patch.object(notify, 'MENTION_MAILS_PER_HOUR', 2):
            for _ in range(4):
                self.create(body='@Ada look')
        self.assertEqual(len(mail.outbox), 2)
        mail.outbox.clear()
        self.assertEqual(notify.send_digests(self.later(minutes=5)), 1)  # the other two come with the digest
        self.assertEqual(mail.outbox[0].subject, '2 new comments on OpenPrism')

    def test_digest_goes_to_participants_once_a_day(self):
        com, _ = self.person('com@example.com', name='Com')
        self.person('idle@example.com')
        tid = self.create(com, body='First?').data['thread']['id']
        self.assertEqual(notify.send_digests(), 0)  # too fresh
        self.assertEqual(notify.send_digests(self.later(minutes=5)), 1)  # the project's creator; not the author, not idle
        self.assertEqual(self.to(), ['owner@example.com'])
        self.assertEqual(mail.outbox[0].subject, '1 new comment on OpenPrism')
        for text in ('First?', 'Com on "novel" (main.tex)', self.project.name, f'/editor/{self.pid}?comment={tid}', '/account'):
            self.assertIn(text, mail.outbox[0].body)
        self.assertNotIn(' more.', mail.outbox[0].body)
        mail.outbox.clear()
        self.assertEqual(notify.send_digests(self.later(hours=1)), 0)
        Comment.objects.filter(thread=tid).update(created_at=self.later(days=-1))
        self.reply(self.c, tid, 'Second!')
        self.assertEqual(notify.send_digests(self.later(hours=2)), 1)  # Com started the thread
        self.assertEqual(self.to(), ['com@example.com'])
        self.assertNotIn('First?', mail.outbox[0].body)
        self.assertEqual(notify.send_digests(self.later(hours=26)), 0)  # nothing new for either

    def test_digest_leaves_out_what_was_read_mailed_or_turned_off(self):
        com, _ = self.person('com@example.com', name='Com')
        soon = self.later(minutes=5)
        thread = self.create(com, body='One').data['thread']
        ids = [thread['comments'][0]['id']]
        self.assertEqual(self.c.post(f'{self.url}/read', {'comments': ids}, format='json').status_code, 200)
        self.assertEqual(notify.send_digests(soon), 0)
        self.reply(com, thread['id'], '@owner Two')
        self.assertEqual(self.to(), ['owner@example.com'])
        self.assertEqual(notify.send_digests(soon), 0)
        self.reply(com, thread['id'], 'Three')
        self.assertEqual(self.c.get('/api/comments/settings').data, {'ok': True, 'digest': True})
        self.assertEqual(self.c.put('/api/comments/settings', {'digest': 'no'}, format='json').status_code, 400)
        self.assertEqual(self.c.put('/api/comments/settings', {'digest': False}, format='json').data['digest'], False)
        self.assertEqual(notify.send_digests(soon), 0)
        self.c.put('/api/comments/settings', {'digest': True}, format='json')
        self.assertEqual(notify.send_digests(soon), 1)

    def test_digest_stops_with_membership_verification_and_trash(self):
        com, user = self.person('com@example.com', name='Com')
        tid = self.create(com, body='One').data['thread']['id']
        self.reply(self.c, tid, 'Two')
        soon = self.later(minutes=5)
        com_only = lambda: notify._digest(user, soon)
        User.objects.filter(pk=user.pk).update(email_verified_at=None)
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        self.assertEqual(notify.send_digests(soon), 0)
        Project.objects.filter(pk=self.pid).update(trashed=True)
        self.assertFalse(com_only())
        Project.objects.filter(pk=self.pid).update(trashed=False)
        Membership.objects.filter(user=user, workspace=self.project.workspace).delete()
        self.assertFalse(com_only())
        self.assertEqual(self.to(), [])

    def test_digest_is_capped(self):
        com, _ = self.person('com@example.com')
        tid = self.create(com, body='One').data['thread']['id']
        for i in range(24):
            self.reply(com, tid, f'Reply {i}.')
        notify.send_digests(self.later(minutes=5))
        self.assertEqual(mail.outbox[0].subject, '25 new comments on OpenPrism')
        self.assertIn('And 5 more.', mail.outbox[0].body)

    def test_unread(self):
        com, _ = self.person('com@example.com')
        thread = self.create(com, body='One').data['thread']
        self.assertFalse(thread['comments'][0]['unread'])  # my own
        unread = lambda c: [x['unread'] for x in c.get(self.url).data['threads'][0]['comments']]
        self.assertEqual((unread(self.c), unread(com), unread(self.guest('viewer'))), ([True], [False], [False]))
        ids = [thread['comments'][0]['id']]
        for _ in range(2):  # again is fine
            self.assertEqual(self.c.post(f'{self.url}/read', {'comments': ids}, format='json').status_code, 200)
        self.assertEqual(unread(self.c), [False])
        self.reply(com, thread['id'], 'Two')
        self.assertEqual(unread(self.c), [False, True])
        outsider = client_for(make_user('out@example.com'))
        self.assertEqual(outsider.post(f'{self.url}/read', {'comments': ids}, format='json').status_code, 404)
        self.assertEqual(self.guest('editor').post(f'{self.url}/read', {'comments': ids}, format='json').status_code, 403)
        for bad in ({}, {'comments': 'x'}, {'comments': 5}, {'comments': [str(uuid.uuid4())] * 1001}):
            self.assertEqual(self.c.post(f'{self.url}/read', bad, format='json').status_code, 400, bad)
        # ids of another project are ignored
        other = self.new_project()
        self.reply(com, thread['id'], 'Three')
        last = self.c.get(self.url).data['threads'][0]['comments'][-1]['id']
        self.c.post(f'/api/projects/{other}/comments/read', {'comments': [last]}, format='json')
        self.assertEqual(unread(self.c), [False, True, True])
