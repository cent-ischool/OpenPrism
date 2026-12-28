import { useEffect, useId, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { FieldError, Select } from '@design';
import { githubRepositories, githubRepository } from '../api/client';
import type { GitHubRepository } from '../api/client';

export interface RepoChoice { repo: string; branch: string; folder: string }

const NAME = /^(?:(?:https?:\/\/)?(?:www\.)?github\.com\/|git@github\.com:)?([\w-]+\/[\w.-]+?)(?:\.git)?(?:[/?#].*)?$/i;

/** Choose a repository, one of its branches and a folder. `onChange` gets null until there is a usable choice. */
export default function RepoPicker({ onChange, disabled }: { onChange: (choice: RepoChoice | null) => void; disabled?: boolean }) {
  const { t } = useTranslation();
  const id = useId();
  const [known, setKnown] = useState<string[]>([]);
  const [text, setText] = useState('');
  const [branch, setBranch] = useState('');
  const [folder, setFolder] = useState('');
  const [found, setFound] = useState<GitHubRepository | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const name = NAME.exec(text.trim())?.[1] ?? '';

  useEffect(() => {
    let live = true;
    githubRepositories()
      .then((res) => live && (res.ok ? setKnown((res.repositories ?? []).map((r) => r.name)) : setError(res.error ?? '')))
      .catch((err: Error) => live && setError(err.message));
    return () => { live = false; };
  }, []);

  useEffect(() => {
    setFound(null);
    onChange(null);
    if (!name) {
      setLoading(false);
      return undefined;
    }
    let live = true;
    setLoading(true);
    const timer = window.setTimeout(async () => { // the name is still being typed
      let res: GitHubRepository;
      try {
        res = await githubRepository(name, branch);
      } catch (err) {
        res = { ok: false, error: (err as Error).message };
      }
      if (!live) return;
      setLoading(false);
      setError(res.ok ? '' : res.error ?? '');
      if (res.ok) setFound(res);
    }, known.includes(name) ? 0 : 500);
    return () => { live = false; window.clearTimeout(timer); };
  }, [name, branch]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (found?.branch && found.name) onChange({ repo: found.name, branch: found.branch, folder: folder.trim() });
  }, [found, folder]); // eslint-disable-line react-hooks/exhaustive-deps

  const branches = found?.branches ?? (branch ? [branch] : []);
  return (
    <>
      <div className="op-field">
        <label className="op-field-label" htmlFor={`${id}-repo`}>{t('Repository')}</label>
        <input id={`${id}-repo`} className="op-input" autoComplete="off" spellCheck={false} list={`${id}-repos`} value={text} disabled={disabled}
          placeholder="owner/name" aria-describedby={`${id}-repo-help`} onChange={(e) => { setText(e.target.value); setBranch(''); setError(''); }} />
        <datalist id={`${id}-repos`}>{known.map((r) => <option key={r} value={r} />)}</datalist>
        <span className="op-field-help" id={`${id}-repo-help`} role="status">
          {loading ? t('Looking on GitHub…') : t('Choose one your token can reach, or paste its address.')}
        </span>
        <FieldError message={error || null} />
      </div>
      <div className="op-field">
        <label className="op-field-label" htmlFor={`${id}-branch`}>{t('Branch')}</label>
        <Select id={`${id}-branch`} value={branch || found?.branch || ''} placeholder="—" disabled={disabled || !branches.length}
          options={branches.map((b) => ({ value: b, label: b }))} onChange={setBranch} />
      </div>
      <div className="op-field">
        <label className="op-field-label" htmlFor={`${id}-folder`}>{t('Folder')}</label>
        <input id={`${id}-folder`} className="op-input" autoComplete="off" spellCheck={false} list={`${id}-folders`} value={folder} disabled={disabled || !found}
          placeholder={t('The whole repository')} aria-describedby={`${id}-folder-help`} onChange={(e) => setFolder(e.target.value)} />
        <datalist id={`${id}-folders`}>{(found?.folders ?? []).map((f) => <option key={f} value={f} />)}</datalist>
        <span className="op-field-help" id={`${id}-folder-help`}>{t('Give the folder of the paper, for example paper. Everything outside it stays out of OpenPrism.')}</span>
      </div>
    </>
  );
}
