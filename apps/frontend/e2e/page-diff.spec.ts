import { expect, test } from '@playwright/test';
import { diffPages } from '../src/app/pageDiff';

// The pixel comparison behind the PDF view's "Highlight changes" (#140), without a browser: pages are drawn as text,
// '#' is black ink and '.' is white paper.

class FakeImageData {
  constructor(public data: Uint8ClampedArray, public width: number, public height: number) {}
}
(globalThis as unknown as { ImageData: unknown }).ImageData = FakeImageData;

const ADDED: [number, number, number] = [0, 160, 0];
const REMOVED: [number, number, number] = [200, 0, 0];

function page(rows: string[]): ImageData {
  const data = new Uint8ClampedArray(rows.length * rows[0].length * 4);
  [...rows.join('')].forEach((c, i) => data.set(c === '#' ? [0, 0, 0, 255] : [255, 255, 255, 255], i * 4));
  return new ImageData(data, rows[0].length, rows.length);
}

/** What the reader sees: G = added ink, R = outline of a removed area, # = other ink (faded), . = paper. */
const picture = (image: ImageData) => Array.from({ length: image.height }, (_, y) => Array.from({ length: image.width }, (_, x) => {
  const [r, g, b] = image.data.slice((y * image.width + x) * 4);
  if (g > r + 60 && g > b + 60) return 'G';
  if (r > g + 60 && r > b + 60) return 'R';
  return r < 200 ? '#' : '.';
}).join(''));

const blank = (n: number) => Array.from({ length: n }, () => '.'.repeat(24));
const withInk = (at: number, ink = '##') => {
  const rows = blank(15);
  rows[7] = '.'.repeat(at) + ink + '.'.repeat(24 - at - ink.length);
  return page(rows);
};

test('identical pages have no mark', () => {
  const diff = diffPages(withInk(4), withInk(4), ADDED, REMOVED);
  expect(diff.changed).toBe(false);
  expect(diff.changedPixels).toBe(0);
  expect(picture(diff.highlight).join('')).not.toMatch(/[GR]/);
  expect(picture(diff.highlight)[7].slice(4, 6)).toBe('##');
});

test('added ink is tinted and nothing is outlined', () => {
  const diff = diffPages(page(blank(15)), withInk(4), ADDED, REMOVED);
  expect(diff.changed).toBe(true);
  expect(picture(diff.highlight)[7]).toBe(withInkRow(4, 'GG'));
  expect(picture(diff.highlight).join('')).not.toContain('R');
});

test('a removed area is outlined, and its old ink is not painted', () => {
  const seen = picture(diffPages(withInk(10), page(blank(15)), ADDED, REMOVED).highlight);
  expect(seen[7].slice(10, 12)).toBe('..'); // where the text was: paper
  expect(seen[7].slice(0, 10)).toContain('R'); // with a line on every side of it
  expect(seen[7].slice(12)).toContain('R');
  expect(seen.slice(0, 7).join('')).toContain('R');
  expect(seen.slice(8).join('')).toContain('R');
  expect(seen.join('')).not.toMatch(/[G#]/);
});

test('one outline goes around a removed paragraph, with no specks between its lines', () => {
  const rows = blank(30);
  rows[8] = rows[18] = '.'.repeat(8) + '########' + '.'.repeat(8);
  const seen = picture(diffPages(page(rows), page(blank(30)), ADDED, REMOVED).highlight);
  expect(seen.slice(8, 19).map((row) => row.slice(8, 16)).join('')).not.toContain('R');
});

test('where a word was replaced, all of the new word is tinted, also where the old one had ink', () => {
  const seen = picture(diffPages(withInk(10, '####'), withInk(12, '####'), ADDED, REMOVED).highlight);
  expect(seen[7].slice(14, 16)).toBe('GG'); // new ink
  expect(seen[7][13]).toBe('G'); // ink in both versions, next to new ink
  expect(seen[7].slice(10, 12)).toBe('..'); // the old word's own ink is not painted
  expect(seen.join('')).toContain('R');
});

test('a page on one side only, or of another size, is changed', () => {
  const extra = diffPages(null, withInk(4), ADDED, REMOVED);
  expect(extra.changed).toBe(true);
  expect(picture(extra.highlight)[7]).toBe(withInkRow(4, 'GG'));

  // A page that is gone keeps its text, so the reader sees what went.
  const gone = diffPages(withInk(10), null, ADDED, REMOVED);
  expect(gone.changed).toBe(true);
  expect(picture(gone.highlight)[7].slice(10, 12)).toBe('##');
  expect(picture(gone.highlight).join('')).toContain('R');

  expect(diffPages(page(blank(15)), page(blank(20)), ADDED, REMOVED).changed).toBe(true);
});

function withInkRow(at: number, ink: string) {
  return '.'.repeat(at) + ink + '.'.repeat(24 - at - ink.length);
}
