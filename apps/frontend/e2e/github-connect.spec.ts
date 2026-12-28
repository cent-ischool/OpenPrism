import { expect, test } from '@playwright/test';
import { newAccount, signIn } from './helpers';

// Needs the stack pointed at the stand-in for GitHub: see CLAUDE.md, "GitHub". CI sets E2E_GITHUB.
test.skip(!process.env.E2E_GITHUB, 'set E2E_GITHUB=1 with fake-github running');

const TOKEN = 'github_pat_demo_0000000000_fake'; // common/fakegithub.py, DEMO_TOKEN

test('connect GitHub, reload, see it in the key history, disconnect', async ({ page }) => {
  await signIn(page, await newAccount('github'));
  await page.goto('/account');
  const section = page.getByRole('region', { name: 'GitHub' });
  const field = section.getByLabel('GitHub token');

  await section.getByRole('button', { name: 'Connect', exact: true }).click();
  await expect(section.getByText('Enter your GitHub token.')).toBeVisible();
  await field.fill('github_pat_wrong_0000000000_token');
  await section.getByRole('button', { name: 'Connect', exact: true }).click();
  await expect(section.getByText('It is wrong, expired or revoked.')).toBeVisible();

  await field.fill(TOKEN);
  await field.press('Enter');
  await expect(section.getByTestId('github-account')).toContainText('Connected as demo-user (token …fake).');
  await expect(field).toHaveCount(0);

  await page.reload();
  await expect(section.getByTestId('github-account')).toContainText('demo-user');
  expect(await page.content()).not.toContain(TOKEN);
  await page.getByRole('button', { name: 'Key history' }).click();
  await expect(page.getByTestId('cred-event')).toHaveText([/set the GitHub token \(…fake\)/]);

  await section.getByRole('button', { name: 'Replace the token…' }).click();
  await section.getByRole('button', { name: 'Cancel' }).click();
  await section.getByRole('button', { name: 'Disconnect' }).click();
  await expect(section.getByRole('status')).toContainText('You can also delete it on GitHub');
  await expect(field).toBeVisible();
  await expect(page.getByTestId('cred-event').first()).toContainText('removed the GitHub token');
});
