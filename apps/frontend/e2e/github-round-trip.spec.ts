import { expect, test } from '@playwright/test';
import type { Page } from '@playwright/test';
import { newAccount, signIn } from './helpers';
import { connectGitHub, importFromGitHub, onGitHub, pushElsewhere } from './github';

// The workflow the GitHub link was asked for (#236): an analysis on a computer writes a table and a figure, the paper is
// written here, and both end up in one repository. Pulling while someone types is in github-pull.spec.ts.
test.skip(!process.env.E2E_GITHUB, 'set E2E_GITHUB=1 with fake-github running');

const PNG = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAAEUlEQVR4nGM4oaGBFTEMLQkAgl1GAWqNFmsAAAAASUVORK5CYII=', 'base64');
const PAPER = `\\documentclass{article}
\\usepackage{graphicx}
\\begin{document}
Introduction.

\\input{results}

\\includegraphics[width=2cm]{fig1.png}

Conclusion.
\\end{document}
`;
const panel = (page: Page) => page.getByTestId('github-panel');
const press = (page: Page, name: string) => panel(page).getByRole('button', { name, exact: true }).click();
const editorText = (page: Page) => page.locator('.cm-content').innerText();

/** Type at the end of the line that reads `line`. */
async function typeAfter(page: Page, line: string, text: string) {
  await page.locator('.cm-line').filter({ hasText: new RegExp(`^${line}$`) }).click();
  await page.keyboard.press('End');
  await page.keyboard.type(text);
}

async function push(page: Page, message: string) {
  await press(page, 'Refresh');
  await page.getByLabel('What did you change?').fill(message);
  await press(page, 'Push');
  await expect(page.getByTestId('github-result')).toContainText('Pushed.');
}

test('results come from the computer, text goes back, and both sides can change at once', async ({ page }) => {
  test.setTimeout(120_000);
  const session = await newAccount('round-trip');
  await connectGitHub(session);
  const repo = `demo-user/${session.user.id}`;
  const analysis = { 'R/analysis.R': 'png("paper/fig1.png")\r\n', 'data/raw.csv': 'x\n1\n', 'README.md': 'How to run it\n' };
  await pushElsewhere(repo, { ...analysis, 'paper/main.tex': PAPER, 'paper/results.tex': 'Not run yet.\n' });
  const id = await importFromGitHub(session, repo, 'paper');
  await signIn(page, session);
  await page.goto(`/editor/${id}`);
  await page.waitForSelector('.cm-editor');
  await page.getByRole('button', { name: 'GitHub', exact: true }).click();

  // 1. R writes a table and a figure; after a pull the compiled PDF shows both.
  await pushElsewhere(repo, { 'paper/results.tex': 'The estimate is 7.31.\n', 'paper/fig1.png': PNG });
  await press(page, 'Refresh');
  await press(page, 'Pull');
  await expect(page.getByTestId('github-result')).toContainText('Added: fig1.png');
  const pdf = page.waitForResponse((res) => /\/api\/jobs\/[^/]+\/pdf/.test(res.url()), { timeout: 60_000 });
  await page.getByRole('banner').getByRole('button', { name: /^Compile PDF/ }).click();
  expect((await (await pdf).body()).toString('latin1')).toMatch(/\/Subtype\s*\/Image/);
  await expect(page.locator('.pdf-preview, .pdf-panel').first()).toContainText('7.31');

  // 2. Text written here reaches the computer as exactly that change.
  const before = await onGitHub(repo);
  await typeAfter(page, 'Introduction\\.', ' We ran a study.');
  await push(page, 'Write the introduction');
  let there = await onGitHub(repo);
  const written = PAPER.replace('Introduction.', 'Introduction. We ran a study.');
  expect(there.message).toBe('Write the introduction');
  expect(there.files).toEqual({ ...before.files, 'paper/main.tex': written });
  expect(there.files).toMatchObject(analysis); // outside the folder: untouched

  // 3. Different lines changed on both sides are combined…
  await pushElsewhere(repo, { 'paper/main.tex': written.replace('width=2cm', 'width=4cm') });
  await typeAfter(page, 'Conclusion\\.', ' It works.');
  await press(page, 'Refresh');
  await press(page, 'Pull');
  await expect(page.getByTestId('github-result')).toContainText('Combined with your changes: main.tex');
  await expect.poll(() => editorText(page)).toContain('width=4cm');
  await push(page, 'Write the conclusion');
  there = await onGitHub(repo);
  const combined = written.replace('width=2cm', 'width=4cm').replace('Conclusion.', 'Conclusion. It works.');
  expect(there.files['paper/main.tex']).toBe(combined);

  // …and the same line is a choice. The text not chosen is still in Versions.
  await pushElsewhere(repo, { 'paper/main.tex': combined.replace('It works.', 'It works. Theirs.') });
  await typeAfter(page, 'Conclusion\\. It works\\.', ' Mine.');
  await press(page, 'Refresh');
  await press(page, 'Pull');
  const dialog = page.getByRole('dialog', { name: 'Changed here and on GitHub' });
  await expect(dialog).toContainText('Mine.');
  await expect(dialog).toContainText('Theirs.');
  await dialog.getByRole('button', { name: "Use GitHub's" }).click();
  await dialog.getByRole('button', { name: 'Apply' }).click();
  await expect.poll(() => editorText(page)).toContain('It works. Theirs.');
  const saved = /version #(\d+)/.exec(await page.getByTestId('github-result').innerText())?.[1];
  await page.getByRole('button', { name: 'Versions', exact: true }).click();
  await page.getByText(`#${saved}`, { exact: true }).first().click();
  await page.getByRole('button', { name: /^Compare/ }).first().click();
  await expect(page.getByRole('dialog')).toContainText('Mine.');
});
