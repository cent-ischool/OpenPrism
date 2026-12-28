import { expect, test } from '@playwright/test';
import type { Page } from '@playwright/test';
import { newAccount, signIn } from './helpers';
import type { Session } from './helpers';
import { connectGitHub, importFromGitHub, onGitHub, projectApi, pushElsewhere } from './github';

// Needs the stack pointed at the stand-in for GitHub: see CLAUDE.md, "GitHub". CI sets E2E_GITHUB.
test.skip(!process.env.E2E_GITHUB, 'set E2E_GITHUB=1 with fake-github running');

const svg = (color: string) => `<svg xmlns="http://www.w3.org/2000/svg" width="40" height="30"><rect width="40" height="30" fill="${color}"/></svg>`;
const dialog = (page: Page) => page.getByRole('dialog', { name: 'Changed here and on GitHub' });
const file = (page: Page, path: string) => dialog(page).locator(`[data-testid="github-conflict"][data-path="${path}"]`);
const apply = (page: Page) => dialog(page).getByRole('button', { name: 'Apply' });
const editorText = (page: Page) => page.locator('.cm-content').innerText();
const put = (session: Session, id: string, path: string, content: string) => projectApi(session, id, '/file', { path, content }, 'PUT');

/** main.tex, a figure and a deleted file, each changed on both sides; the panel is open. */
async function conflicting(page: Page, prefix: string) {
  const session = await newAccount(prefix);
  await connectGitHub(session);
  const repo = `demo-user/${session.user.id}`;
  await pushElsewhere(repo, { 'paper/main.tex': 'start\nmiddle\nend\n', 'paper/fig.svg': svg('red'), 'paper/gone.tex': 'a\n' });
  const id = await importFromGitHub(session, repo, 'paper');
  await put(session, id, 'main.tex', 'start\nmine\nend\n');
  await put(session, id, 'gone.tex', 'mine\n');
  const url = `${process.env.E2E_BASE_URL || 'http://localhost:5173'}/api/projects/${id}/upload`;
  const form = new FormData();
  form.append('files', new Blob([svg('blue')], { type: 'image/svg+xml' }), 'fig.svg');
  expect((await fetch(url, { method: 'POST', headers: { Authorization: `Bearer ${session.access}` }, body: form })).ok).toBe(true);
  await pushElsewhere(repo, { 'paper/main.tex': 'start\ntheirs\nend\n', 'paper/fig.svg': svg('green'), 'paper/gone.tex': null, 'paper/extra.tex': 'extra\n' });
  await signIn(page, session);
  await page.goto(`/editor/${id}`);
  await page.waitForSelector('.cm-editor');
  await page.getByRole('button', { name: 'GitHub', exact: true }).click();
  await page.getByTestId('github-panel').getByRole('button', { name: 'Pull', exact: true }).click();
  await expect(dialog(page)).toBeVisible();
  return { session, repo, id };
}

test('look at both sides, choose per file, and apply all at once', async ({ page }) => {
  const { repo } = await conflicting(page, 'gh-choose');
  await expect(page.getByTestId('github-conflict')).toHaveCount(3);
  await expect(apply(page)).toBeDisabled();

  await file(page, 'main.tex').click();
  const columns = dialog(page).locator('.split-column');
  await expect(columns.nth(0)).toContainText('mine');
  await expect(columns.nth(1)).toContainText('theirs');
  await dialog(page).getByRole('button', { name: "Use GitHub's" }).last().click();
  await file(page, 'fig.svg').click();
  await expect(dialog(page).getByRole('img')).toHaveCount(2);
  for (const img of await dialog(page).getByRole('img').all()) {
    await expect.poll(() => img.evaluate((el: HTMLImageElement) => el.naturalWidth)).toBe(40);
  }
  await expect(dialog(page).locator('figcaption').first()).toHaveText(/^Mine · \d+ B$/);
  await dialog(page).getByRole('button', { name: 'Keep mine' }).last().click();
  await file(page, 'gone.tex').click();
  await expect(dialog(page)).toContainText('This file was deleted on GitHub.');
  await expect(apply(page)).toBeDisabled();
  await dialog(page).getByRole('button', { name: "Use GitHub's" }).last().click();
  await expect(page.locator('.tree-row').filter({ hasText: 'extra.tex' })).toHaveCount(0); // nothing written so far
  await apply(page).click();
  await expect(dialog(page)).toHaveCount(0);
  await expect(page.getByTestId('github-result')).toContainText('The project as it was before is version #1');
  await expect.poll(() => editorText(page)).toContain('theirs');
  await expect(page.locator('.tree-row').filter({ hasText: 'extra.tex' })).toBeVisible();
  await expect(page.locator('.tree-row').filter({ hasText: 'gone.tex' })).toHaveCount(0);
  await expect(page.getByTestId('github-changes')).toContainText('fig.svg'); // mine, still to be pushed
  await expect(page.getByTestId('github-changes').locator('li')).toHaveCount(1);
  await page.getByLabel('What did you change?').fill('Keep the blue figure');
  await page.getByLabel('What did you change?').press('Enter');
  await expect(page.getByTestId('github-result')).toContainText('Pushed.');
  expect((await onGitHub(repo)).files['paper/fig.svg']).toBe(svg('blue'));
});

test('a file that changes while choosing is asked about again; closing changes nothing', async ({ page }) => {
  const { session, id, repo } = await conflicting(page, 'gh-again');
  await dialog(page).getByRole('button', { name: "Use GitHub's" }).first().click(); // for all files
  await expect(dialog(page)).toContainText('3 of 3 chosen');
  await pushElsewhere(repo, { 'paper/main.tex': 'start\ntheirs, newer\nend\n' });
  await apply(page).click();
  await expect(dialog(page).getByRole('alert')).toContainText('changed again while you were choosing');
  await expect(page.getByTestId('github-conflict')).toHaveCount(1);
  await expect(file(page, 'main.tex')).toContainText('Not chosen yet');
  await expect(dialog(page)).toContainText('theirs, newer');
  await page.keyboard.press('Escape');
  await expect(dialog(page)).toHaveCount(0);
  const { content } = await projectApi(session, id, '/file?path=main.tex') as { content: string };
  expect(content).toBe('start\nmine\nend\n');
});

test('by keyboard, on a phone', async ({ page }) => {
  await conflicting(page, 'gh-phone');
  await page.setViewportSize({ width: 375, height: 700 });
  await expect(dialog(page)).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(375);
  expect(await dialog(page).evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(0);
  for (const path of ['main.tex', 'fig.svg', 'gone.tex']) {
    await file(page, path).focus();
    await page.keyboard.press('Enter');
    await expect(file(page, path)).toHaveAttribute('aria-pressed', 'true');
    await dialog(page).getByRole('group', { name: `Which ${path} to keep` }).getByRole('button', { name: 'Keep mine' }).focus();
    await page.keyboard.press('Space');
    await expect(file(page, path)).toContainText('Keep mine');
  }
  await expect(apply(page)).toBeInViewport();
  await page.screenshot({ path: '/tmp/shot-phone.png' });
  await page.keyboard.press('Tab');
  await apply(page).focus();
  await page.keyboard.press('Enter');
  await expect(dialog(page)).toHaveCount(0);
});
