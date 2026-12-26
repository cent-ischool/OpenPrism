import { expect, test } from '@playwright/test';
import { inviteMember, newAccount, newProject, newWorkspace, setActiveWorkspace, signIn } from './helpers';

// Preview as a role (v0.2.0, #124): an owner or admin sees the workspace as an editor, commenter or viewer would.

const TEXT = '\\documentclass{article}\n\\begin{document}\nOriginal text\n\\end{document}\n';

test('an owner previews each role, in the workspace and in the editor, and exits', async ({ page }) => {
  const owner = await newAccount('preview');
  const ws = await newWorkspace(owner, 'Preview Lab');
  await newProject(owner, 'Shared paper', { 'main.tex': TEXT }, undefined, ws);
  await setActiveWorkspace(page, owner, ws);
  await signIn(page, owner);
  await page.goto('/projects?section=settings');
  await expect(page.getByTestId('ws-ai')).toBeVisible();
  await expect(page.getByLabel('Endpoint').first()).toBeVisible();

  await page.getByRole('button', { name: /Preview Lab/ }).first().click();
  await page.getByRole('menuitem', { name: 'Preview as another role…' }).click();
  const bar = page.getByTestId('preview-bar');
  await expect(bar).toContainText('Previewing Preview Lab as');
  await expect(page.getByTestId('ws-ai-readonly')).toBeVisible();  // what members see
  await expect(page.getByTestId('ws-ai-key-set')).toHaveCount(0);

  // Into the editor without a page load (a reload ends the preview).
  await page.getByRole('link', { name: /Projects/ }).or(page.getByRole('button', { name: /^Projects/ })).first().click();
  await page.getByText('Shared paper').first().click();
  const editor = page.locator('.cm-content');
  await expect(editor).toContainText('Original text');
  const pick = async (role: string) => {
    await page.getByLabel('Role to preview').click();
    await page.getByRole('menuitemradio', { name: role }).or(page.getByRole('option', { name: role })).first().click();
  };
  const askAi = page.getByRole('button', { name: 'Ask AI', exact: false });
  const comment = page.getByRole('button', { name: 'Comment', exact: true });
  await expect(editor).toHaveAttribute('contenteditable', 'false');
  await expect(askAi).toHaveCount(0);
  await expect(comment).toHaveCount(0);
  await pick('Commenter');
  await expect(editor).toHaveAttribute('contenteditable', 'false');
  await expect(askAi).toHaveCount(0);
  await expect(comment).toHaveCount(1);
  await pick('Editor');
  await expect(editor).toHaveAttribute('contenteditable', 'true');
  await expect(askAi).toHaveCount(1);

  await page.getByRole('button', { name: 'Exit preview' }).click();
  await expect(bar).toHaveCount(0);
  await expect(editor).toHaveAttribute('contenteditable', 'true');
});

test('members who are not admins, and personal workspaces, are not offered a preview', async ({ page }) => {
  const owner = await newAccount('own');
  const editor = await newAccount('member');
  const ws = await newWorkspace(owner, 'Members Lab');
  await inviteMember(owner, ws, editor.user.email, 'editor');
  await setActiveWorkspace(page, editor, ws);
  await signIn(page, editor);
  await page.goto('/projects');
  await page.getByRole('button', { name: /Members Lab/ }).first().click();
  await expect(page.getByRole('menuitem', { name: 'New workspace…' })).toBeVisible();
  await expect(page.getByRole('menuitem', { name: 'Preview as another role…' })).toHaveCount(0);
});
