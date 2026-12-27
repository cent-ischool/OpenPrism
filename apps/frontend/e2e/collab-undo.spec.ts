import { expect, test } from '@playwright/test';
import type { Browser, Page } from '@playwright/test';
import { createTwoFilesPatch } from 'diff';
import { newAccount, newProject, signIn } from './helpers';
import type { Session } from './helpers';

// Undo in a live session takes back this person's own edits only, never what somebody else typed (#129).

const base = () => process.env.E2E_BASE_URL || 'http://localhost:5173';
const doc = '\\documentclass{article}\n\\begin{document}\nOriginal text.\n\\end{document}\n';
const editorText = (page: Page) => page.locator('.cm-content').innerText();

/** The owner with main.tex open live, and a guest (invite link) in the same file. */
async function twoPeople(page: Page, browser: Browser, session: Session, id: string) {
  await signIn(page, session);
  await page.goto(`/editor/${id}`);
  await page.waitForSelector('.cm-editor');
  await expect.poll(() => editorText(page)).toContain('Original text.');
  await page.getByRole('button', { name: 'Collaboration', exact: true }).first().click();
  await page.getByRole('button', { name: 'Connect', exact: true }).click();

  const res = await fetch(`${base()}/api/projects/${id}/collab/invite`, {
    method: 'POST', body: JSON.stringify({ role: 'editor' }),
    headers: { 'content-type': 'application/json', authorization: `Bearer ${session.access}` }
  });
  const { token } = await res.json() as { token: string };
  const context = await browser.newContext();
  const guest = await context.newPage();
  await guest.goto(`/collab?token=${encodeURIComponent(token)}`);
  await guest.waitForSelector('.cm-editor');
  await expect.poll(() => editorText(guest), { timeout: 20_000 }).toContain('Original text.');
  await expect.poll(() => editorText(page), { timeout: 20_000 }).toContain('Original text.');
  return { guest, context };
}

/** Types at the end of the document and waits until the other person sees it. */
async function typeAtEnd(from: Page, to: Page, text: string) {
  await from.locator('.cm-content').click();
  await from.keyboard.press('Control+End');
  await from.keyboard.type(text);
  await expect.poll(() => editorText(to), { timeout: 15_000 }).toContain(text);
}

async function acceptAiEdit(page: Page, original: string, content: string) {
  const patch = { path: 'main.tex', original, content, diff: createTwoFilesPatch('main.tex', 'main.tex', original, content) };
  const jobs = new Set<string>();
  await page.route('**/api/agent/run', async (route) => {
    const { jobId } = route.request().postDataJSON() as { jobId: string };
    jobs.add(jobId);
    await route.fulfill({ json: { ok: true, jobId, status: 'queued' } });
  });
  await page.route(/\/api\/jobs\/[0-9a-f-]+$/, (route) => (jobs.has(route.request().url().split('/').pop()!)
    ? route.fulfill({ json: { ok: true, status: 'success', progressLog: [], error: '', result: { ok: true, reply: 'Done.', suggestion: '', patches: [patch] } } })
    : route.continue()));
  await page.locator('.cm-content').click();
  await page.keyboard.press('Control+k');
  const input = page.getByRole('dialog', { name: 'Ask AI' }).getByRole('textbox', { name: 'Ask AI' });
  await input.fill('rewrite');
  await input.press('Enter');
  await page.getByRole('button', { name: 'Apply change' }).first().click();
  await expect.poll(() => editorText(page)).toContain('Rewritten by AI.');
}

const undo = async (page: Page) => {
  await page.locator('.cm-content').focus();
  await page.keyboard.press('Control+z');
};

test('undoing an accepted AI edit keeps what the other person typed since', async ({ page, browser }) => {
  const session = await newAccount('undo');
  const id = await newProject(session, 'Undo', { 'main.tex': doc });
  const { guest, context } = await twoPeople(page, browser, session, id);

  await acceptAiEdit(page, doc, doc.replace('Original text.', 'Rewritten by AI.'));
  await expect.poll(() => editorText(guest), { timeout: 15_000 }).toContain('Rewritten by AI.');
  await typeAtEnd(guest, page, '% typed by the guest');

  await undo(page);
  for (const who of [page, guest]) {
    await expect.poll(() => editorText(who), { timeout: 15_000 }).toContain('Original text.');
    expect(await editorText(who)).toContain('% typed by the guest');
    expect(await editorText(who)).not.toContain('Rewritten by AI.');
  }

  await page.keyboard.press('Control+Shift+Z'); // redo (a real keyboard sends the capital)
  await expect.poll(() => editorText(guest), { timeout: 15_000 }).toContain('Rewritten by AI.');
  expect(await editorText(guest)).toContain('% typed by the guest');
  await context.close();
});

test('undo with nothing of your own to undo changes nothing for anybody', async ({ page, browser }) => {
  const session = await newAccount('undo');
  const id = await newProject(session, 'Undo', { 'main.tex': doc });
  const { guest, context } = await twoPeople(page, browser, session, id);
  await typeAtEnd(guest, page, '% typed by the guest');

  for (let i = 0; i < 4; i += 1) await undo(page);
  await typeAtEnd(page, guest, '% and by the owner'); // arrives after any undo would have
  for (const who of [page, guest]) {
    const text = await editorText(who);
    expect(text).toContain('Original text.');
    expect(text).toContain('% typed by the guest');
  }
  await context.close();
});

test('an accepted AI edit is one undo step, apart from what was typed just before and after it', async ({ page, browser }) => {
  const session = await newAccount('undo');
  const id = await newProject(session, 'Undo', { 'main.tex': doc });
  const { context } = await twoPeople(page, browser, session, id);

  await typeAtEnd(page, page, '% mine');
  // The proposal was made from the text before "% mine", so it is merged; type again right after accepting.
  await acceptAiEdit(page, doc, doc.replace('Original text.', 'Rewritten by AI.'));
  await page.locator('.cm-content').focus();
  await page.keyboard.press('Control+End');
  await page.keyboard.type('!');

  await undo(page);
  await expect.poll(() => editorText(page)).not.toContain('% mine!');
  expect(await editorText(page)).toContain('Rewritten by AI.');
  await undo(page);
  await expect.poll(() => editorText(page)).toContain('Original text.');
  expect(await editorText(page)).toContain('% mine');
  await context.close();
});
