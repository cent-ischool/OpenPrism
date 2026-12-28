import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';
import { Badge, Button, EmptyState, FieldError, Modal, roleAllows, useWorkspace } from '@design';
import { followGitHubJob, githubCheck, githubLink, githubPull, githubPush, githubSetLink, githubStatus, githubUnlink } from '../api/client';
import type { GitHubChange, GitHubCheck, GitHubChoice, GitHubConflict, GitHubLink, GitHubSyncResult, ImportProgress } from '../api/client';
import GitHubConflictsModal from './GitHubConflictsModal';
import RepoPicker from './RepoPicker';
import type { RepoChoice } from './RepoPicker';
import { SkippedFiles, SyncProgress } from './githubText';

interface GitHubPanelProps {
  projectId: string;
  /** The person may write to the project. */
  canWrite: boolean;
  /** Awaited before the project is compared: what is typed in the editor must be saved. `lock`: a pull follows. */
  beforeSync: (lock: boolean) => Promise<void>;
  /** After every pull, also one that failed; `paths`: files the server changed. */
  afterPull: (paths: string[]) => Promise<void>;
}

const commitUrl = (repo: string, sha: string) => `https://github.com/${repo}/commit/${sha}`;
const branchUrl = (link: GitHubLink) => `https://github.com/${link.repo}/tree/${[...(link.branch ?? '').split('/'), ...(link.folder ? link.folder.split('/') : [])].map(encodeURIComponent).join('/')}`;
const message = (err: unknown) => (err instanceof Error ? err.message : String(err));
const SHOWN = 50;

/** The editor's GitHub tool (#235): which repository, what changed on each side, and Pull and Push. */
export default function GitHubPanel({ projectId, canWrite, beforeSync, afterPull }: GitHubPanelProps) {
  const { t, i18n } = useTranslation();
  const workspace = useWorkspace();
  const allows = roleAllows(workspace);
  const mayWrite = canWrite && allows.write && !workspace.viewing;
  const [link, setLink] = useState<GitHubLink | null>(null);
  const [connected, setConnected] = useState<boolean | null>(null);
  const [check, setCheck] = useState<GitHubCheck | null>(null);
  const [checking, setChecking] = useState(false);
  const [running, setRunning] = useState<'pull' | 'push' | 'other' | null>(null);
  const [progress, setProgress] = useState<ImportProgress | null>(null);
  const [error, setError] = useState('');
  const [result, setResult] = useState<GitHubSyncResult | null>(null);
  const [conflicts, setConflicts] = useState<GitHubConflict[] | null>(null); // the dialog is open
  const [commitMessage, setCommitMessage] = useState('');
  const [dialog, setDialog] = useState<'link' | 'unlink' | null>(null);
  const live = useRef(true);
  const props = useRef({ beforeSync, afterPull });
  props.current = { beforeSync, afterPull };

  const lookAgain = useCallback(async () => {
    setChecking(true);
    try {
      await props.current.beforeSync(false);
      const res = await githubCheck(projectId);
      if (!live.current) return;
      setCheck(res.ok ? res : null);
      if (!res.ok) setError(res.error ?? '');
    } catch (err) {
      if (live.current) setError(message(err));
    } finally {
      if (live.current) setChecking(false);
    }
  }, [projectId]);

  /** Read the link, and what is new if this person can sync. */
  const load = useCallback(async () => {
    try {
      const [now, account] = await Promise.all([githubLink(projectId), mayWrite ? githubStatus() : null]);
      if (!live.current) return;
      setLink(now);
      setConnected(account ? Boolean(account.connected) : null);
      if (now.linked && now.runningJob) void follow('other', () => followGitHubJob(now.runningJob as string, setProgress));
      else if (now.linked && account?.connected) await lookAgain();
    } catch (err) {
      if (live.current) setError(message(err));
    }
  }, [projectId, mayWrite]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    live.current = true;
    void load();
    return () => { live.current = false; };
  }, [load]);

  /** Run or watch a sync to its end, whoever started it, and show the outcome. */
  const follow = async (kind: 'pull' | 'push' | 'other', start: () => Promise<GitHubSyncResult>) => {
    setRunning(kind);
    setProgress(null);
    setError('');
    setResult(null);
    let out: GitHubSyncResult | null = null;
    let mayPull = kind !== 'push'; // someone else's sync may be a pull
    try {
      await props.current.beforeSync(mayPull);
      out = await start();
      if (out.code === 'busy' && out.jobId) {
        mayPull = true;
        await props.current.beforeSync(true);
        out = await followGitHubJob(out.jobId, setProgress);
      }
      if (!out.ok) setError(out.error ?? '');
      else if (kind !== 'other') {
        setResult(out);
        setConflicts(out.conflicts?.length ? out.conflicts : null);
        if (out.pushed) setCommitMessage('');
      }
    } catch (err) {
      setError(message(err));
    } finally {
      if (mayPull) {
        await props.current.afterPull([...(out?.added ?? []), ...(out?.updated ?? []), ...(out?.deleted ?? []), ...(out?.merged ?? [])]).catch((err) => setError(message(err)));
      }
      if (live.current) {
        setRunning(null);
        const now = await githubLink(projectId).catch(() => null);
        if (now && live.current) {
          setLink(now);
          if (now.linked && mayWrite) await lookAgain();
        }
      }
    }
  };
  const pull = (choices: Record<string, GitHubChoice> = {}) => void follow('pull', () => githubPull(projectId, choices, setProgress));
  const push = () => void follow('push', () => githubPush(projectId, commitMessage.trim(), setProgress));

  if (!link) return error ? <FieldError message={error} /> : <div className="muted" role="status">{t('Loading…')}</div>;

  const mayLink = Boolean(link.canLink) && allows.manage !== false && !workspace.viewing;
  const dialogs = (
    <>
      {dialog === 'link' && <LinkModal projectId={projectId} onClose={() => setDialog(null)} onLinked={() => { setDialog(null); setResult(null); setError(''); void load(); }} />}
      {dialog === 'unlink' && <UnlinkModal projectId={projectId} repo={link.repo ?? ''} onClose={() => setDialog(null)} onUnlinked={(now) => { setDialog(null); setCheck(null); setResult(null); setError(''); setLink(now); }} />}
    </>
  );
  const connectFirst = (
    <>
      <p className="gh-note">{t('To sync, connect your own GitHub account.')}</p>
      <div className="row"><Link className="op-btn op-btn-primary op-btn-sm" to="/account#account-github">{t('Connect GitHub')}</Link></div>
    </>
  );

  if (!link.linked) {
    return (
      <div data-testid="github-panel">
        <EmptyState icon="git-branch" title={t('Not linked to GitHub')} action={mayLink && mayWrite && connected ? (
          <Button variant="primary" size="sm" icon="link" onClick={() => setDialog('link')}>{t('Link a repository…')}</Button>
        ) : undefined}>
          {t('Link this project to a folder of a GitHub repository to bring in tables and figures made on your computer, and to send your text back.')}
          {!mayLink && ` ${t('Workspace admins and the person who created the project can link it.')}`}
        </EmptyState>
        {mayLink && mayWrite && connected === false && connectFirst}
        <FieldError message={error || null} />
        {dialogs}
      </div>
    );
  }

  const changes = check?.changes ?? [];
  const never = !link.lastCommit;
  const behind = never || Boolean(check?.newCommits);
  const busy = running !== null;
  return (
    <div className="tool-section" data-testid="github-panel">
      <div className="gh-link">
        <a href={branchUrl(link)} target="_blank" rel="noreferrer">{link.repo}</a>
        <span className="muted">{t('Branch {{branch}}', { branch: link.branch })}{' · '}{link.folder ? t('Folder {{folder}}', { folder: link.folder }) : t('The whole repository')}</span>
        <span className="muted" data-testid="github-last-sync">
          {never || !link.syncedAt ? t('Not synced yet') : (
            <>
              {t('Last sync {{when}}', { when: new Date(link.syncedAt).toLocaleString(i18n.language) })}{link.syncedBy ? ` · ${link.syncedBy}` : ''}{' · '}
              <a href={commitUrl(link.repo ?? '', link.lastCommit ?? '')} target="_blank" rel="noreferrer">{link.lastCommit?.slice(0, 7)}</a>
            </>
          )}
        </span>
      </div>

      {busy ? <SyncProgress progress={progress} /> : (
        <>
          {result && <Outcome result={result} repo={link.repo ?? ''} />}
          <FieldError message={error || null} />
        </>
      )}

      {!mayWrite ? <p className="gh-note">{t('You can look at this project, not sync it.')}</p> : connected === false ? connectFirst : !busy && check && (
        <>
          <p className="gh-state" data-testid="github-state">
            {never ? t('Pull once to compare both sides. Files that differ are listed, and nothing is changed before you decide.')
              : behind && changes.length ? t('There are new commits on GitHub, and changes here.')
                : behind ? t('There are new commits on GitHub.')
                  : changes.length ? t('There are changes here that are not on GitHub.') : t('The project and GitHub are the same.')}
          </p>
          {changes.length > 0 && <Changes changes={changes} />}
          {behind ? (
            <>
              <div className="row"><Button variant="primary" size="sm" icon="download" onClick={() => pull()}>{t('Pull')}</Button></div>
              {changes.length > 0 && !never && <p className="gh-note">{t('You can push after pulling.')}</p>}
            </>
          ) : changes.length > 0 && (
            <form className="gh-form" onSubmit={(e) => { e.preventDefault(); if (commitMessage.trim()) push(); }}>
              <div className="op-field">
                <label className="op-field-label" htmlFor="github-message">{t('What did you change?')}</label>
                <input id="github-message" className="op-input" autoComplete="off" maxLength={5000} value={commitMessage} placeholder={t('For example: rewrite the methods section')} onChange={(e) => setCommitMessage(e.target.value)} />
              </div>
              <div className="row"><Button type="submit" variant="primary" size="sm" icon="upload" disabled={!commitMessage.trim()}>{t('Push')}</Button></div>
            </form>
          )}
        </>
      )}
      {!busy && <SkippedFiles files={link.skipped ?? []} />}
      <div className="row">
        {mayWrite && connected && <Button variant="ghost" size="sm" icon="refresh" loading={checking} disabled={busy} onClick={() => { setError(''); setResult(null); void lookAgain(); }}>{t('Refresh')}</Button>}
        {mayLink && <Button variant="ghost" size="sm" disabled={busy} onClick={() => setDialog('unlink')}>{t('Unlink…')}</Button>}
      </div>
      {conflicts && (
        <GitHubConflictsModal projectId={projectId} conflicts={conflicts} busy={busy} progress={progress} error={error} onApply={pull} onClose={() => setConflicts(null)} />
      )}
      {dialogs}
    </div>
  );
}

function Changes({ changes }: { changes: GitHubChange[] }) {
  const { t } = useTranslation();
  const label = { added: t('added'), changed: t('changed'), deleted: t('removed') };
  const tone = { added: 'success', changed: 'warning', deleted: 'danger' } as const;
  return (
    <div>
      <div className="tool-title">{t('Changed here')}</div>
      <ul className="gh-files" data-testid="github-changes">
        {changes.slice(0, SHOWN).map((c) => <li key={c.path}><Badge tone={tone[c.change]}>{label[c.change]}</Badge> <span className="gh-path">{c.path}</span></li>)}
        {changes.length > SHOWN && <li className="muted">{t('and {{count}} more', { count: changes.length - SHOWN })}</li>}
      </ul>
    </div>
  );
}

function Outcome({ result, repo }: { result: GitHubSyncResult; repo: string }) {
  const { t } = useTranslation();
  if (result.conflicts?.length) {
    return (
      <div role="alert" data-testid="github-conflicts">
        <p className="gh-note">{t('Nothing was pulled: these files changed both here and on GitHub.')}</p>
        <ul className="gh-files">{result.conflicts.map((c) => <li key={c.path}><span className="gh-path">{c.path}</span></li>)}</ul>
      </div>
    );
  }
  const counts: [string, string[] | undefined][] = [
    [t('Added'), result.added], [t('Updated'), result.updated], [t('Deleted'), result.deleted], [t('Combined with your changes'), result.merged]
  ];
  return (
    <div role="status" data-testid="github-result">
      <p className="gh-note">
        {result.pushed ? <>{t('Pushed.')} <a href={commitUrl(repo, result.commit ?? '')} target="_blank" rel="noreferrer">{t('See the commit')}</a></>
          : result.upToDate ? (result.pulled ? t('There was nothing new on GitHub.') : t('There was nothing to push.'))
            : t('Pulled. The project as it was before is version #{{n}}.', { n: result.versionNumber })}
      </p>
      {result.pulled && !result.upToDate && (
        <ul className="gh-files">
          {counts.filter(([, files]) => files?.length).map(([label, files]) => (
            <li key={label}>{label}: <span className="gh-path">{files?.slice(0, 10).join(', ')}{(files?.length ?? 0) > 10 ? ` ${t('and {{count}} more', { count: (files?.length ?? 0) - 10 })}` : ''}</span></li>
          ))}
        </ul>
      )}
    </div>
  );
}

function LinkModal({ projectId, onClose, onLinked }: { projectId: string; onClose: () => void; onLinked: () => void }) {
  const { t } = useTranslation();
  const [choice, setChoice] = useState<RepoChoice | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const run = async () => {
    if (!choice || busy) return;
    setBusy(true);
    setError('');
    try {
      const res = await githubSetLink(projectId, choice);
      if (res.ok) return onLinked();
      setError(res.error ?? '');
    } catch (err) {
      setError(message(err));
    }
    setBusy(false);
    return undefined;
  };
  return (
    <Modal title={t('Link a repository')} description={t('Linking changes no files, here or on GitHub.')} onClose={onClose} closeLabel={t('Close')} footer={
      <>
        <Button variant="secondary" onClick={onClose}>{t('取消')}</Button>
        <Button variant="primary" loading={busy} disabled={!choice} onClick={() => void run()}>{t('Link')}</Button>
      </>
    }>
      <form className="gh-form" noValidate onSubmit={(e) => { e.preventDefault(); void run(); }}>
        <RepoPicker onChange={setChoice} disabled={busy} />
        <button type="submit" hidden />
      </form>
      <FieldError message={error || null} />
    </Modal>
  );
}

function UnlinkModal({ projectId, repo, onClose, onUnlinked }: { projectId: string; repo: string; onClose: () => void; onUnlinked: (link: GitHubLink) => void }) {
  const { t } = useTranslation();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const run = async () => {
    setBusy(true);
    try {
      onUnlinked(await githubUnlink(projectId));
    } catch (err) {
      setError(message(err));
      setBusy(false);
    }
  };
  return (
    <Modal title={t('Unlink from GitHub?')} onClose={onClose} closeLabel={t('Close')} footer={
      <>
        <Button variant="secondary" onClick={onClose}>{t('取消')}</Button>
        <Button variant="danger" loading={busy} onClick={() => void run()}>{t('Unlink')}</Button>
      </>
    }>
      <p className="home-modal-text">{t('The files stay as they are, here and in {{repo}}. If you link again, the first pull compares both sides anew.', { repo })}</p>
      <FieldError message={error || null} />
    </Modal>
  );
}
