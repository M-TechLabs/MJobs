import { expect, test } from 'vitest';
import { LOCALE_STORAGE_KEY, catalogFor, message, messageCatalog, supportedLocale } from './catalog';

function flattenKeys(value: Record<string, unknown>, prefix = ''): string[] {
  const keys: string[] = [];
  for (const [key, entry] of Object.entries(value)) {
    const path = prefix ? `${prefix}.${key}` : key;
    if (entry && typeof entry === 'object') {
      keys.push(...flattenKeys(entry as Record<string, unknown>, path));
    } else {
      keys.push(path);
    }
  }
  return keys.sort();
}

function collectLeafValues(value: Record<string, unknown>): string[] {
  const values: string[] = [];
  for (const entry of Object.values(value)) {
    if (entry && typeof entry === 'object') {
      values.push(...collectLeafValues(entry as Record<string, unknown>));
    } else {
      values.push(String(entry));
    }
  }
  return values;
}

test('Spanish UI catalog resolves without changing domain data', () => {
  expect(message('es', 'documentLanguage')).toBe('Idioma del documento');
  expect(message('es-MX', 'sourceLanguage')).toBe('Idioma de origen');
  expect(catalogFor('es').nav.tabs.Documents).toBe('Documentos');
  expect(catalogFor('es-MX').documentLibrary.title).toBe('Biblioteca de documentos');
  expect(catalogFor('fr-CA').documentArchive.title).toBe('Document archive');
});

test('supported locales have the same message keys and non-empty Unicode copy', () => {
  const keys = flattenKeys(messageCatalog.en);
  expect(flattenKeys(messageCatalog.es)).toEqual(keys);
  for (const locale of Object.values(messageCatalog)) {
    for (const value of collectLeafValues(locale)) {
      expect(value.trim()).toBeTruthy();
    }
  }
});

test('locale selection uses browser language roots and falls back to English', () => {
  expect(supportedLocale('es-MX')).toBe('es');
  expect(supportedLocale('fr-CA')).toBe('en');
  expect(supportedLocale(null)).toBe('en');
  expect(LOCALE_STORAGE_KEY).toBe('mjobs.ui.locale');
  expect(message('es', 'title')).toBe('Currículos y cartas de presentación');
});
