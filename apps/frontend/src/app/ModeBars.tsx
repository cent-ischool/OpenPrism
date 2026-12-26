import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Button, Icon, Select, useWorkspace } from '@design';
import { stopViewing } from '../api/auth';
import type { Account } from '../api/client';

/** On every page while a superadmin views the app as someone else. */
export function ViewingBar({ account }: { account: Account }) {
  const { t } = useTranslation();
  const [stopping, setStopping] = useState(false);
  const minutesLeft = () => Math.max(0, Math.ceil((Date.parse(account.viewAs!.expiresAt) - Date.now()) / 60_000));
  const [left, setLeft] = useState(minutesLeft);
  useEffect(() => {
    const timer = setInterval(() => setLeft(minutesLeft()), 10_000);
    return () => clearInterval(timer);
  }, [account.viewAs!.expiresAt]);
  return (
    <div className="mode-bar" role="status" data-testid="viewing-bar">
      <Icon name="eye" />
      <span className="mode-bar-text">
        <strong>{t('Viewing as {{who}}', { who: account.name ? `${account.name} (${account.email})` : account.email })}</strong>{' '}
        {t('You can look, but not change anything. {{count}} min left.', { count: left })}
      </span>
      <Button size="sm" loading={stopping} onClick={() => { setStopping(true); void stopViewing(); }}>{t('Stop viewing')}</Button>
    </div>
  );
}

/** While an owner or admin previews their workspace as another role. The UI only: their own access does not change. */
export function PreviewBar() {
  const { t } = useTranslation();
  const { preview, active } = useWorkspace();
  if (!preview?.role) return null;
  return (
    <div className="mode-bar" role="status" data-testid="preview-bar">
      <Icon name="eye" />
      <span className="mode-bar-text">
        <strong>{t('Previewing {{workspace}} as', { workspace: active.name })}</strong>{' '}
        <Select size="sm" ariaLabel={t('Role to preview')} value={preview.role} onChange={(role) => preview.set(role)}
          options={preview.roles.map((role) => ({ value: role, label: t(role) }))} />{' '}
        {t('Only what you see changes, not your own access.')}
      </span>
      <Button size="sm" onClick={() => preview.set(null)}>{t('Exit preview')}</Button>
    </div>
  );
}
