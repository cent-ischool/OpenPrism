import { GlobalWorkerOptions, getDocument } from 'pdfjs-dist';
import type { PDFDocumentProxy } from 'pdfjs-dist';
import pdfWorker from 'pdfjs-dist/build/pdf.worker.min?url';
import type { Rgb } from './pageDiff';

GlobalWorkerOptions.workerSrc = pdfWorker;

// Visual comparison of two PDFs, page by page, by pixels: render both pages at the same width here, compare them in
// pageDiff.ts. Everything runs in the browser; nothing is sent to the server.

/** Pages compared at most; longer documents report the rest as not compared. */
export const MAX_COMPARE_PAGES = 200;

export async function openPdf(data: ArrayBuffer): Promise<PDFDocumentProxy> {
  return getDocument({ data: new Uint8Array(data) }).promise;
}

/** Render one page at `width` pixels on white, or null when the document has no such page. */
export async function renderPage(doc: PDFDocumentProxy, n: number, width: number): Promise<ImageData | null> {
  if (n > doc.numPages) return null;
  const page = await doc.getPage(n);
  const viewport = page.getViewport({ scale: width / page.getViewport({ scale: 1 }).width });
  const canvas = document.createElement('canvas');
  canvas.width = Math.ceil(viewport.width);
  canvas.height = Math.ceil(viewport.height);
  const ctx = canvas.getContext('2d', { willReadFrequently: true });
  if (!ctx) throw new Error('Canvas is not available');
  ctx.fillStyle = '#fff'; // unpainted areas must compare as white on both sides
  ctx.fillRect(0, 0, canvas.width, canvas.height);
  await page.render({ canvasContext: ctx, viewport }).promise;
  page.cleanup();
  return ctx.getImageData(0, 0, canvas.width, canvas.height);
}

/** An image as a blob URL for an <img>; the caller revokes it. */
export async function imageUrl(image: ImageData): Promise<string> {
  const canvas = document.createElement('canvas');
  canvas.width = image.width;
  canvas.height = image.height;
  canvas.getContext('2d')?.putImageData(image, 0, 0);
  const blob = await new Promise<Blob | null>((resolve) => canvas.toBlob(resolve, 'image/png'));
  if (!blob) throw new Error('Could not encode the page image');
  return URL.createObjectURL(blob);
}

/** A CSS colour (e.g. the value of a token) as RGB, normalised by the canvas; `fallback` if the browser cannot parse it. */
export function cssColorToRgb(color: string, fallback: Rgb): Rgb {
  const ctx = document.createElement('canvas').getContext('2d');
  if (!ctx || !color.trim()) return fallback;
  ctx.fillStyle = '#000';
  ctx.fillStyle = color.trim();
  const hex = /^#([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})$/i.exec(String(ctx.fillStyle));
  if (hex) return [parseInt(hex[1], 16), parseInt(hex[2], 16), parseInt(hex[3], 16)];
  const rgb = /rgba?\(\s*(\d+),\s*(\d+),\s*(\d+)/.exec(String(ctx.fillStyle));
  return rgb ? [Number(rgb[1]), Number(rgb[2]), Number(rgb[3])] : fallback;
}
