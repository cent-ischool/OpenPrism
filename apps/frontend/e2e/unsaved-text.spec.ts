import { expect, test } from '@playwright/test';
import type { Page } from '@playwright/test';
import { newAccount, newProject, signIn } from './helpers';

// Autosave waits 1.5 s after the last key. Whatever the person does in that time, the text must reach the server (#304).

const base = () => process.env.E2E_BASE_URL || 'http://localhost:5173';
const doc = (body: string) => `\\documentclass{article}\n\\begin{document}\n${body}\n\\end{document}\n`;
const content = (page: Page) => page.locator('.cm-content');
const file = (page: Page, name: string) => page.locator('.tree-label', { hasText: name }).first();

test.setTimeout(60_000);

async function open(page: Page) {
  const session = await newAccount('unsaved');
  const id = await newProject(session, 'Unsaved', { 'main.tex': doc('Hello.'), 'other.tex': 'Other text.\n' });
  await signIn(page, session);
  await page.goto(`/editor/${id}`);
  await expect(content(page)).toContainText('Hello.');
  const headers = { authorization: `Bearer ${session.access}` };
  const saved = async (path = 'main.tex') => (await (await fetch(`${base()}/api/projects/${id}/file?path=${path}`, { headers })).json() as { content?: string }).content;
  const paths = async () => (await (await fetch(`${base()}/api/projects/${id}/tree`, { headers })).json() as { items: { path: string }[] }).items.map((i) => i.path);
  return { id, saved, paths };
}
async function type(page: Page, after: string, text: string) {
  await content(page).getByText(after).click();
  await page.keyboard.press('End');
  await page.keyboard.type(text);
}

test('opening another file right after typing saves the first one', async ({ page }) => {
  const { saved } = await open(page);
  await type(page, 'Hello.', ' One.');
  await file(page, 'other.tex').click();
  await expect(content(page)).toContainText('Other text.');
  await expect.poll(() => saved()).toBe(doc('Hello. One.'));
  await type(page, 'Other text.', ' Two.');
  await file(page, 'main.tex').click(); // this one opens from memory, without a request
  await expect(content(page)).toContainText('Hello. One.');
  await expect.poll(() => saved('other.tex')).toBe('Other text. Two.\n');
  expect(await saved()).toBe(doc('Hello. One.')); // neither got the other's text
});

test('what is typed while a save is running is saved too', async ({ page }) => {
  const { id, saved } = await open(page);
  let puts = 0;
  await page.route(`**/api/projects/${id}/file`, async (route) => {
    if (route.request().method() === 'PUT' && (puts += 1) === 1) await new Promise((r) => setTimeout(r, 3000));
    await route.continue();
  });
  await type(page, 'Hello.', ' One.');
  await expect.poll(() => puts, { timeout: 5000 }).toBe(1);
  await page.keyboard.type(' Two.');
  await page.waitForTimeout(500);
  await file(page, 'other.tex').click(); // the first save has not ended yet
  await expect.poll(() => saved(), { timeout: 10_000 }).toBe(doc('Hello. One. Two.'));
});

test('if saving the file that was left fails, the person is told, and it is tried again when they go back', async ({ page }) => {
  const { id, saved } = await open(page);
  await page.route(`**/api/projects/${id}/file`, (route) => (route.request().method() === 'PUT' ? route.abort() : route.continue()));
  await type(page, 'Hello.', ' Precious.');
  await file(page, 'other.tex').click();
  await expect(page.getByText('main.tex could not be saved')).toBeVisible();
  await page.unroute(`**/api/projects/${id}/file`);
  expect(await saved()).toBe(doc('Hello.'));
  await file(page, 'main.tex').click();
  await expect(content(page)).toContainText('Hello. Precious.');
  await expect.poll(() => saved(), { timeout: 10_000 }).toBe(doc('Hello. Precious.'));
});

test('leaving for the project list, or reloading, right after typing loses nothing', async ({ page }) => {
  const { id, saved } = await open(page);
  await type(page, 'Hello.', ' One.');
  await page.locator('.op-crumb').last().click();
  await page.getByRole('menuitem', { name: 'All projects' }).click();
  await expect(page).toHaveURL(/\/projects/);
  await expect.poll(() => saved()).toBe(doc('Hello. One.'));

  await page.goto(`/editor/${id}`);
  await expect(content(page)).toContainText('Hello. One.');
  let asked = '';
  page.on('dialog', async (dialog) => { asked = dialog.type(); await dialog.accept(); });
  await type(page, 'Hello. One.', ' Two.');
  await page.reload();
  expect(asked).toBe('beforeunload');
  await expect.poll(() => saved()).toBe(doc('Hello. One. Two.'));
  await expect(content(page)).toContainText('Hello. One.');
  await page.reload(); // nothing unsaved: no question
  asked = '';
  await page.reload();
  expect(asked).toBe('');
});

test('renaming a file right after typing keeps the text, under the new name only', async ({ page }) => {
  const { saved, paths } = await open(page);
  await type(page, 'Hello.', ' One.');
  await file(page, 'main.tex').click({ button: 'right' });
  await page.getByRole('menuitem', { name: 'Rename' }).click();
  await page.keyboard.press('Control+a');
  await page.keyboard.type('paper.tex');
  await page.keyboard.press('Enter');
  await expect(file(page, 'paper.tex')).toBeVisible();
  await expect.poll(() => saved('paper.tex')).toBe(doc('Hello. One.'));
  await page.waitForTimeout(2500); // longer than autosave
  expect((await paths()).sort()).toEqual(['other.tex', 'paper.tex']);
});
