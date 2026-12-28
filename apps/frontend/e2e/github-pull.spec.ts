import { expect, test } from '@playwright/test';
import type { Page } from '@playwright/test';
import { newAccount, signIn } from './helpers';
import { connectGitHub, importFromGitHub, projectApi, pushElsewhere } from './github';

// Needs the stack pointed at the stand-in for GitHub: see CLAUDE.md, "GitHub". CI sets E2E_GITHUB.
test.skip(!process.env.E2E_GITHUB, 'set E2E_GITHUB=1 with fake-github running');

const doc = (first: string, last: string) => `\\documentclass{article}\n\\begin{document}\n${first}\nmiddle one\nmiddle two\n${last}\n\\end{document}\n`;
const editorText = (page: Page) => page.locator('.cm-content').innerText();

test('a pull reaches a live editor, keeps what is being typed, and can be undone from Versions', async ({ page, browser }) => {
  const session = await newAccount('pull');
  await connectGitHub(session);
  const repo = `demo-user/${session.user.id}`;
  await pushElsewhere(repo, { 'paper/main.tex': doc('first', 'last'), 'R/run.R': 'x' });
  const id = await importFromGitHub(session, repo, 'paper');

  const invite = await projectApi(session, id, '/collab/invite', { role: 'editor' }) as { token: string };
  const guest = await (await browser.newContext()).newPage();
  await guest.goto(`/collab?token=${encodeURIComponent(invite.token)}`);
  await expect.poll(async () => ((await projectApi(session, id, '/collab/status?path=main.tex')) as { diagnostics: { conns: number } | null }).diagnostics?.conns ?? 0, { timeout: 20_000 }).toBeGreaterThan(0);
  await expect.poll(() => editorText(guest)).toContain('last');
  const line = guest.locator('.cm-line').filter({ hasText: /^first$/ });
  await line.click();
  await guest.keyboard.press('End');

  await pushElsewhere(repo, { 'paper/main.tex': doc('first', 'last, from R') });
  await guest.keyboard.type(' typed', { delay: 20 });
  const typing = guest.keyboard.type(' while pulling this in', { delay: 60 });
  const out = await projectApi(session, id, '/github/pull', {}) as { pulled: boolean; merged: string[] };
  await typing;
  expect(out).toMatchObject({ pulled: true, merged: ['main.tex'] });
  await expect.poll(() => editorText(guest)).toContain('last, from R');
  await expect.poll(() => editorText(guest)).toContain('first typed while pulling this in');
  await expect.poll(async () => ((await projectApi(session, id, '/file?path=main.tex')) as { content: string }).content, { timeout: 15_000 })
    .toBe(doc('first typed while pulling this in', 'last, from R'));
  await guest.context().close();

  await signIn(page, session);
  await page.goto(`/editor/${id}`);
  await page.getByRole('button', { name: 'Versions', exact: true }).click();
  const row = page.getByTestId('version-list').locator('.version-row');
  await expect(row).toHaveCount(1);
  await expect(row).toContainText('Saved before a pull from GitHub');
  await row.click();
  await expect(page.getByTestId('version-detail')).toContainText('was not compiled, so it has no PDF');
  await expect(page.getByTestId('version-open-pdf')).toHaveCount(0);
  await page.getByTestId('version-restore').click();
  await page.getByRole('dialog').getByRole('button', { name: /Restore/ }).click();
  await expect.poll(() => editorText(page)).not.toContain('from R');
});
