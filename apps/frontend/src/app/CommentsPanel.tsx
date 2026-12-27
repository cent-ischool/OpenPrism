import { useEffect, useId, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Badge, Button, EmptyState, FieldError, IconButton, SegmentedControl } from '@design';
import type { CommentMeta, CommentThreadMeta } from '../api/client';
import { insertMention, mentionAt } from './mentions';
import type { MentionQuery } from './mentions';

/** A selection the user asked to comment on, captured when they pressed Comment. */
export interface PendingComment {
  path: string;
  from: number;
  to: number;
  quote: string;
  prefix: string;
  suffix: string;
}

interface CommentsPanelProps {
  threads: CommentThreadMeta[];
  activePath: string;
  canComment: boolean;
  canModerate: boolean;
  /** Names that can follow an @. */
  people: string[];
  /** Unread comments that are now on screen. */
  onSeen?: (commentIds: string[]) => void;
  pending: PendingComment | null;
  /** The thread to bring into view (clicked in the editor). */
  focusedId: string | null;
  error: string;
  onCreate: (pending: PendingComment, body: string) => Promise<void>;
  onCancelPending: () => void;
  onReply: (threadId: string, body: string) => Promise<void>;
  onResolve: (threadId: string, resolved: boolean) => Promise<void>;
  onDeleteThread: (threadId: string) => Promise<void>;
  onEditComment: (threadId: string, commentId: string, body: string) => Promise<void>;
  onDeleteComment: (threadId: string, commentId: string) => Promise<void>;
  /** Put the caret on a thread's text. */
  onJump: (thread: CommentThreadMeta) => void;
}

/** Unread comments the rail counts: a resolved discussion no longer asks for attention. */
export const unreadComments = (threads: CommentThreadMeta[]) =>
  threads.filter((th) => !th.resolved).flatMap((th) => th.comments.filter((c) => c.unread));

const when = (iso: string) => new Date(iso).toLocaleString();

function Composer({ label, submitLabel, people, initial = '', onSubmit, onCancel }: {
  label: string; submitLabel: string; people: string[]; initial?: string; onSubmit: (body: string) => Promise<void>; onCancel?: () => void;
}) {
  const { t } = useTranslation();
  const [body, setBody] = useState(initial);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const field = useRef<HTMLTextAreaElement | null>(null);
  const listId = useId();
  const [mention, setMention] = useState<MentionQuery | null>(null);
  const [active, setActive] = useState(0);
  const follow = (el: HTMLTextAreaElement) => {
    const next = mentionAt(el.value, el.selectionStart, people);
    if (next?.query !== mention?.query || next?.at !== mention?.at) setActive(0);
    setMention(next);
  };
  const choose = (name: string) => {
    if (!mention || !field.current) return;
    const next = insertMention(body, mention, name);
    setBody(next.text);
    setMention(null);
    const el = field.current;
    window.requestAnimationFrame(() => {
      el.focus();
      el.setSelectionRange(next.caret, next.caret);
    });
  };
  const send = async () => {
    if (!body.trim()) return;
    setBusy(true);
    setError('');
    try {
      await onSubmit(body.trim());
      setBody('');
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="comment-composer">
      <textarea
        ref={field}
        className="op-textarea"
        aria-label={label}
        placeholder={label}
        rows={2}
        value={body}
        autoFocus={Boolean(initial) || Boolean(onCancel)}
        aria-autocomplete="list"
        aria-controls={mention ? listId : undefined}
        aria-activedescendant={mention ? `${listId}-${active}` : undefined}
        onChange={(e) => { setBody(e.target.value); follow(e.target); }}
        onClick={(e) => follow(e.currentTarget)}
        onBlur={() => setMention(null)}
        onKeyDown={(e) => {
          if (mention && !e.nativeEvent.isComposing) {
            const last = mention.names.length - 1;
            const to = e.key === 'ArrowDown' ? (active === last ? 0 : active + 1) : e.key === 'ArrowUp' ? (active === 0 ? last : active - 1) : -1;
            if (to >= 0 || e.key === 'Escape' || e.key === 'Tab' || (e.key === 'Enter' && !e.metaKey && !e.ctrlKey)) {
              e.preventDefault();
              if (to >= 0) setActive(to);
              else if (e.key === 'Escape') setMention(null);
              else choose(mention.names[active]);
              return;
            }
          }
          if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) {
            e.preventDefault();
            void send();
          } else if (e.key === 'Escape' && onCancel) {
            e.preventDefault();
            onCancel();
          }
        }}
      />
      {mention && (
        <ul className="comment-people" id={listId} role="listbox" aria-label={t('People to mention')}>
          {mention.names.map((name, i) => (
            <li key={name} id={`${listId}-${i}`} role="option" aria-selected={i === active} className="op-truncate"
              onMouseDown={(e) => { e.preventDefault(); choose(name); }}>{name}</li>
          ))}
        </ul>
      )}
      <FieldError message={error || null} />
      <div className="comment-actions">
        {onCancel && <Button size="sm" variant="ghost" onClick={onCancel}>{t('Cancel')}</Button>}
        <Button size="sm" variant="primary" loading={busy} disabled={!body.trim()} onClick={() => void send()}>{submitLabel}</Button>
      </div>
    </div>
  );
}

function CommentItem({ comment, isNew, people, canEdit, canDelete, onEdit, onDelete }: {
  comment: CommentMeta; isNew: boolean; people: string[]; canEdit: boolean; canDelete: boolean; onEdit: (body: string) => Promise<void>; onDelete: () => void;
}) {
  const { t } = useTranslation();
  const [editing, setEditing] = useState(false);
  return (
    <li className="comment-item">
      <div className="comment-head">
        <strong className="op-truncate">{comment.author}</strong>
        {comment.guest && <Badge tone="neutral">{t('Guest')}</Badge>}
        {isNew && <Badge tone="accent">{t('New')}</Badge>}
        <span className="op-fill" />
        {canEdit && !editing && <IconButton icon="pencil" label={t('Edit comment')} size="sm" tipPos="left" onClick={() => setEditing(true)} />}
        {canDelete && <IconButton icon="trash" label={t('Delete comment')} size="sm" tipPos="left" onClick={onDelete} />}
      </div>
      <span className="comment-when">{when(comment.createdAt)}{comment.editedAt ? ` · ${t('edited')}` : ''}</span>
      {editing ? (
        <Composer label={t('Edit comment')} submitLabel={t('Save')} people={people} initial={comment.body}
          onSubmit={async (body) => { await onEdit(body); setEditing(false); }} onCancel={() => setEditing(false)} />
      ) : (
        <p className="comment-body">{comment.body}</p>
      )}
    </li>
  );
}

function Thread({ thread, fresh, props }: { thread: CommentThreadMeta; fresh: Set<string>; props: CommentsPanelProps }) {
  const { t } = useTranslation();
  const ref = useRef<HTMLElement | null>(null);
  const focused = props.focusedId === thread.id;
  useEffect(() => {
    if (focused) ref.current?.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
  }, [focused]);
  const starter = thread.comments[0];
  const canDeleteThread = props.canModerate || (props.canComment && Boolean(starter?.mine));
  return (
    <article ref={ref} className={`comment-thread${focused ? ' is-focused' : ''}${thread.resolved ? ' is-resolved' : ''}`}
      data-testid="comment-thread" aria-label={t('Comment on “{{quote}}”', { quote: thread.quote.slice(0, 60) })}>
      <div className="comment-thread-head">
        <button type="button" className="comment-quote" onClick={() => props.onJump(thread)} disabled={thread.orphaned}
          title={thread.orphaned ? t('The commented text is no longer in the file.') : t('Show in the editor')}>
          “{thread.quote.length > 120 ? `${thread.quote.slice(0, 120)}…` : thread.quote}”
        </button>
        {thread.orphaned && <Badge tone="warning">{t('Text no longer found')}</Badge>}
        {thread.resolved && <Badge tone="success">{t('Resolved')}</Badge>}
      </div>
      <ul className="comment-list">
        {thread.comments.map((c) => (
          <CommentItem
            key={c.id}
            comment={c}
            isNew={c.unread || fresh.has(c.id)}
            people={props.people}
            canEdit={props.canComment && c.mine}
            canDelete={(props.canComment && c.mine) || props.canModerate}
            onEdit={(body) => props.onEditComment(thread.id, c.id, body)}
            onDelete={() => void props.onDeleteComment(thread.id, c.id)}
          />
        ))}
      </ul>
      {props.canComment && !thread.resolved && (
        <Composer label={t('Reply')} submitLabel={t('Reply')} people={props.people} onSubmit={(body) => props.onReply(thread.id, body)} />
      )}
      {(props.canComment || canDeleteThread) && (
        <div className="comment-actions">
          {props.canComment && (
            <Button size="sm" variant="secondary" onClick={() => void props.onResolve(thread.id, !thread.resolved)}>
              {thread.resolved ? t('Reopen') : t('Resolve')}
            </Button>
          )}
          {canDeleteThread && <Button size="sm" variant="ghost" onClick={() => void props.onDeleteThread(thread.id)}>{t('Delete thread')}</Button>}
        </div>
      )}
    </article>
  );
}

/** Right-rail Comments tool: threads of the open file (or the whole project), new comment composer, replies. */
export default function CommentsPanel(props: CommentsPanelProps) {
  const { t } = useTranslation();
  const [scope, setScope] = useState<'file' | 'project'>('file');
  const [showResolved, setShowResolved] = useState(false);
  const inScope = props.threads.filter((th) => scope === 'project' || th.path === props.activePath);
  const open = inScope.filter((th) => !th.resolved);
  const resolved = inScope.filter((th) => th.resolved);
  const elsewhere = scope === 'file' ? unreadComments(props.threads.filter((th) => th.path !== props.activePath)).length : 0;

  // A thread opened from a mail may be a resolved one. Only when it is opened: resolving the focused thread folds it away.
  useEffect(() => {
    if (props.threads.some((th) => th.id === props.focusedId && th.resolved)) setShowResolved(true);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [props.focusedId]);

  // What is listed here counts as read, and keeps its "New" badge until the panel is closed.
  const [fresh, setFresh] = useState<Set<string>>(() => new Set());
  const [looking, setLooking] = useState(() => document.visibilityState === 'visible');
  useEffect(() => {
    const update = () => setLooking(document.visibilityState === 'visible');
    document.addEventListener('visibilitychange', update);
    return () => document.removeEventListener('visibilitychange', update);
  }, []);
  const { onSeen } = props;
  const seenNow = looking && onSeen ? [...open, ...(showResolved ? resolved : [])].flatMap((th) => th.comments).filter((c) => c.unread).map((c) => c.id).join(' ') : '';
  useEffect(() => {
    if (!seenNow) return;
    const ids = seenNow.split(' ');
    setFresh((cur) => new Set([...cur, ...ids]));
    onSeen?.(ids);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [seenNow]);

  const byPath = (list: CommentThreadMeta[]) => list.reduce<Record<string, CommentThreadMeta[]>>((acc, th) => {
    (acc[th.path] ||= []).push(th);
    return acc;
  }, {});

  const renderList = (list: CommentThreadMeta[]) =>
    scope === 'project'
      ? Object.entries(byPath(list)).map(([path, items]) => (
          <section key={path} className="comment-file">
            <h3 className="comment-file-name">{path}</h3>
            {items.map((th) => <Thread key={th.id} thread={th} fresh={fresh} props={props} />)}
          </section>
        ))
      : list.map((th) => <Thread key={th.id} thread={th} fresh={fresh} props={props} />);

  return (
    <div className="comments-panel" data-testid="comments-panel">
      <SegmentedControl
        block
        label={t('Show comments for')}
        value={scope}
        onChange={setScope}
        options={[{ value: 'file', label: t('This file') }, { value: 'project', label: t('Whole project') }]}
      />
      {elsewhere > 0 && (
        <Button size="sm" variant="secondary" onClick={() => setScope('project')}>{t('New in other files: {{count}}', { count: elsewhere })}</Button>
      )}
      {props.error && <FieldError message={props.error} />}
      {props.pending && (
        <div className="comment-thread is-new">
          <div className="comment-quote">“{props.pending.quote.length > 120 ? `${props.pending.quote.slice(0, 120)}…` : props.pending.quote}”</div>
          <Composer label={t('Add a comment')} submitLabel={t('Comment')} people={props.people}
            onSubmit={(body) => props.onCreate(props.pending!, body)} onCancel={props.onCancelPending} />
        </div>
      )}
      {open.length === 0 && !props.pending && (
        <EmptyState icon="comment" title={t('No open comments')}>
          {props.canComment ? t('Select text and press Comment (Ctrl/Cmd+Alt+M) to start a discussion.') : t('Comments people leave on this project appear here.')}
        </EmptyState>
      )}
      {renderList(open)}
      {resolved.length > 0 && (
        <Button size="sm" variant="ghost" onClick={() => setShowResolved((v) => !v)}>
          {showResolved ? t('Hide resolved ({{count}})', { count: resolved.length }) : t('Show resolved ({{count}})', { count: resolved.length })}
        </Button>
      )}
      {showResolved && renderList(resolved)}
    </div>
  );
}
