/** Completing a name after an @ in a comment. The server decides who a saved comment mentions (comments/notify.py). */

export interface MentionQuery {
  /** Where the @ is, and where the text typed after it ends (the caret). */
  at: number;
  end: number;
  query: string;
  /** Names that match, at least one. */
  names: string[];
}

const MAX_SHOWN = 6;

/** The mention being typed at `caret`, or null. An @ inside a word (an email address) starts none. */
export function mentionAt(text: string, caret: number, people: string[]): MentionQuery | null {
  const found = text.slice(0, caret).match(/(?:^|[^\p{L}\p{N}_@])@([^@\n]{0,60})$/u);
  if (!found) return null;
  const query = found[1];
  const q = query.toLowerCase();
  const names = people.filter((name) => {
    const n = name.toLowerCase();
    return n.startsWith(q) || (!q.includes(' ') && n.split(' ').some((word) => word.startsWith(q)));
  }).slice(0, MAX_SHOWN);
  return names.length ? { at: caret - query.length - 1, end: caret, query, names } : null;
}

export function insertMention(text: string, mention: MentionQuery, name: string): { text: string; caret: number } {
  const rest = text.slice(mention.end);
  const head = `${text.slice(0, mention.at)}@${name}${/^\s/.test(rest) ? '' : ' '}`;
  return { text: head + rest, caret: head.length + (/^\s/.test(rest) ? 1 : 0) };
}
