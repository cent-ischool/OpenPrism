import { expect, test } from '@playwright/test';
import { newAccount, newProject, signIn } from './helpers';

test('undo after opening another file does not bring the first file\'s text into it', async ({ page }) => {
  const session = await newAccount('undo');
  const id = await newProject(session, 'Undo', { 'main.tex': 'Text of main.\n', 'other.tex': 'Text of other.\n' });
  await signIn(page, session);
  await page.goto(`/editor/${id}`);
  const editor = page.locator('.cm-content');
  await expect(editor).toContainText('Text of main.');
  await page.locator('.tree-row').filter({ hasText: 'other.tex' }).first().click();
  await expect(editor).toContainText('Text of other.');

  await editor.click();
  await page.keyboard.press('Control+End');
  await page.keyboard.type('typed');
  for (let i = 0; i < 4; i += 1) await page.keyboard.press('Control+z');
  await expect(editor).not.toContainText('typed'); // the person's own edit is undone
  await expect(editor).toContainText('Text of other.'); // and nothing before it
});
