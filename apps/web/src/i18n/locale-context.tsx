import React, { createContext, useContext, useEffect, useMemo, useState } from 'react';
import {
  LOCALE_STORAGE_KEY,
  catalogFor,
  supportedLocale,
  type MessageCatalog,
  type SupportedLocale,
} from './catalog';

export type LocaleContextValue = {
  locale: SupportedLocale;
  setLocale: (next: SupportedLocale) => void;
  t: MessageCatalog;
  hasProvider: boolean;
};

const defaultLocaleValue: LocaleContextValue = {
  locale: 'en',
  setLocale: () => undefined,
  t: catalogFor('en'),
  hasProvider: false,
};

const LocaleContext = createContext<LocaleContextValue>(defaultLocaleValue);

export function readInitialLocale(): SupportedLocale {
  try {
    const stored = window.localStorage.getItem(LOCALE_STORAGE_KEY);
    if (stored) return supportedLocale(stored);
  } catch { /* Fall through to the browser language when storage is unavailable. */ }
  try {
    return supportedLocale(window.navigator.language);
  } catch {
    return 'en';
  }
}

export function LocaleProvider({
  children,
  locale: controlledLocale,
  onLocaleChange,
}: {
  children: React.ReactNode;
  locale?: SupportedLocale;
  onLocaleChange?: (next: SupportedLocale) => void;
}) {
  const [internalLocale, setInternalLocale] = useState<SupportedLocale>(
    () => controlledLocale ?? readInitialLocale(),
  );
  const locale = controlledLocale ?? internalLocale;

  useEffect(() => {
    if (controlledLocale !== undefined) return;
    const root = document.documentElement;
    const previous = root.getAttribute('lang');
    root.lang = locale;
    try { window.localStorage.setItem(LOCALE_STORAGE_KEY, locale); }
    catch { /* Keep the selected locale for this view when storage is unavailable. */ }
    return () => {
      if (previous === null) root.removeAttribute('lang');
      else root.setAttribute('lang', previous);
    };
  }, [controlledLocale, locale]);

  const setLocale = onLocaleChange ?? setInternalLocale;
  const value = useMemo<LocaleContextValue>(
    () => ({ locale, setLocale, t: catalogFor(locale), hasProvider: true }),
    [locale, setLocale],
  );

  return <LocaleContext.Provider value={value}>{children}</LocaleContext.Provider>;
}

/**
 * Returns the active UI locale and translated message catalog.
 * Safely defaults to English when rendered outside a LocaleProvider.
 */
export function useLocale(): LocaleContextValue {
  return useContext(LocaleContext);
}
