import { useTranslation } from 'react-i18next';
import type { AiUsage } from '../api/client';

/** What an AI setting was used for: requests, and tokens once a provider has reported any (some never do). */
export default function AiUsageLine({ usage, testId }: { usage: AiUsage; testId: string }) {
  const { t, i18n } = useTranslation();
  const n = (value: number) => new Intl.NumberFormat(i18n.language).format(value);
  const { tokens } = usage;
  return (
    <>
      <span className="op-field-help" data-testid={testId}>
        {t('{{today}} requests today, {{month}} in the last 30 days', { today: usage.today, month: usage.last30Days })}
      </span>
      {tokens && tokens.last30Days.input + tokens.last30Days.output > 0 && (
        <span className="op-field-help" data-testid={`${testId}-tokens`}>
          {t('Tokens reported by the provider: {{inToday}} in and {{outToday}} out today, {{inMonth}} in and {{outMonth}} out in the last 30 days', {
            inToday: n(tokens.today.input), outToday: n(tokens.today.output),
            inMonth: n(tokens.last30Days.input), outMonth: n(tokens.last30Days.output)
          })}
        </span>
      )}
    </>
  );
}
