import { useEffect, useState } from 'react';
import type { FormEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { Button, FieldError } from '@design';
import { githubConnect, githubDisconnect, githubStatus } from '../api/client';
import type { GitHubStatus } from '../api/client';

const NEW_TOKEN_URL = 'https://github.com/settings/personal-access-tokens/new';
const message = (err: unknown) => (err instanceof Error ? err.message : String(err));

/** Account settings: the person's own GitHub token (#230). The token is only ever sent, never read back. */
export default function GitHubSection({ onChanged }: { onChanged: () => void }) {
  const { t, i18n } = useTranslation();
  const [status, setStatus] = useState<GitHubStatus | null>(null);
  const [editing, setEditing] = useState(false);
  const [token, setToken] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [disconnected, setDisconnected] = useState(false);

  useEffect(() => {
    let live = true;
    githubStatus().then((s) => live && setStatus(s)).catch((err) => live && setError(message(err)));
    return () => { live = false; };
  }, []);

  const run = async (call: () => Promise<GitHubStatus>, done: () => void) => {
    setBusy(true);
    setError('');
    try {
      const res = await call();
      if (!res.ok) throw new Error(res.error);
      setStatus(res);
      done();
      onChanged();
    } catch (err) {
      setError(message(err));
    } finally {
      setBusy(false);
    }
  };
  const close = () => { setEditing(false); setToken(''); setError(''); };
  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (!token.trim()) return setError(t('Enter your GitHub token.'));
    setDisconnected(false);
    void run(() => githubConnect(token.trim()), close);
  };

  // Links from the editor and the project list lead here.
  useEffect(() => {
    if (status && window.location.hash === '#account-github') document.getElementById('account-github')?.scrollIntoView();
  }, [status !== null]); // eslint-disable-line react-hooks/exhaustive-deps

  const connected = Boolean(status?.connected);
  const expires = status?.expiresAt ? new Date(status.expiresAt) : null;
  const date = expires?.toLocaleDateString(i18n.language);
  return (
    <section className="account-section" aria-labelledby="account-github">
      <h2 id="account-github">GitHub</h2>
      <p>{t('Connect GitHub to bring a paper from one of your repositories into a project, and to send your changes back.')}</p>
      {connected && (
        <p data-testid="github-account">
          {t('Connected as {{username}} (token …{{last}}).', { username: status?.username, last: status?.lastFour })}{' '}
          {expires && (expires > new Date() ? t('The token expires on {{date}}.', { date }) : t('The token expired on {{date}}. Replace it with a new one.', { date }))}
        </p>
      )}
      {disconnected && <p role="status">{t('Disconnected. OpenPrism no longer has the token. You can also delete it on GitHub, under Settings, Developer settings.')}</p>}
      {status && (editing || !connected) ? (
        <form className="account-form" onSubmit={submit} noValidate>
          <div>
            <h3 className="account-sub">{t('How to make a token')}</h3>
            <ol className="account-steps">
              <li><a href={NEW_TOKEN_URL} target="_blank" rel="noreferrer">{t("Open GitHub's page for a new fine-grained token")}</a></li>
              <li>{t('Under Repository access choose “Only select repositories” and pick the ones you need.')}</li>
              <li>{t('Under Permissions, Repository permissions, set Contents to “Read and write”.')}</li>
              <li>{t('Generate the token, copy it and paste it here.')}</li>
            </ol>
          </div>
          <div className="op-field">
            <label className="op-field-label" htmlFor="github-token">{t('GitHub token')}</label>
            <input id="github-token" className="op-input" type="password" autoComplete="off" spellCheck={false} value={token} onChange={(e) => setToken(e.target.value)} />
            <span className="op-field-help">{t('It is stored encrypted and never shown again. Only you can use it.')}</span>
          </div>
          <FieldError message={error || null} />
          <div className="account-actions">
            <Button type="submit" variant="primary" loading={busy}>{t('Connect')}</Button>
            {connected && <Button type="button" variant="secondary" onClick={close}>{t('Cancel')}</Button>}
          </div>
        </form>
      ) : (
        <>
          <FieldError message={error || null} />
          {connected && (
            <div className="account-actions">
              <Button variant="secondary" onClick={() => setEditing(true)}>{t('Replace the token…')}</Button>
              <Button variant="secondary" loading={busy} onClick={() => void run(githubDisconnect, () => setDisconnected(true))}>{t('Disconnect')}</Button>
            </div>
          )}
        </>
      )}
    </section>
  );
}
