import { useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Badge, Button, FieldError, Modal, SegmentedControl } from '@design';
import { getFile, githubFile, projectFile } from '../api/client';
import type { GitHubChoice, GitHubConflict, ImportProgress } from '../api/client';
import { renderPdfPages } from './pageImages';
import { SplitDiffView, buildSplitDiff } from './SplitDiff';
import { formatBytes } from './WorkspaceStorageBlock';
import { SyncProgress } from './githubText';

type Keep = GitHubChoice['keep'];
const IMAGES: Record<string, string> = {
  png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg', gif: 'image/gif', webp: 'image/webp', svg: 'image/svg+xml', pdf: 'application/pdf'
};
const imageType = (path: string) => IMAGES[path.split('.').pop()?.toLowerCase() ?? ''];

/** Files that changed here and on GitHub: keep one side of each, then the whole pull is applied at once (#233). */
export default function GitHubConflictsModal({ projectId, conflicts, busy, progress, error, onApply, onClose }: {
  projectId: string;
  conflicts: GitHubConflict[];
  busy: boolean;
  progress: ImportProgress | null;
  error: string;
  onApply: (choices: Record<string, GitHubChoice>) => void;
  /** Leaves everything as it is. */
  onClose: () => void;
}) {
  const { t } = useTranslation();
  // Kept across attempts. A choice names the two contents it was made about: after a change on either side it no longer counts.
  const [choices, setChoices] = useState<Record<string, GitHubChoice>>({});
  const [selected, setSelected] = useState('');
  const [asked, setAsked] = useState(conflicts);
  const [again, setAgain] = useState(false);
  useEffect(() => {
    if (conflicts !== asked) {
      setAsked(conflicts);
      setAgain(true);
    }
  }, [conflicts, asked]);

  const choiceFor = (c: GitHubConflict): Keep | '' => {
    const made = choices[c.path];
    return made && made.mine === c.mine && made.theirs === c.theirs ? made.keep : '';
  };
  const choose = (files: GitHubConflict[], keep: Keep) =>
    setChoices((prev) => ({ ...prev, ...Object.fromEntries(files.map((c) => [c.path, { keep, mine: c.mine, theirs: c.theirs }])) }));
  const current = conflicts.find((c) => c.path === selected) ?? conflicts[0];
  const chosen = conflicts.filter((c) => choiceFor(c)).length;
  const keepLabel: Record<Keep, string> = { mine: t('Keep mine'), theirs: t("Use GitHub's") };

  return (
    <Modal
      size="full"
      title={t('Changed here and on GitHub')}
      description={t('Choose which one to keep for each file. Nothing changes until you apply. The project as it is now is saved in Versions first.')}
      onClose={() => { if (!busy) onClose(); }}
      closeLabel={t('Close')}
      footer={
        <>
          <span className="muted" role="status">{t('{{n}} of {{total}} chosen', { n: chosen, total: conflicts.length })}</span>
          <Button variant="secondary" disabled={busy} onClick={onClose}>{t('取消')}</Button>
          <Button variant="primary" loading={busy} disabled={chosen < conflicts.length} onClick={() => onApply(choices)}>{t('Apply')}</Button>
        </>
      }
    >
      <div className="version-compare" data-testid="github-conflicts-dialog">
        {busy ? <SyncProgress progress={progress} /> : again && !error && (
          <p className="gh-note" role="alert">{t('Nothing was changed: these files changed again while you were choosing. Look at them once more.')}</p>
        )}
        <FieldError message={busy ? null : error || null} />
        {conflicts.length > 1 && (
          <div className="gh-all">
            <span className="muted">{t('For all files:')}</span>
            <Button size="sm" variant="ghost" disabled={busy} onClick={() => choose(conflicts, 'mine')}>{keepLabel.mine}</Button>
            <Button size="sm" variant="ghost" disabled={busy} onClick={() => choose(conflicts, 'theirs')}>{keepLabel.theirs}</Button>
          </div>
        )}
        <div className="version-compare-body">
          <div className="version-compare-files">
            {conflicts.map((c) => {
              const keep = choiceFor(c);
              return (
                <button key={c.path} type="button" className="version-row" aria-pressed={c === current} data-testid="github-conflict" data-path={c.path} onClick={() => setSelected(c.path)}>
                  <span className="version-compare-path">{c.path}</span>
                  <Badge tone={keep ? 'success' : 'warning'}>{keep ? keepLabel[keep] : t('Not chosen yet')}</Badge>
                </button>
              );
            })}
          </div>
          {current && (
            <div className="version-compare-diff gh-conflict">
              <SegmentedControl
                label={t('Which {{path}} to keep', { path: current.path })}
                value={choiceFor(current)}
                onChange={(keep) => { if (keep) choose([current], keep); }}
                options={[{ value: 'mine', label: keepLabel.mine, disabled: busy }, { value: 'theirs', label: keepLabel.theirs, disabled: busy }]}
              />
              <Sides key={`${current.path} ${current.mine} ${current.theirs}`} projectId={projectId} conflict={current} />
            </div>
          )}
        </div>
      </div>
    </Modal>
  );
}

/** Both sides of one file. */
function Sides({ projectId, conflict }: { projectId: string; conflict: GitHubConflict }) {
  const { t } = useTranslation();
  const { path, mine, theirs } = conflict;
  const [texts, setTexts] = useState<{ mine: string; theirs: string } | null>(null);
  const [pictures, setPictures] = useState<{ mine: string; theirs: string } | null>(null);
  const [error, setError] = useState('');
  const isText = conflict.kind === 'text';
  const type = isText ? undefined : imageType(path);

  useEffect(() => {
    let live = true;
    const urls: string[] = [];
    const fail = (err: Error) => live && setError(err.message);
    if (isText) {
      Promise.all([mine === null ? '' : getFile(projectId, path).then((f) => f.content), theirs === null ? '' : githubFile(projectId, path, theirs).then((b) => b.text())])
        .then(([a, b]) => live && setTexts({ mine: a, theirs: b })).catch(fail);
    } else if (type) {
      const picture = async (blob: Blob) => {
        if (type === 'application/pdf') {
          const [page] = await renderPdfPages(await blob.arrayBuffer(), { maxPages: 1, width: 800 });
          return page ? `data:${page.mime};base64,${page.base64}` : '';
        }
        const url = URL.createObjectURL(new Blob([blob], { type }));
        if (live) urls.push(url);
        else URL.revokeObjectURL(url);
        return url;
      };
      Promise.all([mine === null ? '' : projectFile(projectId, path).then(picture), theirs === null ? '' : githubFile(projectId, path, theirs).then(picture)])
        .then(([a, b]) => live && setPictures({ mine: a, theirs: b })).catch(fail);
    }
    return () => { live = false; urls.forEach((url) => URL.revokeObjectURL(url)); };
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  const rows = useMemo(() => (texts ? buildSplitDiff(texts.mine, texts.theirs) : []), [texts]);
  const gone = mine === null ? t('You deleted this file here.') : theirs === null ? t('This file was deleted on GitHub.') : '';
  const side = (name: string, mark: string | null, size: number | null, src: string | undefined) => (
    <figure className="gh-side">
      <figcaption>{name}{size !== null && ` · ${formatBytes(size)}`}</figcaption>
      {mark === null ? <span className="muted">{t('Deleted')}</span> : src ? <img src={src} alt={`${name}: ${path}`} /> : !type && <span className="muted">{t('Binary file, contents not shown.')}</span>}
    </figure>
  );
  return (
    <>
      {gone && <p className="gh-note">{gone}</p>}
      <FieldError message={error || null} />
      {(isText ? !texts : type && !pictures) && !error && <div className="muted" role="status">{t('Loading…')}</div>}
      {isText ? texts && <SplitDiffView rows={rows} titles={[t('Mine'), 'GitHub']} /> : (
        <div className="gh-sides">
          {side(t('Mine'), mine, conflict.mineSize, pictures?.mine)}
          {side('GitHub', theirs, conflict.theirsSize, pictures?.theirs)}
        </div>
      )}
    </>
  );
}
