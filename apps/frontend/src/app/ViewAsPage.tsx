import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Button, Icon } from '@design';
import { openViewAs } from '../api/client';

// The code works once, and StrictMode mounts twice: read and remove it from the address when the module first runs the page.
let pending: Promise<void> | null = null;

function takeCode(): Promise<void> | null {
  const code = window.location.hash.slice(1);
  if (code) {
    window.history.replaceState(null, '', '/view-as');
    pending = openViewAs(code);
  }
  return pending;
}

/** `/view-as#<code>`: where the admin's *View as this person* lands. It also says when viewing has ended. */
export default function ViewAsPage() {
  const { t } = useTranslation();
  const [error, setError] = useState('');
  const [opening, setOpening] = useState(true);
  const ended = new URLSearchParams(window.location.search).get('ended');

  useEffect(() => {
    const opened = takeCode();
    if (!opened) setOpening(false);
    else opened.catch((err) => { setError((err as Error).message); setOpening(false); }); // success loads a new page
  }, []);

  const message = opening ? t('Opening the app as this person…')
    : error ? t(error)
    : ended === 'expired' ? t('The time for viewing this account has run out, or it was ended.')
    : ended ? t('You stopped viewing this account.')
    : t('Start from a user’s page in the admin.');
  return (
    <div className="op-signed-out" data-testid="view-as-page">
      <div className="view-as-card">
        <Icon name="eye" />
        <p role={error ? 'alert' : 'status'}>{message}</p>
        {!opening && <Button variant="primary" onClick={() => window.location.assign('/projects')}>{t('Go to my own account')}</Button>}
      </div>
    </div>
  );
}
