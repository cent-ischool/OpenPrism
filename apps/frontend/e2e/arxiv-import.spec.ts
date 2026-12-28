import { expect, test } from '@playwright/test';
import type { Page } from '@playwright/test';
import { newAccount, newProject, signIn } from './helpers';

// Importing a paper starts a job and polls it; no request stays open meanwhile (#142). The job is stubbed at the network,
// so arXiv is not asked for anything.

const JOB = '11111111-2222-4333-8444-555555555555';

async function openImport(page: Page) {
  await page.goto('/projects');
  await page.getByRole('button', { name: /^(Import project|导入项目)$/ }).first().click();
}

/** Answers the import with JOB, whose polls get `answers` in turn (the last one again and again). */
async function stubImport(page: Page, answers: Record<string, unknown>[]) {
  const bodies: Record<string, unknown>[] = [];
  const polls = { n: 0, hold: 0 };
  await page.route('**/api/projects/import-arxiv', (route) => {
    bodies.push(route.request().postDataJSON() as Record<string, unknown>);
    return route.fulfill({ json: { ok: true, jobId: JOB, status: 'queued' } });
  });
  await page.route(`**/api/jobs/${JOB}`, (route) => {
    const job = answers[Math.min(polls.n, answers.length - 1)];
    polls.n += 1;
    return route.fulfill({ json: { ok: true, jobId: JOB, type: 'import', progressLog: [], error: '', ...job } });
  });
  return { bodies, polls };
}

test('an import shows its progress and then opens the new project, without an open stream', async ({ page }) => {
  const session = await newAccount('arxiv');
  const id = await newProject(session, 'Imported paper', { 'main.tex': '\\documentclass{article}\n' });
  const running = (progress: unknown) => ({ status: 'running', progress });
  const { bodies } = await stubImport(page, [
    { status: 'queued', progress: null },
    running({ phase: 'download', percent: 40, received: 4, total: 10 }),
    running({ phase: 'extract', percent: -1 }),
    { status: 'success', result: { ok: true, projectId: id } }
  ]);
  const urls: string[] = [];
  page.on('request', (r) => { if (r.resourceType() === 'eventsource' || r.url().includes('/api/url-token')) urls.push(r.url()); });
  await signIn(page, session);
  await openImport(page);
  await page.locator('#arxiv-input').fill('https://arxiv.org/abs/2101.00001');
  await page.locator('#arxiv-input').press('Enter');
  await expect(page.getByText(/40%/)).toBeVisible();
  await expect(page.getByText(/^(Extracting|解压中)/)).toBeVisible();
  expect(urls).toEqual([]); // on the project list: the editor mints a token of its own
  await expect(page).toHaveURL(new RegExp(`/editor/${id}`));
  expect(bodies).toHaveLength(1);
  expect(bodies[0]).toMatchObject({ arxivIdOrUrl: 'https://arxiv.org/abs/2101.00001' });
});

test('a failed import says why and can be tried again', async ({ page }) => {
  const session = await newAccount('arxiv-fail');
  await stubImport(page, [{ status: 'failed', error: 'arXiv download failed: 404', result: null }]);
  await signIn(page, session);
  await openImport(page);
  await page.locator('#arxiv-input').fill('2101.00001');
  await page.locator('#arxiv-input').press('Enter');
  await expect(page.getByText(/arXiv download failed: 404/)).toBeVisible();
  await expect(page.locator('#arxiv-input')).toHaveValue('2101.00001');
  await expect(page.getByRole('button', { name: /^(Import arXiv|导入 arXiv)$/ })).toBeEnabled();
});
