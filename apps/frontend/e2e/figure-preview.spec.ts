import { expect, test } from '@playwright/test';
import type { Page } from '@playwright/test';
import { newAccount, newProject, signIn } from './helpers';

// An image picked in the file tree stays in the preview, also when the document does not include it (#300): that is what
// someone looks at who has just uploaded a figure and is about to write the line for it.

const svg = '<svg xmlns="http://www.w3.org/2000/svg" width="40" height="40"><rect width="40" height="40"/></svg>';
const tex = (body: string) => `\\documentclass{article}\n\\begin{document}\n${body}\n\\end{document}\n`;
const FILES = {
  'main.tex': tex('Hello. \\includegraphics{used.svg}'), 'other.tex': tex('Other. \\includegraphics{second.svg}'),
  'used.svg': svg, 'second.svg': svg, 'loose.svg': svg
};
const figure = (page: Page) => page.locator('.figure-display img');
const file = (page: Page, name: string) => page.locator('.tree-label', { hasText: name }).first();

test.setTimeout(60_000);

async function open(page: Page) {
  const session = await newAccount('figure');
  const id = await newProject(session, 'Figures', FILES);
  await signIn(page, session);
  await page.goto(`/editor/${id}`);
  await expect(page.locator('.cm-content')).toContainText('Hello.');
}
/** Type, and wait until the editor has worked out the document's figures again (300 ms after the last key). */
async function type(page: Page, text: string) {
  await page.locator('.cm-content').getByText('Hello.').click();
  await page.keyboard.type(text);
  await page.waitForTimeout(1200);
}

test('a picked image that the document does not include stays while the person types', async ({ page }) => {
  await open(page);
  await file(page, 'loose.svg').click(); // at once: reading the project's files, just after opening, must not drop it either
  await page.waitForTimeout(1200);
  await expect(figure(page)).toHaveAttribute('alt', 'loose.svg');
  await type(page, 'x');
  await expect(figure(page)).toHaveAttribute('alt', 'loose.svg');
  await type(page, ' \\includegraphics{second.svg} '); // the document's own list of figures changes too
  await expect(figure(page)).toHaveAttribute('alt', 'loose.svg');
});

test('opening another .tex file shows its figures again, and a deleted image is not kept', async ({ page }) => {
  await open(page);
  await file(page, 'loose.svg').click();
  await expect(figure(page)).toHaveAttribute('alt', 'loose.svg');
  await file(page, 'other.tex').click();
  await expect(figure(page)).toHaveAttribute('alt', 'second.svg');

  await file(page, 'loose.svg').click();
  await expect(figure(page)).toHaveAttribute('alt', 'loose.svg');
  page.once('dialog', (dialog) => void dialog.accept()); // "Delete loose.svg?"
  await page.locator('.tree-row', { has: page.locator('.tree-label', { hasText: 'loose.svg' }) }).click({ button: 'right' });
  await page.getByRole('menuitem', { name: /Delete/ }).click();
  await expect(figure(page)).toHaveAttribute('alt', 'second.svg');
});
