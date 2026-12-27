import { expect, test } from '@playwright/test';
import type { Page } from '@playwright/test';
import { inviteMember, latestMail, newAccount, newProject, newSuperuser, newWorkspace, setActiveWorkspace } from './helpers';
import type { Session } from './helpers';

// Viewing the app as someone else (v0.2.0, #119-#123, #125): started in the admin, read-only, visible, over when stopped.

const TEXT = '\\documentclass{article}\n\\begin{document}\nOriginal text\n\\end{document}\n';

async function adminSignIn(page: Page) {
  const root = await newSuperuser('viewer');
  await page.goto('/admin/login/');
  await page.getByLabel('Email:').fill(root.email);
  await page.getByLabel('Password:').fill(root.password);
  await page.getByRole('button', { name: /log in/i }).click();
  await expect(page.getByRole('heading', { name: 'Site administration' })).toBeVisible();
  return root;
}

/** From the person's page in the admin to the app as them; returns the new tab. */
async function viewAs(page: Page, person: Session, reason = 'e2e check'): Promise<Page> {
  await page.goto(`/admin/accounts/user/${person.user.id}/change/`);
  await page.getByRole('link', { name: 'View as this person' }).click();
  await page.getByLabel('Reason:').fill(reason);
  const opened = page.waitForEvent('popup');
  await page.getByRole('button', { name: 'Open the app as this person' }).click();
  const tab = await opened;
  await expect(tab.getByTestId('viewing-bar')).toContainText(`Viewing as ${person.user.email}`);
  return tab;
}

test('a superadmin views as a person: sees their projects, changes nothing, stops, and the person is told', async ({ page }) => {
  const ann = await newAccount('ann');
  const projectId = await newProject(ann, 'Ann paper', { 'main.tex': TEXT });
  const root = await adminSignIn(page);
  const tab = await viewAs(page, ann, 'cannot see the PDF');
  await expect(tab).toHaveURL(/\/projects$/);                     // the code is not in the address
  await expect(tab.getByText('Ann paper')).toBeVisible();

  const mail = await latestMail(ann.user.email, { subject: /administrator viewed/ });
  expect(mail.text).toContain(root.email);
  expect(mail.text).toContain('cannot see the PDF');

  // The editor shows the text and refuses typing, saving and compiling; no live-editing connection is made.
  const writes: string[] = [];
  const sockets: string[] = [];
  tab.on('request', (r) => { if (r.url().includes('/api/') && r.method() !== 'GET') writes.push(`${r.method()} ${new URL(r.url()).pathname}`); });
  tab.on('websocket', (ws) => { if (ws.url().includes('/api/collab')) sockets.push(ws.url()); });
  await tab.goto(`/editor/${projectId}`);
  await expect(tab.getByTestId('viewing-bar')).toBeVisible();
  const editor = tab.locator('.cm-content');
  await expect(editor).toContainText('Original text');
  await expect(editor).toHaveAttribute('contenteditable', 'false');
  await editor.click();
  await tab.keyboard.type('HACKED');
  await tab.getByRole('button', { name: /^Compile PDF/ }).first().click();
  await expect(tab.getByText('You are only viewing: nothing can be changed.').first()).toBeVisible();
  await expect(editor).not.toContainText('HACKED');
  await tab.waitForTimeout(2500);                                 // longer than any autosave delay
  expect(writes.filter((w) => w !== 'POST /api/url-token')).toEqual([]);
  expect(sockets).toEqual([]);

  // A reload keeps viewing (it must never turn into the superadmin's own account).
  await tab.reload();
  await expect(tab.getByTestId('viewing-bar')).toContainText(ann.user.email);

  // Requests still under way when it stops are refused; that must not turn "you stopped" into "it ran out".
  await tab.route('**/api/projects', async (route) => { await new Promise((r) => setTimeout(r, 300)); await route.continue(); });
  await tab.goto('/projects');
  await tab.getByRole('button', { name: 'Stop viewing' }).click();
  await expect(tab.getByTestId('view-as-page')).toContainText('You stopped viewing this account.');
  await tab.goto('/projects');
  await expect(tab.getByText('Ann paper')).toHaveCount(0);

  await page.goto('/admin/accounts/viewassession/');
  const row = page.getByRole('row').filter({ hasText: ann.user.email });
  await expect(row).toContainText(root.email);
  await expect(row).toContainText('Stopped');
});

test('credentials are not shown, and an invite link does not work in a viewing tab', async ({ page }) => {
  const ann = await newAccount('keys');
  await adminSignIn(page);
  const tab = await viewAs(page, ann);
  await tab.goto('/account');
  await expect(tab.getByTestId('account-viewing')).toBeVisible();
  for (const name of ['Change password', 'Passkeys', 'Two-factor authentication', 'Delete account', 'Recent sign-ins']) {
    await expect(tab.getByRole('heading', { name }), name).toHaveCount(0);
  }
  await tab.goto('/collab?token=op2.whatever');
  await expect(tab).toHaveURL(/\/projects$/);
  await expect(tab.getByTestId('viewing-bar')).toBeVisible();
});

test('a used link and a session ended elsewhere say so instead of showing another account', async ({ page }) => {
  const ann = await newAccount('ends');
  await adminSignIn(page);
  const tab = await viewAs(page, ann);
  // Let the page finish first: a request of its own that fails would make it leave just as the reload below starts.
  await tab.waitForLoadState('networkidle');
  await tab.evaluate(async () => {                                // ended on the server, as if it had run out
    const { access } = JSON.parse(window.sessionStorage.getItem('openprism-view-as')!);
    await fetch('/api/admin/impersonate', { method: 'DELETE', headers: { authorization: `Bearer ${access}` } });
  });
  await tab.reload();
  await expect(tab.getByTestId('view-as-page')).toContainText('has run out, or it was ended');
  await tab.goto('/view-as#not-a-code');
  await expect(tab.getByRole('alert')).toContainText('expired or was already used');
});

for (const role of ['Viewer', 'Commenter', 'Editor']) {
  test(`viewing as a ${role} shows what a ${role} sees`, async ({ page }) => {
    const owner = await newAccount('own');
    const person = await newAccount(role.toLowerCase());
    const ws = await newWorkspace(owner, `Lab ${role}`);
    await inviteMember(owner, ws, person.user.email, role.toLowerCase());
    const projectId = await newProject(owner, 'Shared paper', { 'main.tex': TEXT }, undefined, ws);
    await adminSignIn(page);
    const tab = await viewAs(page, person);
    await setActiveWorkspace(tab, person, ws);
    await tab.goto(`/editor/${projectId}`);
    await expect(tab.locator('.cm-content')).toContainText('Original text');
    await expect(tab.getByRole('button', { name: 'Ask AI', exact: false })).toHaveCount(role === 'Editor' ? 1 : 0);
    await expect(tab.getByRole('button', { name: 'Comment', exact: true })).toHaveCount(role === 'Viewer' ? 0 : 1);
  });
}
