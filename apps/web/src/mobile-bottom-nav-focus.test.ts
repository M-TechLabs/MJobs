import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

const shellCss = readFileSync(
  fileURLToPath(new URL('./shell.css', import.meta.url)),
  'utf8',
).replace(/\/\*[\s\S]*?\*\//g, '');
const styleCss = readFileSync(
  fileURLToPath(new URL('./style.css', import.meta.url)),
  'utf8',
).replace(/\/\*[\s\S]*?\*\//g, '');

describe('mobile bottom navigation focus ring contract', () => {
  it('keeps the 3px focus ring inside bottom-nav buttons without changing layout or colour', () => {
    expect(shellCss).toMatch(
      /@media \(max-width: 780px\) \{\s*\.layout > \.mobile-bottom-nav > button:focus-visible \{\s*outline-offset: -3px;\s*\}\s*\}/,
    );
    const shellRule = shellCss.match(
      /\.layout > \.mobile-bottom-nav > button:focus-visible\s*\{([^}]*)\}/,
    );
    expect(shellRule).not.toBeNull();
    expect(shellRule![1].trim()).toBe('outline-offset: -3px;');
    expect(styleCss).toMatch(
      /button:focus-visible[^{]*\{[^}]*outline:3px solid var\(--color-focus\)/,
    );
  });
});
