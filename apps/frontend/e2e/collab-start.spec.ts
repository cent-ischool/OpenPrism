import { expect, test } from '@playwright/test';
import type { Page } from '@playwright/test';
import { newAccount, newProject, signIn } from './helpers';

// Turning live editing on takes the server's text, so what was typed in the 1.5 s before autosave has to be saved first (#302).

const base = () => process.env.E2E_BASE_URL || 'http://localhost:5173';
const doc = (body: string) => `\\documentclass{article}\n\\begin{document}\n${body}\n\\end{document}\n`;
const content = (page: Page) => page.locator('.cm-content');
const connected = (page: Page) => page.getByText('Connected', { exact: true });

test.setTimeout(60_000);

async function open(page: Page) {
  const session = await newAccount('golive');
  const id = await newProject(session, 'Go live', { 'main.tex': doc('Hello.') });
  await signIn(page, session);
  await page.goto(`/editor/${id}`);
  await expect(content(page)).toContainText('Hello.');
  await page.getByRole('button', { name: 'Collaboration', exact: true }).click();
  await expect(page.locator('.collab-panel')).toBeVisible();
  const saved = async () => (await (await fetch(`${base()}/api/projects/${id}/file?path=main.tex`, {
    headers: { authorization: `Bearer ${session.access}` } })).json() as { content: string }).content;
  return { id, saved };
}
async function type(page: Page, text: string) {
  await content(page).getByText('Hello.').click();
  await page.keyboard.press('End');
  await page.keyboard.type(text);
}

for (const how of ['an invite link', 'Connect'] as const) {
  test(`text typed just before turning live editing on with ${how} is kept`, async ({ page }) => {
    const { saved } = await open(page);
    await type(page, ' Just typed.');
    if (how === 'Connect') await page.getByRole('button', { name: 'Connect', exact: true }).click();
    else await page.locator('.collab-panel .op-btn-primary').click();
    await expect(connected(page)).toBeVisible();
    await expect(content(page)).toHaveText(/Hello\. Just typed\./);
    expect(await saved()).toBe(doc('Hello. Just typed.'));
  });
}

test('keys pressed while the text is being saved are kept too', async ({ page }) => {
  const { id, saved } = await open(page);
  await page.route(`**/api/projects/${id}/file`, async (route) => {
    if (route.request().method() === 'PUT') await new Promise((r) => setTimeout(r, 700));
    await route.continue();
  });
  await type(page, ' One.');
  await page.getByRole('button', { name: 'Connect', exact: true }).click();
  await type(page, ' Two.');
  await expect(connected(page)).toBeVisible();
  await expect(content(page)).toHaveText(/Hello\. One\. Two\./);
  await expect.poll(saved).toBe(doc('Hello. One. Two.'));
});

test('if the text cannot be saved, live editing stays off, the text stays and the person is told', async ({ page }) => {
  const { id, saved } = await open(page);
  await page.route(`**/api/projects/${id}/file`, (route) => (route.request().method() === 'PUT' ? route.abort() : route.continue()));
  await type(page, ' Precious.');
  await page.getByRole('button', { name: 'Connect', exact: true }).click();
  await expect(page.getByText('Live editing was not turned on')).toBeVisible();
  await expect(page.getByRole('button', { name: 'Connect', exact: true })).toBeVisible();
  await expect(connected(page)).toHaveCount(0);
  await expect(content(page)).toHaveText(/Hello\. Precious\./);
  await page.unroute(`**/api/projects/${id}/file`);
  await type(page, ' More.');
  await expect.poll(saved, { timeout: 10_000 }).toBe(doc('Hello. Precious. More.')); // autosave goes on
});
