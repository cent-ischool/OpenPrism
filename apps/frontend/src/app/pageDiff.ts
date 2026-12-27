// The pixel comparison of two rendered pages (#140). No imports and no DOM: e2e/page-diff.spec.ts tests it as it is.

/** Per-channel difference (0-255) below which a pixel counts as equal, so anti-aliasing noise is not a change. */
const TOLERANCE = 32;
/** Added ink is painted this strongly in its colour. */
const TINT_ALPHA = 0.85;
/** The outline of a removed area runs this many pixels outside it, which also joins the letters of a word. */
const OUTLINE_GAP = 4;
/** Gaps up to twice this wide inside an outlined area are filled, e.g. between the lines of a removed paragraph. */
const OUTLINE_FILL = 4;

export type Rgb = [number, number, number];

export interface PageDiff {
  /** Pixels that differ; 0 for identical pages. */
  changedPixels: number;
  /** True when the pages differ, have different sizes, or the page exists on one side only. */
  changed: boolean;
  /** The highlight image: the "after" page faded, its new ink tinted, and an outline where ink was removed. */
  highlight: ImageData;
}

/** Every pixel within `r` pixels (a square) of a marked one. */
function grow(mask: Uint8Array, width: number, height: number, r: number): Uint8Array {
  const pass = (from: Uint8Array, lines: number, length: number, line: number, step: number) => {
    const out = new Uint8Array(from.length);
    for (let l = 0; l < lines; l += 1) {
      let last = -Infinity; // the nearest marked pixel at or before i + r
      for (let i = -r; i < length; i += 1) {
        if (i + r < length && from[l * line + (i + r) * step]) last = i + r;
        if (i >= 0 && last >= i - r) out[l * line + i * step] = 1;
      }
    }
    return out;
  };
  return pass(pass(mask, height, width, width, 1), width, height, 1, width);
}

/**
 * Compare two rendered pages. Only the "after" page's own ink is drawn, so changed text stays readable: what is new is
 * tinted with `added`, and where something is gone there is an outline in `removed`. A missing side (null) counts as blank
 * paper; a page that is gone is drawn itself, with its content outlined.
 */
export function diffPages(before: ImageData | null, after: ImageData | null, added: Rgb, removed: Rgb): PageDiff {
  const base = after ?? before;
  if (!base) throw new Error('diffPages needs at least one page');
  const { width, height } = base;
  const count = width * height;
  const at = (page: ImageData | null, x: number, y: number, c: number) =>
    (page && x < page.width && y < page.height ? page.data[(y * page.width + x) * 4 + c] : 255);
  const newInk = new Uint8Array(count);
  const goneInk = new Uint8Array(count);
  let changedPixels = 0;
  for (let y = 0, p = 0; y < height; y += 1) {
    for (let x = 0; x < width; x += 1, p += 1) {
      let differs = false;
      let darker = 0; // > 0: the after page is darker here
      for (let c = 0; c < 3; c += 1) {
        const d = at(before, x, y, c) - at(after, x, y, c);
        if (Math.abs(d) > TOLERANCE) differs = true;
        darker += d;
      }
      if (!differs) continue;
      changedPixels += 1;
      if (darker >= 0) newInk[p] = 1;
      else goneInk[p] = 1;
    }
  }

  // Letters that lie over old ones share some ink with them: tint that too, or the new word has grey holes.
  const nearNew = grow(newInk, width, height, 1);
  const outside = grow(goneInk, width, height, OUTLINE_GAP + OUTLINE_FILL).map((v) => 1 - v);
  const area = grow(outside, width, height, OUTLINE_FILL).map((v) => 1 - v);
  const out = new ImageData(new Uint8ClampedArray(base.data), width, height);
  for (let y = 0, p = 0; y < height; y += 1) {
    for (let x = 0; x < width; x += 1, p += 1) {
      const i = p * 4;
      const ink = Math.min(out.data[i], out.data[i + 1], out.data[i + 2]) < 255 - TOLERANCE;
      const tinted = after !== null && (newInk[p] === 1 || (nearNew[p] === 1 && ink));
      const edge = area[p] === 1 && (x === 0 || y === 0 || x === width - 1 || y === height - 1
        || !area[p - 1] || !area[p + 1] || !area[p - width] || !area[p + width]);
      for (let c = 0; c < 3; c += 1) {
        const v = out.data[i + c];
        if (tinted) out.data[i + c] = Math.round(v * (1 - TINT_ALPHA) + added[c] * TINT_ALPHA);
        else if (edge) out.data[i + c] = removed[c];
        else out.data[i + c] = Math.round(v + (255 - v) * 0.6); // everything else fades, so the changes stand out
      }
      out.data[i + 3] = 255;
    }
  }
  const whole = !before || !after || before.width !== after.width || before.height !== after.height;
  return { changedPixels, changed: whole || changedPixels > 0, highlight: out };
}
