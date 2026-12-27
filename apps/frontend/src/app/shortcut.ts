import { completionKeymap } from '@codemirror/autocomplete';
import { defaultKeymap, historyKeymap } from '@codemirror/commands';
import { foldKeymap } from '@codemirror/language';
import { lintKeymap } from '@codemirror/lint';
import { searchKeymap } from '@codemirror/search';

/** The key that opens the Ask AI bar, in CodeMirror's notation (`Mod` is Cmd on a Mac and Ctrl elsewhere). */
export const DEFAULT_AI_KEY = 'Mod-k';

const isMac = /Mac|iPhone|iPad/.test(navigator.platform);
const ORDER = ['Mod', 'Ctrl', 'Alt', 'Shift'];

/** One spelling per combination, so two can be compared. */
function normalize(key: string): string {
  const parts = key.split('-');
  const base = parts.pop() || '';
  const mods = parts.map((m) => (m === 'Cmd' || m === 'Meta' ? (isMac ? 'Mod' : 'Meta') : m === 'Ctrl' && !isMac ? 'Mod' : m));
  return [...ORDER.filter((m) => mods.includes(m)), /^[A-Z]$/.test(base) ? base.toLowerCase() : base].join('-');
}

/** Keys the editor or the clipboard already answers to. */
const TAKEN = new Set([
  ...[...defaultKeymap, ...searchKeymap, ...historyKeymap, ...foldKeymap, ...completionKeymap, ...lintKeymap]
    .flatMap((b) => [(isMac && b.mac) || b.key]).filter((k): k is string => Boolean(k)),
  'Mod-s', 'Alt-/', 'Mod-/', 'Mod-Enter', 'Mod-Alt-m', 'Mod-c', 'Mod-x', 'Mod-v', 'Mod-Shift-v', 'Mod-b'
].map(normalize));

/** Keys that never reach a page, or that people need the browser to keep. */
const BROWSER = new Set(['Mod-t', 'Mod-n', 'Mod-w', 'Mod-q', 'Mod-r', 'Mod-l', 'Mod-Shift-t', 'Mod-Shift-n', 'Mod-Shift-w', 'Mod-Shift-r',
  'Mod-Shift-i', 'Mod-Shift-j', 'F1', 'F5', 'F6', 'F7', 'F10', 'F11', 'F12']);

export type ShortcutProblem = 'modifier' | 'editor' | 'browser' | 'unsupported';

/** The combination just pressed: `null` while only modifiers are down, else the key and what is wrong with it, if anything. */
export function shortcutFrom(event: Pick<KeyboardEvent, 'key' | 'code' | 'ctrlKey' | 'metaKey' | 'altKey' | 'shiftKey'>): { key: string; problem?: ShortcutProblem } | null {
  if (['Control', 'Shift', 'Alt', 'Meta', 'AltGraph', 'Dead', 'CapsLock'].includes(event.key) && !/^(Key|Digit)/.test(event.code)) return null;
  // With Alt or Shift held `key` can be another character (å, !), so fall back to the key's own letter or digit.
  const base = /^F\d{1,2}$/.test(event.key) ? event.key
    : /^[a-zA-Z0-9]$/.test(event.key) ? event.key.toLowerCase()
      : (/^(?:Key|Digit)(\w)$/.exec(event.code)?.[1] || '').toLowerCase();
  const key = [
    (isMac ? event.metaKey : event.ctrlKey) && 'Mod', isMac && event.ctrlKey && 'Ctrl', event.altKey && 'Alt', event.shiftKey && 'Shift', base
  ].filter(Boolean).join('-');
  if (!base || (!isMac && event.metaKey)) return { key: '', problem: 'unsupported' };
  if (!base.startsWith('F') && !event.ctrlKey && !event.altKey && !(isMac && event.metaKey)) return { key, problem: 'modifier' };
  if (key !== DEFAULT_AI_KEY && BROWSER.has(key)) return { key, problem: 'browser' };
  if (key !== DEFAULT_AI_KEY && TAKEN.has(key)) return { key, problem: 'editor' };
  return { key };
}

/** A stored value, or the default when it is not one this module would have produced. */
export function savedShortcut(value: unknown): string {
  return typeof value === 'string' && /^(?:(?:Mod-)?(?:Ctrl-)?(?:Alt-)?(?:Shift-)?)(?:[a-z0-9]|F\d{1,2})$/.test(value) && /Mod-|Ctrl-|Alt-|F\d/.test(value)
    ? value : DEFAULT_AI_KEY;
}

/** As people read it: Ctrl+Shift+A, or ⇧⌘A on a Mac. */
export function shortcutLabel(key: string): string {
  const parts = key.split('-');
  const base = (parts.pop() || '').toUpperCase();
  if (isMac) return `${['Ctrl', 'Alt', 'Shift', 'Mod'].filter((m) => parts.includes(m)).map((m) => ({ Ctrl: '⌃', Alt: '⌥', Shift: '⇧', Mod: '⌘' })[m]).join('')}${base}`;
  return [...parts.map((m) => (m === 'Mod' ? 'Ctrl' : m)), base].join('+');
}
