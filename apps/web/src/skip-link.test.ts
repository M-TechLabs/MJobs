import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { expect, it } from 'vitest';
import { catalogFor } from './i18n/catalog';

const read = (name: string) => readFileSync(fileURLToPath(new URL(name, import.meta.url)), 'utf8');

it('offers a skip link before the rail that targets the focusable main landmark', () => {
  const main = read('./main.tsx');
  const skip = main.indexOf('<a className="skip-link" href="#main-content">{t.common.skipToContent}</a>');
  expect(skip).toBeGreaterThan(-1);
  expect(skip).toBeLessThan(main.indexOf('<MainNavigation'));
  expect(main).toContain('<main id="main-content" tabIndex={-1}>');
  expect(catalogFor('en').common.skipToContent).toBe('Skip to main content');
  expect(catalogFor('es').common.skipToContent).toBe('Saltar al contenido principal');
  const css = read('./style.css');
  expect(css).toContain('.skip-link:focus-visible{transform:none}');
});
