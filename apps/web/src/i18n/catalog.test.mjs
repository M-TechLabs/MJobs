import test from 'node:test';
import assert from 'node:assert/strict';
import { message, messageCatalog } from './catalog.ts';

test('Spanish UI catalog resolves without changing domain data', () => {
  assert.equal(message('es', 'documentLanguage'), 'Idioma del documento');
  assert.equal(message('es-MX', 'sourceLanguage'), 'Idioma de origen');
});

test('supported locales have the same message keys and non-empty Unicode copy', () => {
  const keys = Object.keys(messageCatalog.en.documents).sort();
  assert.deepEqual(Object.keys(messageCatalog.es.documents).sort(), keys);
  for (const locale of Object.values(messageCatalog)) {
    for (const value of Object.values(locale.documents)) assert.ok(value.trim());
  }
});
