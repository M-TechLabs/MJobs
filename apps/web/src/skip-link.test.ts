import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { expect, it } from 'vitest';

const read = (name: string) => readFileSync(fileURLToPath(new URL(name, import.meta.url)), 'utf8');

it('offers a skip link before the rail that targets the focusable main landmark', () => {
  const main = read('./main.tsx');
  const skip = main.indexOf('<a className="skip-link" href="#main-content">Skip to main content</a>');
  expect(skip).toBeGreaterThan(-1);
  expect(skip).toBeLessThan(main.indexOf('<MainNavigation'));
  expect(main).toContain('<main id="main-content" tabIndex={-1}>');
  const css = read('./style.css');
  expect(css).toContain('.skip-link:focus-visible{transform:none}');
});
