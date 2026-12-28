import { useTranslation } from 'react-i18next';
import type { GitHubSkipped, ImportProgress } from '../api/client';

/** What a sync is doing, for a status line. */
export function syncPhase(t: (key: string, vars?: Record<string, unknown>) => string, p: ImportProgress | null) {
  if (p?.phase === 'download') return t('Downloading file {{n}} of {{total}}…', { n: p.received, total: p.total });
  if (p?.phase === 'upload') return t('Sending file {{n}} of {{total}}…', { n: p.received, total: p.total });
  if (p?.phase === 'save' || p?.phase === 'commit') return t('Saving…');
  return t('Comparing with GitHub…');
}

export function SyncProgress({ progress }: { progress: ImportProgress | null }) {
  const { t } = useTranslation();
  const percent = progress?.percent ?? -1;
  return (
    <div className="op-field">
      <span className="op-field-label" role="status">{syncPhase(t, progress)}</span>
      <div className={`home-progress${percent < 0 ? ' is-indeterminate' : ''}`}><span style={percent >= 0 ? { width: `${percent}%` } : undefined} /></div>
    </div>
  );
}

/** Files that exist on GitHub but cannot be part of a project. */
export function SkippedFiles({ files }: { files: GitHubSkipped[] }) {
  const { t } = useTranslation();
  if (!files.length) return null;
  const why: Record<GitHubSkipped['reason'], string> = {
    lfs: t('stored with Git LFS'), symlink: t('a symbolic link'), submodule: t('a submodule'),
    too_large: t('larger than 50 MB'), name: t('a name OpenPrism cannot use')
  };
  return (
    <div data-testid="github-skipped">
      <p className="gh-note">{t('These files are on GitHub but cannot be part of a project. They stay as they are there:')}</p>
      <ul className="gh-files">
        {files.map((f) => <li key={f.path}><span className="gh-path">{f.path}</span> <span className="muted">{why[f.reason]}</span></li>)}
      </ul>
    </div>
  );
}
