import React from 'react';
import { useLocale } from './i18n/locale-context';

export function AutoSubmitNotice() {
  const { t } = useLocale();
  return <>
    <strong>{t.automation.autoSubmitUnavailable}</strong>{' '}
    <span>{t.automation.autoSubmitExplanation}</span>
  </>;
}
