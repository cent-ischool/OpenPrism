import { readFileSync } from 'node:fs';
import { expect, test } from '@playwright/test';
import { merge3 } from '../src/app/merge3';

// The server merges a pull from GitHub with a port of this function (apps/api/gitsync/merge3.py): the same cases for both.
const cases = JSON.parse(readFileSync(new URL('../../api/gitsync/merge3_cases.json', import.meta.url), 'utf8')) as
  { name: string; base: string; mine: string; theirs: string; merged: string | null }[];

for (const c of cases) {
  test(`merge: ${c.name}`, () => {
    expect(merge3(c.base, c.mine, c.theirs)).toBe(c.merged);
    expect(merge3(c.base, c.theirs, c.mine)).toBe(c.merged);
  });
}
