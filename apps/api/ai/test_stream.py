"""The model's text while an in-place edit runs (#130)."""
import json
import threading
import time
import uuid

from django.test import SimpleTestCase, override_settings

from common.testing import FakeLLM, stream_reply
from jobs import cancel, partial
from jobs.models import Job
from projects import files
from projects.models import Project

from . import llm, stream
from .tests import AiBase

CTX = {'activeFile': 'main.tex', 'cursor': {'line': 1, 'col': 1}}


def call_delta(arguments, index=0, **head):
    """A piece of a tool call; the first one names it."""
    function = {'arguments': arguments, **({'name': head.pop('name')} if 'name' in head else {})}
    return {'tool_calls': [{**({} if index is None else {'index': index}), **head, 'function': function}]}


@override_settings(LLM_ALLOW_PRIVATE_ENDPOINTS=True)
class StreamTests(SimpleTestCase):
    def chat(self, *replies, on_text=lambda text: None):
        fake = FakeLLM(replies)
        self.addCleanup(fake.close)
        return llm.chat_raw([], {'endpoint': fake.url, 'apiKey': 'k'}, on_text=on_text), fake

    def test_the_pieces_make_the_message_an_unstreamed_answer_would_have(self):
        args = json.dumps({'path': 'a.tex', 'old_text': 'x', 'new_text': 'line\u2028end "é"'}, ensure_ascii=False)
        res, fake = self.chat(stream_reply([
            {'role': 'assistant', 'content': 'Let me '}, {'content': 'look.'},
            call_delta('', id='c1', type='function', name='replace_text', extra={'signature': 's'}),
            call_delta(args[:20]), call_delta(args[20:]),
            call_delta('{}', index=1, id='c2', name='get_compile_log'),
            {'choices': [], 'usage': {'total_tokens': 3}}]))
        self.assertIs(fake.requests[0]['body']['stream'], True)
        self.assertEqual(res, {'ok': True, 'message': {'role': 'assistant', 'content': 'Let me look.', 'tool_calls': [
            {'id': 'c1', 'type': 'function', 'extra': {'signature': 's'}, 'function': {'name': 'replace_text', 'arguments': args}},
            {'id': 'c2', 'type': 'function', 'function': {'name': 'get_compile_log', 'arguments': '{}'}}]}})

    def test_tool_calls_without_an_index(self):
        res, _ = self.chat(stream_reply([call_delta('{"a"', None, id='c1', name='x'), call_delta(':1}', None),
                                         call_delta('{}', None, id='c2', name='y')]))
        self.assertEqual([(c['id'], c['function']) for c in res['message']['tool_calls']],
                         [('c1', {'name': 'x', 'arguments': '{"a":1}'}), ('c2', {'name': 'y', 'arguments': '{}'})])

    def test_failures(self):
        self.assertEqual(self.chat(stream_reply([{'content': 'Half'}], finish=False))[0],
                         {'ok': False, 'error': "The AI provider's answer was cut off."})
        self.assertEqual(self.chat(stream_reply([{'content': 'a'}, {'error': {'message': 'Overloaded'}}]))[0]['error'], 'Overloaded')
        self.assertEqual(self.chat(stream_reply([{'choices': ['what']}]))[0]['error'], 'Response JSON parse failed.')
        self.assertEqual(self.chat((401, 'bad key'))[0]['error'], 'bad key')

    def test_providers_that_do_not_stream(self):
        self.assertEqual(self.chat({'content': 'whole'})[0]['message']['content'], 'whole')  # ignores the wish
        res, fake = self.chat((400, '{"error": "stream is not supported"}'), {'content': 'whole'})  # refuses it
        self.assertEqual(res['message']['content'], 'whole')
        self.assertNotIn('stream', fake.requests[1]['body'])

    def test_token_counts_of_a_streamed_answer(self):
        seen = []
        with llm.metered(lambda *used: seen.append(used)):
            _, fake = self.chat(stream_reply([{'content': 'a'}, {'choices': [], 'usage': {'prompt_tokens': 9, 'completion_tokens': 4}}]))
            self.assertEqual(fake.requests[0]['body']['stream_options'], {'include_usage': True})
            self.chat(stream_reply([  # a provider that repeats the running count: only the last holds
                {'choices': [{'delta': {'content': 'a'}}], 'usage': {'prompt_tokens': 5, 'completion_tokens': 1}},
                {'choices': [{'delta': {'content': 'b'}}], 'usage': {'prompt_tokens': 5, 'completion_tokens': 2}}]))
            self.chat(stream_reply([{'content': 'a'}]))  # none at all
        self.assertEqual(seen, [(9, 4), (5, 2)])

    def test_a_provider_that_does_not_know_the_option_still_streams(self):
        res, fake = self.chat((400, '{"error": "unknown field: stream_options"}'), stream_reply([{'content': 'streamed'}]))
        self.assertEqual(res['message']['content'], 'streamed')
        self.assertIs(fake.requests[1]['body']['stream'], True)
        self.assertNotIn('stream_options', fake.requests[1]['body'])

    def test_document_text_in_unfinished_arguments(self):
        full = json.dumps({'path': 'a.tex', 'old_text': 'say "new_text": "no"', 'new_text': '\\section{É}\n"q"'})
        self.assertEqual(stream.written(full), '\\section{É}\n"q"')
        for end in range(len(full)):  # never fails, and only ever grows towards the whole text
            self.assertTrue('\\section{É}\n"q"'.startswith(stream.written(full[:end])), full[:end])
        self.assertEqual(stream.written('{"content": "ok \\section{x}"}'), 'ok ')  # a backslash the model forgot to double
        self.assertEqual(stream.written('{"path": "a.tex"}'), '')


class PartialTextTests(AiBase):
    def edit(self, *replies, **extra):
        pid = self.new_project()
        files.write_text(Project.objects.get(pk=pid), 'main.tex', 'x\n')
        self.job_id = str(uuid.uuid4())
        return self.c.post('/api/agent/run', {'projectId': pid, 'prompt': 'x', 'jobId': self.job_id, 'editContext': CTX,
                                              'llmConfig': self.cfg(self.fake(*replies)), **extra}, format='json').data

    def wait_for(self, text):
        for _ in range(100):
            if partial.get(self.job_id) == text:
                return True
            time.sleep(0.1)
        return False

    def test_the_text_so_far_is_there_while_the_job_runs_and_gone_afterwards(self):
        seen = []
        args = json.dumps({'path': 'main.tex', 'old_text': 'x', 'new_text': 'A new\nparagraph.'})
        half = args.index('graph')
        res = self.edit(
            stream_reply([{'content': 'Working.'}, call_delta(args[:half], id='c1', name='replace_text'), call_delta(args[half:])],
                         pause=lambda n: seen.append(self.wait_for(['Working.', 'Working.\n\nA new\npara', 'Working.\n\nA new\nparagraph.'][n - 1]))),
            {'content': 'Done.'})
        self.assertEqual(seen, [True] * 3)
        self.assertEqual((res['ok'], res['reply'], res['patches'][0]['content']), (True, 'Done.', 'A new\nparagraph.\n'))
        self.assertEqual(partial.get(self.job_id), '')
        job = self.c.get(f'/api/jobs/{self.job_id}').data
        self.assertNotIn('partialText', job)
        self.assertEqual(job['progressLog'], ['Thinking…', 'Replace text', 'Thinking again…'])

    def test_the_job_endpoint_returns_it_only_while_running(self):
        job = Job.objects.create(type=Job.AGENT, user=self.user, status=Job.RUNNING)
        self.addCleanup(partial.clear, job.pk)
        self.assertEqual(self.c.get(f'/api/jobs/{job.pk}').data['partialText'], '')
        partial.put(job.pk, 'x' * 5000 + 'end\ud83d')  # half of an emoji
        text = self.c.get(f'/api/jobs/{job.pk}').json()['partialText']
        self.assertTrue(text.endswith('xend'))
        self.assertLessEqual(len(text), partial.MAX_CHARS)
        Job.objects.filter(pk=job.pk).update(status=Job.FAILED)
        self.assertNotIn('partialText', self.c.get(f'/api/jobs/{job.pk}').data)

    def test_cancelling_in_the_middle_of_a_streamed_answer_drops_it(self):
        seen, hung_up = {}, threading.Event()

        def hang(n):
            seen['text'] = self.wait_for('Half an')
            cancel.request(self.user.id, self.job_id)
            started = time.monotonic()
            seen['dropped'] = self.handler_closed()
            seen['after'] = time.monotonic() - started
            hung_up.set()

        def reply(handler):
            handler.connection.settimeout(20)
            self.handler_closed = lambda: handler.connection.recv(1) == b''
            stream_reply([{'content': 'Half an'}], pause=hang, finish=False)(handler)

        self.assertEqual(self.edit(reply), {'ok': False, 'error': 'Cancelled.', 'cancelled': True})
        self.assertTrue(hung_up.wait(10))  # the answer may be here before that thread has noticed
        self.assertTrue(seen['text'] and seen['dropped'])
        self.assertLess(seen['after'], 5)
        self.assertEqual(partial.get(self.job_id), '')

    def test_other_requests_are_not_streamed(self):
        pid = self.new_project()
        for body in ({'mode': 'tools', 'projectId': pid}, {'interaction': 'chat'}):
            fake = self.fake({'content': 'ok'})
            self.c.post('/api/agent/run', {'prompt': 'x', 'llmConfig': self.cfg(fake), **body}, format='json')
            self.assertNotIn('stream', fake.requests[0]['body'])
