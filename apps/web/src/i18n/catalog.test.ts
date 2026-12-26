import { expect, test } from 'vitest';
import { LOCALE_STORAGE_KEY, message, messageCatalog, supportedLocale } from './catalog';

test('Spanish UI catalog resolves without changing domain data', () => {
  expect(message('es', 'documentLanguage')).toBe('Idioma del documento');
  expect(message('es-MX', 'sourceLanguage')).toBe('Idioma de origen');
});

test('supported locales have the same message keys and non-empty Unicode copy', () => {
  const keys = Object.keys(messageCatalog.en.documents).sort();
  expect(Object.keys(messageCatalog.es.documents).sort()).toEqual(keys);
  for (const locale of Object.values(messageCatalog)) {
    for (const value of Object.values(locale.documents)) expect(value.trim()).toBeTruthy();
  }
});

test('locale selection uses browser language roots and falls back to English', () => {
  expect(supportedLocale('es-MX')).toBe('es');
  expect(supportedLocale('fr-CA')).toBe('en');
  expect(supportedLocale(null)).toBe('en');
  expect(LOCALE_STORAGE_KEY).toBe('mjobs.ui.locale');
  expect(message('es', 'title')).toBe('Currículos y cartas de presentación');
});
