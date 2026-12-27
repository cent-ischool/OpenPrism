import { autocompletion, closeBrackets, closeBracketsKeymap, completionKeymap } from '@codemirror/autocomplete';
import { defaultKeymap, history, historyKeymap } from '@codemirror/commands';
import { bracketMatching, defaultHighlightStyle, foldGutter, foldKeymap, indentOnInput, syntaxHighlighting } from '@codemirror/language';
import { lintKeymap } from '@codemirror/lint';
import { highlightSelectionMatches, searchKeymap } from '@codemirror/search';
import { EditorState } from '@codemirror/state';
import type { Extension } from '@codemirror/state';
import {
  crosshairCursor, drawSelection, dropCursor, highlightActiveLine, highlightActiveLineGutter, highlightSpecialChars,
  keymap, lineNumbers, rectangularSelection
} from '@codemirror/view';
import { yCollab, yUndoManagerKeymap } from 'y-codemirror.next';
import * as Y from 'yjs';
import type { Awareness } from 'y-protocols/awareness';

/** CodeMirror's `basicSetup` without its undo history, which has to be replaceable: see `ownUndo` and `liveEditing`. */
export const editorSetup: Extension = [
  lineNumbers(),
  highlightActiveLineGutter(),
  highlightSpecialChars(),
  foldGutter(),
  drawSelection(),
  dropCursor(),
  EditorState.allowMultipleSelections.of(true),
  indentOnInput(),
  syntaxHighlighting(defaultHighlightStyle, { fallback: true }),
  bracketMatching(),
  closeBrackets(),
  autocompletion(),
  rectangularSelection(),
  crosshairCursor(),
  highlightActiveLine(),
  highlightSelectionMatches(),
  keymap.of([...closeBracketsKeymap, ...defaultKeymap, ...searchKeymap, ...foldKeymap, ...completionKeymap, ...lintKeymap])
];

// Exactly one undo history at a time (#129, #259). CodeMirror's records every change of the text, so in a live session it
// would undo what other people typed; Yjs's records only this editor's own edits.

/** Undo while the file is not live. Put in a compartment; emptying and refilling that compartment forgets the history. */
export const ownUndo = (): Extension => [history(), keymap.of(historyKeymap)];

/** The live document, other people's cursors, and undo of one's own edits only. */
export const liveEditing = (text: Y.Text, awareness: Awareness, undoManager: Y.UndoManager): Extension => [
  yCollab(text, awareness, { undoManager }),
  keymap.of(yUndoManagerKeymap)
];
