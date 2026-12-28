import { expect, test } from '@playwright/test';
import type { Page } from '@playwright/test';
import { inviteMember, newAccount, newProject, newWorkspace, setActiveWorkspace, signIn } from './helpers';
import type { Session } from './helpers';
import { TOKEN, connectGitHub, importFromGitHub, onGitHub, projectApi, pushElsewhere } from './github';

// Needs the stack pointed at the stand-in for GitHub: see CLAUDE.md, "GitHub". CI sets E2E_GITHUB.
test.skip(!process.env.E2E_GITHUB, 'set E2E_GITHUB=1 with fake-github running');

const doc = (first: string, last: string) => `\\documentclass{article}\n\\begin{document}\n${first}\n\\section{Middle}\nmiddle\n${last}\n\\end{document}\n`;
const editorText = (page: Page) => page.locator('.cm-content').innerText();
const panel = (page: Page) => page.getByTestId('github-panel');
const state = (page: Page) => page.getByTestId('github-state');

async function openPanel(page: Page, id: string) {
  await page.goto(`/editor/${id}`);
  await page.waitForSelector('.cm-editor');
  const tool = page.getByRole('button', { name: 'GitHub', exact: true });
  if ((await tool.getAttribute('aria-pressed')) !== 'true') await tool.click(); // a second visit finds it open
  await expect(panel(page)).toBeVisible();
}

async function linked(prefix: string): Promise<{ session: Session; repo: string; id: string }> {
  const session = await newAccount(prefix);
  await connectGitHub(session);
  const repo = `demo-user/${session.user.id}`;
  await pushElsewhere(repo, { 'paper/main.tex': doc('first', 'last'), 'paper/notes.tex': 'notes\n', 'R/run.R': 'x' });
  return { session, repo, id: await importFromGitHub(session, repo, 'paper') };
}

test('new project from GitHub: choose repository and folder, and hear what was left out', async ({ page }) => {
  const session = await newAccount('gh-new');
  await signIn(page, session);
  await page.goto('/projects');
  const open = async () => {
    await page.getByRole('button', { name: 'Import project' }).first().click();
    await page.getByRole('button', { name: 'Choose a repository…' }).click();
  };
  await open();
  await expect(page.getByRole('dialog')).toContainText('Connect your GitHub account first.');
  await page.getByRole('link', { name: 'Go to your account' }).click();
  await page.getByLabel('GitHub token').fill(TOKEN);
  await page.getByLabel('GitHub token').press('Enter');
  await expect(page.getByTestId('github-account')).toBeVisible();

  const repo = `demo-user/${session.user.id}`;
  await pushElsewhere(repo, {
    'paper/main.tex': doc('from GitHub', 'last'), 'R/run.R': 'x',
    'paper/data.pdf': 'version https://git-lfs.github.com/spec/v1\noid sha256:aa\nsize 1\n'
  });
  await page.goto('/projects');
  await open();
  const dialog = page.getByRole('dialog');
  const create = dialog.getByRole('button', { name: 'Create project' });
  await expect(create).toBeDisabled();
  await dialog.getByLabel('Repository').fill('demo-user/there-is-no-such');
  await expect(dialog.getByRole('alert')).toContainText('Not found on GitHub');
  await dialog.getByLabel('Repository').fill(`https://github.com/${repo}/tree/main`);
  await expect(create).toBeEnabled();
  await dialog.getByLabel('Folder').fill('papers');
  await create.click();
  await expect(dialog.getByRole('alert')).toContainText('The folder papers does not exist');
  await dialog.getByLabel('Folder').fill('paper');
  await expect(dialog.getByLabel('项目名称').or(dialog.getByLabel('Project name'))).toHaveAttribute('placeholder', 'paper');
  await create.click();
  await expect(dialog.getByTestId('github-skipped')).toContainText('data.pdf stored with Git LFS');
  await dialog.getByRole('button', { name: 'Open the project' }).click();
  await expect(page).toHaveURL(/\/editor\//);
  await expect.poll(() => editorText(page)).toContain('from GitHub');
});

test('pull into the open file keeps the caret; edit and push; both sides end up the same', async ({ page }) => {
  const { session, repo, id } = await linked('gh-sync');
  await signIn(page, session);
  await openPanel(page, id);
  await expect(state(page)).toHaveText('The project and GitHub are the same.');
  await expect(panel(page).getByRole('button', { name: /^(Pull|Push)$/ })).toHaveCount(0);

  // Typed and not saved yet, with the caret in the middle, when the pull starts.
  await page.locator('.cm-line').filter({ hasText: /^middle$/ }).click();
  await page.keyboard.press('End');
  await page.keyboard.type(' typed');
  await pushElsewhere(repo, { 'paper/main.tex': doc('first\n\\section{From R}', 'last'), 'paper/table.tex': 'T', 'paper/notes.tex': null });
  await panel(page).getByRole('button', { name: 'Refresh' }).click();
  await expect(state(page)).toHaveText('There are new commits on GitHub, and changes here.');
  await expect(page.getByTestId('github-changes')).toContainText('main.tex');
  await panel(page).getByRole('button', { name: 'Pull', exact: true }).click();
  await expect(page.getByTestId('github-result')).toContainText('The project as it was before is version #1');
  await expect(page.getByTestId('github-result')).toContainText('Combined with your changes: main.tex');
  await expect.poll(() => editorText(page)).toContain('From R');
  await expect(page.locator('.tree-row').filter({ hasText: 'table.tex' })).toBeVisible();
  await expect(page.locator('.tree-row').filter({ hasText: 'notes.tex' })).toHaveCount(0);
  await page.locator('.cm-content').focus();
  await page.keyboard.type(' again'); // where the caret was, four lines further down now
  await expect.poll(() => editorText(page)).toContain('middle typed again');
  await page.getByRole('button', { name: 'Outline', exact: true }).click();
  await expect(page.getByText('From R', { exact: true }).first()).toBeVisible();

  await panel(page).getByRole('button', { name: 'Refresh' }).click();
  await expect(state(page)).toHaveText('There are changes here that are not on GitHub.');
  const push = panel(page).getByRole('button', { name: 'Push', exact: true });
  await expect(push).toBeDisabled();
  await panel(page).getByLabel('What did you change?').fill('Reword the middle');
  await push.click();
  await expect(page.getByTestId('github-result')).toContainText('Pushed.');
  await expect(state(page)).toHaveText('The project and GitHub are the same.');
  const there = await onGitHub(repo);
  expect(there.message).toBe('Reword the middle');
  expect(there.files).toEqual({
    'paper/main.tex': doc('first\n\\section{From R}', 'last').replace('middle\n', 'middle typed again\n'), 'paper/table.tex': 'T', 'R/run.R': 'x'
  });
  await expect(page.getByTestId('github-last-sync')).toContainText(there.commit.slice(0, 7));
});

test('a conflict is said and changes nothing; a failed sync can be tried again', async ({ page }) => {
  const { session, repo, id } = await linked('gh-conflict');
  await pushElsewhere(repo, { 'paper/main.tex': doc('theirs', 'last') });
  await projectApi(session, id, '/file', { path: 'main.tex', content: doc('mine', 'last') }, 'PUT');
  await signIn(page, session);
  await openPanel(page, id);
  await page.route('**/github/pull', (route) => route.fulfill({ json: { ok: false, error: 'Could not reach GitHub. Try again in a moment.', code: 'unreachable' } }));
  await panel(page).getByRole('button', { name: 'Pull', exact: true }).click();
  await expect(panel(page).getByRole('alert')).toContainText('Could not reach GitHub');
  await page.unroute('**/github/pull');
  await page.locator('.cm-content').click();
  await page.keyboard.press('Control+End');
  await page.keyboard.type('% editable again');
  await panel(page).getByRole('button', { name: 'Pull', exact: true }).click();
  await expect(page.getByTestId('github-conflicts-dialog')).toContainText('main.tex');
  await page.keyboard.press('Escape');
  await expect(page.getByTestId('github-conflicts')).toContainText('main.tex');
  await expect.poll(() => editorText(page)).toContain('% editable again');
  expect(await editorText(page)).toContain('mine');
});

test('link and unlink an existing project', async ({ page }) => {
  const session = await newAccount('gh-link');
  const repo = `demo-user/${session.user.id}`;
  await pushElsewhere(repo, { 'paper/main.tex': 'same\n', 'paper/extra.tex': 'extra\n' });
  const id = await newProject(session, 'Existing', { 'main.tex': 'same\n' });
  await signIn(page, session);
  await openPanel(page, id);
  await expect(panel(page).getByRole('link', { name: 'Connect GitHub' })).toBeVisible();
  await connectGitHub(session);
  await openPanel(page, id);
  await panel(page).getByRole('button', { name: 'Link a repository…' }).click();
  const dialog = page.getByRole('dialog');
  await dialog.getByLabel('Repository').fill(repo);
  await expect(dialog.getByLabel('Folder')).toBeEnabled();
  await dialog.getByLabel('Folder').fill('paper');
  await dialog.getByRole('button', { name: 'Link', exact: true }).click();
  await expect(state(page)).toContainText('Pull once to compare both sides');
  await panel(page).getByRole('button', { name: 'Pull', exact: true }).click();
  await expect(page.getByTestId('github-result')).toContainText('Added: extra.tex');
  await panel(page).getByRole('button', { name: 'Unlink…' }).click();
  await page.getByRole('dialog').getByRole('button', { name: 'Unlink', exact: true }).click();
  await expect(panel(page)).toContainText('Not linked to GitHub');
  await expect(page.locator('.tree-row').filter({ hasText: 'extra.tex' })).toBeVisible();
});

test('a viewer sees the link and no Pull or Push; a guest does not see the tool', async ({ page, browser }) => {
  const owner = await newAccount('gh-owner');
  await connectGitHub(owner);
  const repo = `demo-user/${owner.user.id}`;
  await pushElsewhere(repo, { 'paper/main.tex': doc('first', 'last') });
  const workspace = await newWorkspace(owner, 'GitHub team');
  const id = await importFromGitHub(owner, repo, 'paper', workspace);
  const viewer = await newAccount('gh-viewer');
  await inviteMember(owner, workspace, viewer.user.email, 'viewer');
  await pushElsewhere(repo, { 'paper/main.tex': doc('newer', 'last') });
  await signIn(page, viewer);
  await setActiveWorkspace(page, viewer, workspace);
  await openPanel(page, id);
  await expect(panel(page)).toContainText(repo);
  await expect(panel(page)).toContainText('You can look at this project, not sync it.');
  await expect(panel(page).getByRole('button')).toHaveCount(0);

  const { token } = await projectApi(owner, id, '/collab/invite', { role: 'editor' }) as { token: string };
  const guest = await (await browser.newContext()).newPage();
  await guest.goto(`/collab?token=${encodeURIComponent(token)}`);
  await guest.waitForSelector('.cm-editor');
  await expect(guest.getByRole('button', { name: 'Versions', exact: true })).toBeVisible();
  await expect(guest.getByRole('button', { name: 'GitHub', exact: true })).toHaveCount(0);
  await guest.context().close();
});
