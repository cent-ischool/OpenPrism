import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';
import { Button, FieldError, Modal } from '@design';
import { githubImport, githubStatus } from '../api/client';
import type { GitHubSkipped, ImportProgress } from '../api/client';
import RepoPicker from './RepoPicker';
import type { RepoChoice } from './RepoPicker';
import { SkippedFiles, SyncProgress } from './githubText';

/** New project from a folder of a GitHub repository (#235). */
export default function GitHubImportModal({ workspace, onClose, onCreated }: {
  workspace: { id: string; name: string };
  onClose: () => void;
  onCreated: (projectId: string) => void;
}) {
  const { t } = useTranslation();
  const [connected, setConnected] = useState<boolean | null>(null);
  const [choice, setChoice] = useState<RepoChoice | null>(null);
  const [name, setName] = useState('');
  const [busy, setBusy] = useState(false);
  const [progress, setProgress] = useState<ImportProgress | null>(null);
  const [error, setError] = useState('');
  const [done, setDone] = useState<{ projectId: string; skipped: GitHubSkipped[] } | null>(null);

  useEffect(() => {
    let live = true;
    githubStatus().then((s) => live && setConnected(Boolean(s.connected))).catch((err: Error) => live && setError(err.message));
    return () => { live = false; };
  }, []);

  const suggested = choice ? choice.folder.split('/').filter(Boolean).pop() || choice.repo.split('/')[1] : '';
  const run = async () => {
    if (!choice || busy) return;
    setBusy(true);
    setError('');
    setProgress(null);
    try {
      const res = await githubImport({ ...choice, name: name.trim(), workspaceId: workspace.id }, setProgress);
      if (!res.ok || !res.projectId) setError(res.error || t('导入失败'));
      else if (res.skipped?.length) setDone({ projectId: res.projectId, skipped: res.skipped }); // said before the editor hides it
      else onCreated(res.projectId);
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const finish = done ? () => onCreated(done.projectId) : onClose;
  return (
    <Modal
      title={t('New project from GitHub')}
      description={t('It will be created in {{workspace}}.', { workspace: workspace.name })}
      onClose={finish}
      closeLabel={t('Close')}
      footer={done ? <Button variant="primary" onClick={finish}>{t('Open the project')}</Button> : (
        <>
          <Button variant="secondary" onClick={onClose}>{t('取消')}</Button>
          {connected && <Button variant="primary" loading={busy} disabled={!choice} onClick={() => void run()}>{t('Create project')}</Button>}
        </>
      )}
    >
      {done ? <SkippedFiles files={done.skipped} /> : connected === false ? (
        <p className="home-modal-text">{t('Connect your GitHub account first.')} <Link to="/account#account-github">{t('Go to your account')}</Link></p>
      ) : connected && (
        <form className="gh-form" noValidate onSubmit={(e) => { e.preventDefault(); void run(); }}>
          <RepoPicker onChange={setChoice} disabled={busy} />
          <div className="op-field">
            <label className="op-field-label" htmlFor="github-project-name">{t('项目名称')}</label>
            <input id="github-project-name" className="op-input" autoComplete="off" value={name} placeholder={suggested} disabled={busy} onChange={(e) => setName(e.target.value)} />
          </div>
          <button type="submit" hidden />
        </form>
      )}
      {busy && <SyncProgress progress={progress} />}
      <FieldError message={error || null} />
    </Modal>
  );
}
