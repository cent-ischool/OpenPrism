import { expect, test } from '@playwright/test';
import { newAccount, newProject, signIn } from './helpers';

// Needs the stack pointed at the fake Zotero (see CLAUDE.md, "Zotero"):
//   ZOTERO_API_BASE=http://localhost:9099 docker compose up -d api
//   docker compose exec -d api python -m integrations.devserver 9099
// and then: E2E_ZOTERO=1 npm run e2e -- zotero
test.skip(!process.env.E2E_ZOTERO, 'set E2E_ZOTERO=1 with the fake Zotero running');

const MAIN = ['\\documentclass{article}', '\\begin{document}', 'Body text.', '\\bibliographystyle{plain}',
  '\\bibliography{references}', '\\end{document}', ''].join('\n');

test('connect Zotero, search, insert a citation, compile, disconnect', async ({ page }) => {
  const session = await newAccount('zotero');
  const id = await newProject(session, 'Zotero paper', { 'main.tex': MAIN });
  const auth = { authorization: `Bearer ${session.access}` };
  await signIn(page, session);
  await page.goto(`/editor/${id}`);
  await page.waitForSelector('.cm-editor');

  await page.getByRole('button', { name: 'Zotero', exact: true }).click();
  await expect(page.getByTestId('zotero-connect')).toBeVisible();

  // a key is needed, and a bad connection is explained
  await page.getByLabel('Zotero API key').fill('abcd-secret-1234');
  await page.getByRole('button', { name: 'Connect', exact: true }).click();
  await expect(page.getByTestId('zotero-account')).toContainText('demo-user');
  await expect(page.getByTestId('zotero-account')).toContainText('1234');
  expect(await page.content()).not.toContain('abcd-secret'); // the key is not shown again

  // search and pick the Transformer paper
  await page.getByLabel('Search', { exact: true }).fill('attention');
  const row = page.getByTestId('zotero-results').locator('.tool-item', { hasText: 'Attention Is All You Need' });
  await expect(row).toBeVisible();
  await expect(page.getByTestId('zotero-results').locator('.tool-item')).toHaveCount(1);
  await row.locator('input[type=checkbox]').check();

  await page.locator('.cm-line', { hasText: 'Body text.' }).click();
  await page.keyboard.press('End');
  await page.getByRole('button', { name: 'Insert \\cite{}' }).click();

  await expect(page.locator('.cm-content')).toContainText('Body text.\\cite{vaswani_attention_2017}');
  const bib = await page.request.get(`/api/projects/${id}/file?path=references.bib`, { headers: auth });
  expect(JSON.stringify(await bib.json())).toContain('vaswani_attention_2017');

  // the citation resolves when compiled
  const done = page.waitForResponse(async (r) => {
    if (!/\/api\/jobs\/[^/]+$/.test(r.url())) return false;
    const body = await r.json().catch(() => null);
    return body?.status === 'success' || body?.status === 'failed';
  }, { timeout: 90_000 });
  await page.locator('.cm-content').click();
  await page.keyboard.press('Control+Enter');
  const job = await (await done).json();
  expect(job.status).toBe('success');
  expect(job.result.log.split('This is pdfTeX').pop()).not.toContain("Citation `vaswani_attention_2017' undefined");
  await expect(page.locator('.pdf-page').first()).toBeVisible();

  // adding the same paper again changes nothing
  await page.getByRole('button', { name: 'Add to bibliography' }).click();
  await expect(page.getByRole('status')).toContainText('0 added to references.bib, 1 already there.');

  // disconnecting returns to the connect screen and the key is gone server-side
  await page.getByRole('button', { name: 'Disconnect' }).click();
  await expect(page.getByTestId('zotero-connect')).toBeVisible();
  const status = await (await page.request.get('/api/integrations/zotero', { headers: auth })).json();
  expect(status.connected).toBe(false);
});

test('adding to the bibliography that is open keeps what was just typed, also when it is live', async ({ page, browser }) => {
  const session = await newAccount('zotero');
  const id = await newProject(session, 'Zotero paper', { 'main.tex': MAIN, 'references.bib': '% mine\n' });
  const auth = { authorization: `Bearer ${session.access}` };
  const bib = async () => (await (await page.request.get(`/api/projects/${id}/file?path=references.bib`, { headers: auth })).json()).content as string;
  await page.request.put('/api/integrations/zotero', { headers: auth, data: { apiKey: 'abcd-secret-1234' } });
  await signIn(page, session);
  await page.goto(`/editor/${id}`);
  await page.locator('.tree-label', { hasText: 'references.bib' }).first().click();
  const text = page.locator('.cm-content');
  await expect(text).toContainText('% mine');
  await page.getByRole('button', { name: 'Zotero', exact: true }).click();
  const add = async (title: string) => {
    const row = page.getByTestId('zotero-results').locator('.tool-item', { hasText: title });
    await row.locator('input[type=checkbox]').check();
    await text.click();
    await page.keyboard.press('Control+Home');
    await page.keyboard.type(`% before ${title}\n`);
    await page.getByRole('button', { name: 'Add to bibliography' }).click(); // before the autosave
    await expect(page.getByRole('status').filter({ hasText: '1 added to references.bib' })).toBeVisible();
    await row.locator('input[type=checkbox]').uncheck();
  };
  await add('Attention Is All You Need');
  await expect(text).toContainText('vaswani_attention_2017');
  await page.waitForTimeout(1500); // an autosave must not take the entry away again
  expect(await bib()).toMatch(/% before Attention[\s\S]*% mine[\s\S]*vaswani_attention_2017/);

  // Someone else has it open live and is typing: they get the entry, and their words stay.
  const { token } = await (await page.request.post(`/api/projects/${id}/collab/invite`, { headers: auth, data: { role: 'editor' } })).json();
  const context = await browser.newContext();
  const guest = await context.newPage();
  await guest.goto(`/collab?token=${encodeURIComponent(token)}`);
  await guest.locator('.tree-label', { hasText: 'references.bib' }).first().click();
  const theirs = guest.locator('.cm-content');
  await expect(theirs).toContainText('vaswani_attention_2017');
  await theirs.click();
  await guest.keyboard.press('Control+Home');
  await guest.keyboard.type('% from the guest\n');
  const row = page.getByTestId('zotero-results').locator('.tool-item', { hasText: 'LoRA' });
  await row.locator('input[type=checkbox]').check();
  await page.getByRole('button', { name: 'Add to bibliography' }).click();
  await expect(theirs).toContainText('hu_lora_2021');
  await expect(theirs).toContainText('% from the guest');
  await guest.waitForTimeout(1500); // their next live save keeps the entry
  expect(await bib()).toMatch(/% from the guest[\s\S]*vaswani_attention_2017[\s\S]*hu_lora_2021/);
  await context.close();
});
