import { expect, test } from '@playwright/test';
import type { Browser, Page, WebSocketRoute } from '@playwright/test';
import { newAccount, newProject } from './helpers';
import type { Session } from './helpers';

// Joining live editing over a slow connection (#299): until the server has sent the shared text the editor shows what it
// knows and is read-only. It used to be empty but editable, and what was typed landed above \documentclass for everybody.

const base = () => process.env.E2E_BASE_URL || 'http://localhost:5173';
const doc = (body: string) => `\\documentclass{article}\n\\begin{document}\n${body}\n\\end{document}\n`;
const content = (page: Page) => page.locator('.cm-content');
const connecting = (page: Page) => page.getByText('Connecting to live editing…');

test.setTimeout(60_000);

async function saved(session: Session, id: string, path = 'main.tex') {
  const res = await fetch(`${base()}/api/projects/${id}/file?path=${path}`, { headers: { authorization: `Bearer ${session.access}` } });
  return (await res.json() as { content: string }).content;
}

/** A guest whose live connections wait at a gate that the test opens and closes. */
async function slowGuest(browser: Browser, session: Session, id: string, open = false) {
  const invite = await (await fetch(`${base()}/api/projects/${id}/collab/invite`, {
    method: 'POST', headers: { 'content-type': 'application/json', authorization: `Bearer ${session.access}` }, body: JSON.stringify({ role: 'editor' })
  })).json() as { token: string };
  const page = await (await browser.newContext()).newPage();
  const sockets: WebSocketRoute[] = [];
  const gate = { open, waiting: 0, drop: () => Promise.all(sockets.splice(0).map((ws) => ws.close({ code: 1012 }))) };
  await page.routeWebSocket(/\/api\/collab\?/, async (ws) => {
    gate.waiting += 1;
    while (!gate.open) await new Promise((r) => setTimeout(r, 50));
    ws.connectToServer();
    sockets.push(ws);
  });
  await page.goto(`/collab?token=${encodeURIComponent(invite.token)}`);
  return { page, gate };
}

test('while the connection is being made the text is shown read-only; then typing goes where the caret is', async ({ browser }) => {
  const session = await newAccount('join');
  const id = await newProject(session, 'Join', { 'main.tex': doc('Hello.') });
  const { page, gate } = await slowGuest(browser, session, id);

  await expect(connecting(page)).toBeVisible();
  await expect(content(page)).toContainText('Hello.');
  await expect(content(page)).toHaveAttribute('contenteditable', 'false');
  await content(page).click();
  await page.keyboard.type('TOO EARLY');
  await expect(content(page)).not.toContainText('TOO EARLY');

  gate.open = true;
  await expect(content(page)).toHaveAttribute('contenteditable', 'true');
  await expect(connecting(page)).toHaveCount(0);
  await content(page).getByText('Hello.').click();
  await page.keyboard.press('End');
  await page.keyboard.type(' From the guest.');
  await expect.poll(() => saved(session, id), { timeout: 15_000 }).toBe(doc('Hello. From the guest.'));
});

test('someone already editing keeps typing through a dropped connection, and it is merged afterwards', async ({ browser }) => {
  const session = await newAccount('join');
  const id = await newProject(session, 'Drop', { 'main.tex': doc('Hello.') });
  const { page, gate } = await slowGuest(browser, session, id, true);
  await expect(content(page)).toHaveAttribute('contenteditable', 'true');
  await expect(content(page)).toContainText('Hello.');

  gate.open = false;
  const before = gate.waiting;
  await gate.drop();
  await expect.poll(() => gate.waiting).toBeGreaterThan(before); // trying to reconnect
  await content(page).getByText('Hello.').click();
  await page.keyboard.press('End');
  await page.keyboard.type(' Typed offline.');
  await expect(content(page)).toContainText('Typed offline.');
  expect(await saved(session, id)).toBe(doc('Hello.'));

  gate.open = true;
  await expect.poll(() => saved(session, id), { timeout: 20_000 }).toBe(doc('Hello. Typed offline.'));
});

test('switching files while live shows each file\'s own text, and neither gets the other\'s', async ({ browser }) => {
  const session = await newAccount('join');
  const id = await newProject(session, 'Switch', { 'main.tex': doc('Main text.'), 'other.tex': doc('Other text.') });
  const { page, gate } = await slowGuest(browser, session, id, true);
  await expect(content(page)).toHaveAttribute('contenteditable', 'true');
  await expect(content(page)).toContainText('Main text.');

  for (const [name, own, not] of [['other.tex', 'Other text.', 'Main text.'], ['main.tex', 'Main text.', 'Other text.'], ['other.tex', 'Other text.', 'Main text.']]) {
    gate.open = false;
    await page.locator('.tree-label', { hasText: name }).first().click();
    await expect(connecting(page)).toBeVisible();
    await expect(content(page)).toContainText(own);
    await expect(content(page)).not.toContainText(not);
    await expect(content(page)).toHaveAttribute('contenteditable', 'false');
    gate.open = true;
    await expect(content(page)).toHaveAttribute('contenteditable', 'true');
    await expect(content(page)).toContainText(own);
  }
  await content(page).getByText('Other text.').click();
  await page.keyboard.press('End');
  await page.keyboard.type(' More.');
  await expect.poll(() => saved(session, id, 'other.tex'), { timeout: 15_000 }).toBe(doc('Other text. More.'));
  expect(await saved(session, id)).toBe(doc('Main text.'));
});
