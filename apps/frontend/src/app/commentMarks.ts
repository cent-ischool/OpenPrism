import { RangeSet, StateEffect, StateField } from '@codemirror/state';
import type { EditorState, Extension, Range } from '@codemirror/state';
import { Decoration, EditorView, GutterMarker, gutter } from '@codemirror/view';
import type { DecorationSet } from '@codemirror/view';
import { ICON_PATHS } from '@design';

export interface CommentMark {
  id: string;
  from: number;
  to: number;
  /** Shown when pointing at the gutter marker. */
  title: string;
}

/** Replace the commented ranges drawn in the editor. */
export const setCommentMarks = StateEffect.define<CommentMark[]>();

/**
 * Highlights of commented text. The set is mapped through every edit, so typing above or inside a range keeps the
 * highlight on the same words until the next refresh places the threads again (commentAnchor.locate).
 */
export const commentMarksField = StateField.define<DecorationSet>({
  create: () => Decoration.none,
  update(marks, tr) {
    marks = marks.map(tr.changes);
    for (const effect of tr.effects) {
      if (effect.is(setCommentMarks)) {
        const ranges = effect.value
          .filter((m) => m.to > m.from && m.to <= tr.state.doc.length)
          .sort((a, b) => a.from - b.from)
          .map((m) => Decoration.mark({ class: 'cm-comment-range', attributes: { 'data-thread': m.id }, comment: m }).range(m.from, m.to));
        marks = Decoration.set(ranges, true);
      }
    }
    return marks;
  },
  provide: (field) => EditorView.decorations.from(field)
});

/** Clicking highlighted text opens its thread. */
export function commentClicks(onOpen: (threadId: string) => void) {
  return EditorView.domEventHandlers({
    click(event) {
      const el = (event.target as HTMLElement | null)?.closest?.('.cm-comment-range');
      const id = el?.getAttribute('data-thread');
      if (id) onOpen(id);
      return false; // let the caret move as usual
    }
  });
}

class CommentMarker extends GutterMarker {
  constructor(readonly id: string, readonly title: string) {
    super();
  }

  eq(other: CommentMarker) {
    return this.id === other.id && this.title === other.title;
  }

  toDOM() {
    // CodeMirror hides its gutters from assistive technology, so this must not take focus: the Comments panel lists the
    // same threads for keyboard and screen-reader users.
    const el = document.createElement('span');
    el.className = 'cm-comment-marker';
    el.title = this.title;
    el.dataset.thread = this.id;
    el.innerHTML = `<svg class="op-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round">${ICON_PATHS.comment}</svg>`;
    return el;
  }
}

/** One marker per highlighted thread, on the line where its text starts. */
function commentMarkers(state: EditorState): RangeSet<GutterMarker> {
  const markers: Range<GutterMarker>[] = [];
  state.field(commentMarksField).between(0, state.doc.length, (from, _to, mark) => {
    const { id, title } = mark.spec.comment as CommentMark;
    markers.push(new CommentMarker(id, title).range(state.doc.lineAt(from).from));
  });
  return RangeSet.of(markers, true);
}

/** Icons beside the line numbers that show where the open comments are; clicking one opens its thread. */
export function commentGutter(onOpen: (threadId: string) => void): Extension {
  return gutter({
    class: 'cm-comment-gutter',
    markers: (view) => commentMarkers(view.state),
    domEventHandlers: {
      click(_view, _line, event) {
        const id = (event.target as Element | null)?.closest<HTMLElement>('.cm-comment-marker')?.dataset.thread;
        if (id) onOpen(id);
        return Boolean(id);
      }
    }
  });
}
