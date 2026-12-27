import { expect, test } from '@playwright/test';
import type { Page } from '@playwright/test';
import { inviteMember, latestMail, mailLink, newAccount, newWorkspace, setActiveWorkspace, signIn } from './helpers';
import type { Session } from './helpers';

// Commenting: select text, comment, see it highlighted; another member (a commenter) sees it, replies, resolves.

const base = () => process.env.E2E_BASE_URL || 'http://localhost:5173';
const DOC = 'Intro line.\nThe method is novel.\nResults follow.\n';

async function sharedProject() {
  const owner = await newAccount('cmt-own');
  const commenter = await newAccount('cmt-com');
  const viewer = await newAccount('cmt-view');
  const ws = await newWorkspace(owner, 'Comment Lab');
  await inviteMember(owner, ws, commenter.user.email, 'commenter');
  await inviteMember(owner, ws, viewer.user.email, 'viewer');
  const headers = { 'content-type': 'application/json', authorization: `Bearer ${owner.access}` };
  const project = await (await fetch(`${base()}/api/projects`, { method: 'POST', headers, body: JSON.stringify({ name: 'Paper', workspaceId: ws }) })).json() as { id: string };
  await fetch(`${base()}/api/projects/${project.id}/file`, { method: 'PUT', headers, body: JSON.stringify({ path: 'main.tex', content: DOC }) });
  return { owner, commenter, viewer, ws, id: project.id };
}

async function open(page: Page, session: Session, ws: string, id: string) {
  await setActiveWorkspace(page, session, ws);
  await signIn(page, session);
  await page.goto(`/editor/${id}`);
  await page.waitForSelector('.cm-editor');
  await expect(page.locator('.cm-content')).toContainText('The method is novel.');
}

async function selectLine(page: Page, text: string) {
  await page.locator('.cm-content').getByText(text).click();
  await page.keyboard.press('Home');
  await page.keyboard.press('Shift+End');
}

const highlight = (page: Page) => page.locator('.cm-comment-range');
const threads = (page: Page) => page.getByTestId('comment-thread');

test('comment on a selection, highlighted; a commenter sees it, replies, and resolves it', async ({ page, browser }) => {
  const { owner, commenter, ws, id } = await sharedProject();
  await open(page, owner, ws, id);
  await selectLine(page, 'The method is novel.');
  await page.keyboard.press('Control+Alt+m');
  await page.getByLabel('Add a comment').fill('Is it really novel?');
  await page.getByRole('button', { name: 'Comment', exact: true }).last().click();
  await expect(threads(page)).toHaveCount(1);
  await expect(highlight(page)).toHaveText('The method is novel.');

  const ctx = await browser.newContext();
  const other = await ctx.newPage();
  await open(other, commenter, ws, id);
  await expect(highlight(other)).toHaveText('The method is novel.');
  await expect(other.locator('.cm-content')).toHaveAttribute('contenteditable', 'false'); // commenters cannot edit
  await highlight(other).click(); // opens the thread
  const thread = threads(other).first();
  await expect(thread).toContainText('Is it really novel?');
  await thread.getByLabel('Reply').fill('Yes: see section 3.');
  await thread.getByRole('button', { name: 'Reply' }).click();
  await expect(thread).toContainText('Yes: see section 3.');

  // the owner's open panel picks the reply up by itself (it refreshes every 15 s)
  await expect(threads(page).first()).toContainText('Yes: see section 3.', { timeout: 25_000 });

  await thread.getByRole('button', { name: 'Resolve' }).click();
  await expect(highlight(other)).toHaveCount(0);
  await other.getByRole('button', { name: /Show resolved/ }).click();
  await threads(other).first().getByRole('button', { name: 'Reopen' }).click();
  await expect(highlight(other)).toHaveText('The method is novel.');
  await ctx.close();
});

test('typing above a commented range keeps the highlight on the same words', async ({ page }) => {
  const { owner, ws, id } = await sharedProject();
  await open(page, owner, ws, id);
  await selectLine(page, 'Results follow.');
  await page.getByRole('button', { name: 'Comment', exact: true }).first().click();
  await page.getByLabel('Add a comment').fill('Which results?');
  await page.getByRole('button', { name: 'Comment', exact: true }).last().click();
  await expect(highlight(page)).toHaveText('Results follow.');
  await page.locator('.cm-content').getByText('Intro line.').click();
  await page.keyboard.press('Home');
  await page.keyboard.type('A brand new first line.\n');
  await expect(highlight(page)).toHaveText('Results follow.');
  await page.waitForTimeout(800); // after the re-placement too
  await expect(highlight(page)).toHaveText('Results follow.');
});

test('viewers read comments but get no comment controls', async ({ page }) => {
  const { owner, viewer, ws, id } = await sharedProject();
  await fetch(`${base()}/api/projects/${id}/comments`, {
    method: 'POST', headers: { 'content-type': 'application/json', authorization: `Bearer ${owner.access}` },
    body: JSON.stringify({ path: 'main.tex', from: DOC.indexOf('novel'), to: DOC.indexOf('novel') + 5, quote: 'novel', prefix: '', suffix: '', body: 'A note for everyone.' })
  });
  await open(page, viewer, ws, id);
  await expect(page.getByRole('button', { name: 'Comment', exact: true })).toHaveCount(0);
  await expect(highlight(page)).toHaveText('novel');
  await page.getByRole('button', { name: 'Comments', exact: true }).click();
  await expect(threads(page).first()).toContainText('A note for everyone.');
  await expect(threads(page).first().getByLabel('Reply')).toHaveCount(0);
  await expect(threads(page).first().getByRole('button', { name: 'Resolve' })).toHaveCount(0);
});

test('each open thread has a gutter marker that opens it', async ({ page }) => {
  const { owner, ws, id } = await sharedProject();
  const add = (quote: string, body: string) => fetch(`${base()}/api/projects/${id}/comments`, {
    method: 'POST', headers: { 'content-type': 'application/json', authorization: `Bearer ${owner.access}` },
    body: JSON.stringify({ path: 'main.tex', from: DOC.indexOf(quote), to: DOC.indexOf(quote) + quote.length, quote, prefix: '', suffix: '', body })
  });
  await add('method', 'Which method?');
  await add('novel', 'Is it novel?');
  await add('Results', 'What results?');
  await open(page, owner, ws, id);
  const markers = page.locator('.cm-comment-marker');
  await expect(markers).toHaveCount(3);
  const y = async (loc: ReturnType<Page['locator']>) => Math.round((await loc.boundingBox())!.y / 4);
  expect(await y(markers.nth(0))).toBe(await y(markers.nth(1)));           // two threads on one line, side by side
  await expect(markers.nth(2)).toHaveAttribute('title', /What results\?/);
  await markers.nth(2).click();
  await expect(page.locator('.comment-thread.is-focused')).toContainText('What results?');

  // The marker follows its line, and goes when the thread is resolved.
  await page.locator('.cm-content').getByText('Intro line.').click();
  await page.keyboard.press('Home');
  const before = (await markers.nth(2).boundingBox())!.y;
  await page.keyboard.type('One more line.\n');
  await expect.poll(async () => (await markers.nth(2).boundingBox())!.y).toBeGreaterThan(before + 5);
  await page.locator('.comment-thread.is-focused').getByRole('button', { name: 'Resolve' }).click();
  await expect(markers).toHaveCount(2);
});

test('the panel follows the text in the editor, not the older saved file', async ({ page }) => {
  const { owner, ws, id } = await sharedProject();
  await open(page, owner, ws, id);
  // Saves never arrive, so the server keeps placing threads in the old text; waits are shorter than the panel's refresh.
  await page.route(/\/file$/, (route) => (route.request().method() === 'PUT' ? route.fulfill({ json: { ok: true } }) : route.continue()));
  await page.locator('.cm-content').getByText('Intro line.').click();
  await page.keyboard.press('Home');
  await page.keyboard.type('Just typed.\n');
  await selectLine(page, 'Just typed.');
  await page.keyboard.press('Control+Alt+m');
  await page.getByLabel('Add a comment').fill('Fresh text');
  await page.getByRole('button', { name: 'Comment', exact: true }).last().click();
  await expect(threads(page)).toHaveCount(1);
  await page.waitForTimeout(500);
  await expect(page.getByText('Text no longer found')).toHaveCount(0);

  await selectLine(page, 'Just typed.');
  await page.keyboard.press('Delete');
  await expect(page.getByText('Text no longer found')).toHaveCount(1, { timeout: 3000 });
  await page.keyboard.press('Control+z');
  await expect(page.getByText('Text no longer found')).toHaveCount(0, { timeout: 3000 });
});

type Shared = Awaited<ReturnType<typeof sharedProject>>;

/** Comment through the API as `who`, on `quote` in `path`. */
async function addComment(p: Shared, who: Session, quote: string, body: string, path = 'main.tex', text = DOC) {
  const from = text.indexOf(quote);
  const res = await fetch(`${base()}/api/projects/${p.id}/comments`, {
    method: 'POST', headers: { 'content-type': 'application/json', authorization: `Bearer ${who.access}` },
    body: JSON.stringify({ path, from, to: from + quote.length, quote, prefix: '', suffix: '', body })
  });
  return (await res.json() as { thread: { id: string } }).thread.id;
}

test('unread comments are counted in the rail until they have been on screen', async ({ page }) => {
  const p = await sharedProject();
  await fetch(`${base()}/api/projects/${p.id}/file`, {
    method: 'PUT', headers: { 'content-type': 'application/json', authorization: `Bearer ${p.owner.access}` },
    body: JSON.stringify({ path: 'intro.tex', content: 'Second file.\n' })
  });
  await addComment(p, p.commenter, 'novel', 'Is it?');
  await addComment(p, p.commenter, 'Results', 'Which?');
  await addComment(p, p.commenter, 'Second', 'And here.', 'intro.tex', 'Second file.\n');
  await addComment(p, p.owner, 'Intro', 'My own note.');
  await open(page, p.owner, p.ws, p.id);
  const count = page.getByTestId('comments-unread');
  await expect(count).toHaveText('3');

  await page.getByRole('button', { name: 'Comments', exact: true }).click();
  await expect(threads(page)).toHaveCount(3);
  await expect(threads(page).getByText('New', { exact: true })).toHaveCount(2); // still marked while the panel is open
  await expect(count).toHaveText('1');
  await page.getByRole('button', { name: 'New in other files: 1' }).click();
  await expect(threads(page)).toHaveCount(4);
  await expect(count).toHaveCount(0);

  await page.reload();
  await expect(page.locator('.cm-content')).toContainText('The method is novel.');
  await expect(highlight(page).first()).toBeVisible(); // comments are loaded
  await expect(count).toHaveCount(0);
});

test('mentioning someone completes the name, mails them, and the link opens the thread', async ({ page, browser }) => {
  const p = await sharedProject();
  const name = p.commenter.user.email.split('@')[0];
  await open(page, p.owner, p.ws, p.id);
  await selectLine(page, 'The method is novel.');
  await page.keyboard.press('Control+Alt+m');
  const box = page.getByLabel('Add a comment');
  await box.click();
  await page.keyboard.type('Please check @cmt-');
  await expect(page.getByRole('listbox', { name: 'People to mention' }).getByRole('option')).toHaveCount(2); // not oneself
  await page.keyboard.type('com');
  await expect(page.getByRole('option')).toHaveText([name]);
  await page.keyboard.press('Enter');
  await expect(box).toHaveValue(`Please check @${name} `);
  await expect(page.getByRole('listbox')).toHaveCount(0);
  await page.keyboard.type('today');
  await page.getByRole('button', { name: 'Comment', exact: true }).last().click();
  await expect(threads(page)).toHaveCount(1);

  // Verified accounts only: this one confirms its address with the mailed link first, and is then mentioned again.
  const ctx = await browser.newContext();
  const other = await ctx.newPage();
  await other.goto(mailLink((await latestMail(p.commenter.user.email, { subject: /verify|confirm/i })).text));
  await expect(other.getByText(/verified|confirmed/i).first()).toBeVisible();
  await threads(page).first().getByLabel('Reply').fill(`@${name} once more`);
  await threads(page).first().getByRole('button', { name: 'Reply' }).click();
  const mail = await latestMail(p.commenter.user.email, { subject: /mentioned you in Paper/ });
  expect(mail.text).toContain('once more');

  await setActiveWorkspace(other, p.commenter, p.ws);
  await signIn(other, p.commenter);
  await other.goto(mailLink(mail.text));
  await expect(other.locator('.comment-thread.is-focused')).toContainText('once more');
  await expect(other).toHaveURL(new RegExp(`/editor/${p.id}$`));
  await ctx.close();
});

test('the mailed link opens a comment in another file, also a resolved one', async ({ page }) => {
  const p = await sharedProject();
  const headers = { 'content-type': 'application/json', authorization: `Bearer ${p.owner.access}` };
  await fetch(`${base()}/api/projects/${p.id}/file`, { method: 'PUT', headers, body: JSON.stringify({ path: 'intro.tex', content: 'Second file.\n' }) });
  const id = await addComment(p, p.commenter, 'Second', 'Settled now.', 'intro.tex', 'Second file.\n');
  await fetch(`${base()}/api/projects/${p.id}/comments/${id}`, { method: 'PATCH', headers, body: JSON.stringify({ resolved: true }) });
  // The main file is empty and slow, so its arrival changes nothing on screen: the link must not depend on that.
  await fetch(`${base()}/api/projects/${p.id}/file`, { method: 'PUT', headers, body: JSON.stringify({ path: 'main.tex', content: '' }) });
  await page.route(/\/file\?path=main\.tex/, async (route) => { await new Promise((r) => setTimeout(r, 1000)); await route.continue(); });
  await setActiveWorkspace(page, p.owner, p.ws);
  await signIn(page, p.owner);
  await page.goto(`/editor/${p.id}?comment=${id}`);
  await expect(page.locator('.cm-content')).toContainText('Second file.');
  await expect(page.locator('.comment-thread.is-focused')).toContainText('Settled now.');
});

test('the daily summary can be turned off on the account page', async ({ page }) => {
  await signIn(page, await newAccount('cmt-mail'));
  await page.goto('/account');
  const box = page.getByLabel(/Also send me new comments/);
  await expect(box).toBeChecked();
  const saved = page.waitForResponse((r) => r.url().endsWith('/api/comments/settings') && r.request().method() === 'PUT');
  await box.uncheck();
  await saved;
  await page.reload();
  await expect(box).toBeEnabled();
  await expect(box).not.toBeChecked();
});
