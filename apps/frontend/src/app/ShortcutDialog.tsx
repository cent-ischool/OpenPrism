import { useState } from 'react';
import type { KeyboardEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { Button, FieldError, Modal } from '@design';
import { DEFAULT_AI_KEY, shortcutFrom, shortcutLabel } from './shortcut';

/** Choose the key that opens the Ask AI bar: press it in the field, then save. Kept in this browser. */
export default function ShortcutDialog({ value, onSave, onClose }: { value: string; onSave: (key: string) => void; onClose: () => void }) {
  const { t } = useTranslation();
  const [key, setKey] = useState(value);
  const [error, setError] = useState('');

  const onKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
    const plain = !event.ctrlKey && !event.metaKey && !event.altKey;
    if (plain && ['Tab', 'Escape', 'Enter'].includes(event.key)) return; // move on, close, save
    event.preventDefault();
    const pressed = shortcutFrom(event.nativeEvent);
    if (!pressed) return;
    const label = pressed.key ? shortcutLabel(pressed.key) : '';
    if (pressed.problem) {
      setError({
        modifier: t('Hold Ctrl, Cmd or Alt together with the key.'),
        editor: t('{{key}} already does something in the editor.', { key: label }),
        browser: t('{{key}} belongs to the browser.', { key: label }),
        unsupported: t('Use a letter, a digit or a function key.')
      }[pressed.problem]);
      return;
    }
    setError('');
    setKey(pressed.key);
  };

  return (
    <Modal
      title={t('Ask AI shortcut')}
      description={t('The key that opens Ask AI while you are in the editor. It applies to this browser.')}
      closeLabel={t('Close')}
      onClose={onClose}
      footer={
        <>
          <Button variant="ghost" disabled={key === DEFAULT_AI_KEY} onClick={() => { setKey(DEFAULT_AI_KEY); setError(''); }}>
            {t('Reset to {{key}}', { key: shortcutLabel(DEFAULT_AI_KEY) })}
          </Button>
          <Button variant="primary" onClick={() => onSave(key)}>{t('Save')}</Button>
        </>
      }
    >
      <form className="op-field" onSubmit={(e) => { e.preventDefault(); onSave(key); }}>
        <label className="op-field-label" htmlFor="ai-shortcut">{t('Press the new shortcut')}</label>
        <input id="ai-shortcut" className="op-input" readOnly autoFocus value={shortcutLabel(key)} onKeyDown={onKeyDown}
          aria-invalid={error ? true : undefined} aria-describedby={error ? 'ai-shortcut-error' : undefined} />
        <FieldError id="ai-shortcut-error" message={error || null} />
      </form>
    </Modal>
  );
}
