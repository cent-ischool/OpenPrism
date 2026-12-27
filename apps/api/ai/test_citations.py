"""AI edits that cite papers (#131): zotero_search and add_reference. The recorded tasks are in test_edit_tasks.py."""
import json
from unittest import mock

import httpx
from django.test import SimpleTestCase, override_settings

from common.testing import FakeZotero
from integrations import bibliography, bibtex
from integrations.models import ZoteroConnection
from projects import files
from projects.models import Project
from projects.test_api import ApiBase, make_user

from . import agent
from .tests import ATOM, AiBase, tool_call

ZKEY = 'zotero-key-SECRET-9'
ATTENTION = ('@inproceedings{vaswani_attention_2017,\n\ttitle = {Attention {Is} All You Need},\n\tauthor = {Vaswani, Ashish},\n'
             '\tyear = {2017},\n}')
REAL_GET = httpx.get


def arxiv_answers(text=ATOM, status=200):
    """Answer arXiv's API with `text` (or raise it) and let every other request through."""
    def get(url, **kwargs):
        if 'arxiv.org' not in url:
            return REAL_GET(url, **kwargs)
        if isinstance(text, Exception):
            raise text
        return httpx.Response(status, text=text)
    return mock.patch('httpx.get', get)


def fake_zotero(**routes):
    item = {'key': 'ATTN0001', 'data': {'key': 'ATTN0001', 'itemType': 'conferencePaper', 'title': 'Attention Is All You Need',
                                        'date': '2017', 'creators': [{'firstName': 'Ashish', 'lastName': 'Vaswani'}]}}
    return FakeZotero({
        '/keys/current': (200, {'userID': 4242, 'username': 'ada'}),
        '/users/4242/groups': (200, [{'id': 77, 'data': {'name': 'Lab'}}]),
        '/users/4242/items/top': (200, []),
        '/groups/77/items/top': (200, [item]),
        '/groups/77/items': lambda q: (200, [{**item, q['include'].split(',')[1]: ATTENTION}] if q['itemKey'] == 'ATTN0001' else []),
        **routes})


class BibliographyTests(SimpleTestCase):
    def test_find_the_same_work(self):
        data = {'title': 'Attention Is All You Need', 'creators': [{'name': 'Ashish Vaswani'}]}
        for entry in ('@article{k, title={Attention is all you need}, author={A. Vaswani and N. Shazeer}}',
                      '@inproceedings{k,\n  author = "Ashish {V}aswani",\n  booktitle = "Other",\n  title = "{Attention} Is All {Y}ou Need."\n}',
                      '@misc{k, title={Something else}, eprint = {1706.03762}}',
                      '@article{k, journal={arXiv preprint arXiv:1706.03762v5}}'):
            self.assertEqual(bibtex.find('@book{first, title={First}}\n' + entry + '\n@book{z, title={Z}}', data, '1706.03762'), 'k', entry)
        for entry in ('@article{k, title={Attention is all you need}, author={B. Other}}',
                      '@article{k, title={Attention}, author={A. Vaswani}}', '@misc{k, eprint={1706.037621}}',
                      '@misc{k, booktitle={Attention Is All You Need}, author={Vaswani}}', '@misc{k, title={unfinished', ''):
            self.assertIsNone(bibtex.find(entry, data, '1706.03762'), entry)

    def test_which_files_are_loaded(self):
        self.assertEqual(bibliography.loaded(['50\\% done \\bibliography{a, bib/b}\n% \\bibliography{no}',
                                              '\\addbibresource[location=local]{c.bib}\n  \\bibliography{a}\\bibliographystyle{x}']),
                         ['a.bib', 'bib/b.bib', 'c.bib'])


class ToolTests(ApiBase):
    def setUp(self):
        super().setUp()
        self.project = Project.objects.get(pk=self.new_project())
        files.write_text(self.project, 'main.tex', '\\cite{x}\n\\bibliography{refs}\n')
        files.write_text(self.project, 'refs.bib', '@book{x, title={X}}\n')
        self.zotero = fake_zotero()
        self.addCleanup(self.zotero.close)
        settings = override_settings(ZOTERO_API_BASE=self.zotero.url)
        settings.enable()
        self.addCleanup(settings.disable)

    def box(self, user=None):
        return agent.ToolBox(self.project, '', edit_mode=True, user=user or self.user)

    def connect(self):
        self.assertTrue(self.c.put('/api/integrations/zotero', {'apiKey': ZKEY}, format='json').data['ok'])
        self.user.refresh_from_db()

    def add(self, box, **args):
        return box.call('add_reference', args)

    def test_zotero_search_covers_the_groups_and_only_the_askers_account(self):
        names = lambda user: [t['function']['name'] for t in agent.edit_tools(user)]
        self.assertNotIn('zotero_search', names(self.user))  # not connected
        self.assertEqual(self.box().call('zotero_search', {'query': 'attention'}), 'Error: Zotero is not connected.')
        self.connect()
        self.assertIn('zotero_search', names(self.user))
        self.assertNotIn('arxiv_bibtex', names(self.user))
        out = self.box().call('zotero_search', {'query': 'attention'})
        self.assertEqual(json.loads(out)['references'], [{'library': '77', 'key': 'ATTN0001', 'title': 'Attention Is All You Need',
                                                          'creators': ['Ashish Vaswani'], 'year': '2017'}])
        self.assertNotIn(ZKEY, out)
        self.assertIsNotNone(ZoteroConnection.objects.get(user=self.user).last_used_at)
        other = make_user('other@example.com')
        self.assertNotIn('zotero_search', names(other))
        self.assertEqual(self.box(other).call('zotero_search', {'query': 'attention'}), 'Error: Zotero is not connected.')

    def test_one_failing_library_does_not_hide_the_others(self):
        self.connect()
        self.zotero.routes['/users/4242/items/top'] = (500, 'x')
        self.assertIn('ATTN0001', self.box().call('zotero_search', {'query': 'attention'}))
        self.zotero.routes['/groups/77/items/top'] = (500, 'x')
        self.assertEqual(self.box().call('zotero_search', {'query': 'attention'}), 'Error: Zotero error (500).')

    def test_adding_from_zotero_is_a_proposal_the_zotero_panel_recognises(self):
        self.connect()
        box = self.box()
        out = self.add(box, source='zotero', id='ATTN0001', library='77')
        self.assertIn('prepared for refs.bib. Cite it with the key vaswani_attention_2017.', out)
        self.assertNotIn('No file loads', out)
        self.assertEqual(box.patches[0]['content'], f'@book{{x, title={{X}}}}\n\n% zotero: 77:ATTN0001\n{ATTENTION}\n')
        self.assertEqual(files.read_text(self.project, 'refs.bib'), '@book{x, title={X}}\n')  # nothing written
        self.assertIn('is already in refs.bib. Cite it with the key vaswani_attention_2017.', self.add(box, source='zotero', id='ATTN0001', library='77'))
        files.write_text(self.project, 'refs.bib', box.patches[0]['content'])  # accepted
        res = self.c.post(f'/api/projects/{self.project.id}/zotero/add', {'library': '77', 'keys': ['ATTN0001']}, format='json').data
        self.assertEqual((res['added'], res['skipped']), ([], [{'zoteroKey': 'ATTN0001', 'citeKey': 'vaswani_attention_2017'}]))
        for bad in ({'id': 'NOPE0000', 'library': '77'}, {'id': '../keys', 'library': '77'}, {'id': 'ATTN0001', 'library': '5'}):
            self.assertTrue(self.add(self.box(), source='zotero', **bad).startswith('Error: '), bad)

    def test_adding_from_arxiv(self):
        box = self.box()
        with arxiv_answers(ATOM.replace('All You Need', 'All You Need &amp; 100% More')):
            out = self.add(box, source='arxiv', id='https://arxiv.org/abs/1706.03762v7')
            self.assertIn('Cite it with the key vaswani2017attention.', out)
            again = self.add(box, source='arxiv', id='1706.03762')
        self.assertIn('already in refs.bib. Cite it with the key vaswani2017attention.', again)
        self.assertEqual(len(box.patches), 1)
        self.assertIn('% arxiv: 1706.03762\n@article{vaswani2017attention,\n  title={Attention Is All You Need \\& 100\\% More},', box.patches[0]['content'])

    def test_a_paper_the_project_already_has_is_not_added_again(self):
        files.write_text(self.project, 'more.bib', '@inproceedings{attn, title={Attention is all you need}, author={Vaswani, A.}}\n')
        box = self.box()
        with arxiv_answers():
            out = self.add(box, source='arxiv', id='1706.03762')
        self.assertIn('is already in more.bib. Cite it with the key attn. No file loads more.bib yet', out)
        self.assertEqual(box.patches, [])

    def test_the_file_and_a_free_key(self):
        files.write_text(self.project, 'a.bib', '@book{vaswani2017attention, title={Another}}\n')
        with arxiv_answers():
            box = self.box()
            self.assertIn('prepared for refs.bib. Cite it with the key vaswani2017attentiona.', self.add(box, source='arxiv', id='1706.03762'))
            self.assertIn('prepared for a.bib', self.add(self.box(), source='arxiv', id='1706.03762', file='a.bib'))
            for bad in ('main.tex', '../x.bib'):
                self.assertTrue(self.add(self.box(), source='arxiv', id='1706.03762', file=bad).startswith('Error: '))
            files.delete(self.project, 'a.bib')
            files.delete(self.project, 'refs.bib')
            box = self.box()
            self.assertIn('prepared for refs.bib', self.add(box, source='arxiv', id='1706.03762'))  # the document names it
            files.write_text(self.project, 'main.tex', 'no bibliography\n')
            out = self.add(self.box(), source='arxiv', id='1706.03762')
            self.assertIn('prepared for references.bib', out)
            self.assertIn('No file loads references.bib yet: also add \\bibliographystyle and \\bibliography{references}', out)

    def test_failures_go_back_to_the_model(self):
        for answer in (arxiv_answers(httpx.ConnectError('down')), arxiv_answers('<html'), arxiv_answers('', 503),
                       arxiv_answers('<feed xmlns="http://www.w3.org/2005/Atom"/>')):
            with answer:
                box = self.box()
                self.assertTrue(self.add(box, source='arxiv', id='1706.03762').startswith('Error: '))
                self.assertEqual(box.patches, [])
        self.assertTrue(self.add(self.box(), source='memory', id='x').startswith('Error: '))


class OutsideEditsTests(AiBase):
    def test_the_assistant_has_neither_tool(self):
        pid = self.new_project()
        fake = self.fake(tool_call('list_files', {}), {'content': 'ok'})
        self.c.post('/api/agent/run', {'prompt': 'x', 'mode': 'tools', 'projectId': pid, 'llmConfig': self.cfg(fake)}, format='json')
        names = [t['function']['name'] for t in fake.requests[0]['body']['tools']]
        self.assertIn('arxiv_bibtex', names)
        self.assertFalse({'zotero_search', 'add_reference'} & set(names))
