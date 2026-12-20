import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

const css = readFileSync(fileURLToPath(new URL('./style.css', import.meta.url)), 'utf8');
const tokens = ['color-bg', 'color-surface', 'color-surface-raised', 'color-border', 'color-border-control', 'color-text', 'color-muted', 'color-subtle', 'color-primary', 'color-primary-hover', 'color-primary-text', 'color-accent', 'color-link', 'color-selection', 'color-selection-text', 'color-selection-text-native', 'color-focus', 'color-error-border', 'color-success', 'color-success-bg', 'color-success-border', 'color-warning', 'color-warning-bg', 'color-warning-border', 'color-danger', 'color-danger-bg', 'color-danger-border', 'color-info', 'color-info-bg', 'color-info-border', 'color-disabled', 'color-disabled-text', 'color-disabled-border', 'color-hover', 'color-active', 'color-scrim', 'color-caret', 'color-scrollbar-thumb', 'color-scrollbar-track'];

function themeBlock(theme: 'light' | 'dark'): string {
  const start = theme === 'light' ? css.indexOf(':root {') : css.indexOf(':root[data-theme="dark"] {');
  const end = css.indexOf('\n}', start);
  return css.slice(start, end);
}

function color(block: string, token: string): string {
  const match = block.match(new RegExp(`--${token}:\\s*(#[0-9A-Fa-f]{6})`));
  if (!match) throw new Error(`Missing hex token ${token}`);
  return match[1];
}

function luminance(hex: string): number {
  const rgb = hex.slice(1).match(/.{2}/g)!.map(value => parseInt(value, 16) / 255).map(value => value <= .04045 ? value / 12.92 : ((value + .055) / 1.055) ** 2.4);
  return .2126 * rgb[0] + .7152 * rgb[1] + .0722 * rgb[2];
}

function contrast(a: string, b: string): number {
  const values = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (values[0] + .05) / (values[1] + .05);
}

describe('Career Ledger design tokens', () => {
  it('uses the approved shared sizing and radius contract', () => {
    expect(css).toMatch(/--height-control:\s*40px/);
    expect(css).toMatch(/--height-control-touch:\s*44px/);
    expect(css).toMatch(/--nav-height:\s*95px/);
    expect(css).toMatch(/--radius-control:\s*6px/);
    expect(css).toMatch(/--radius-row:\s*4px/);
    expect(css).toMatch(/--radius-group:\s*4px/);
    expect(css).toMatch(/--layout-rail:\s*248px/);
    expect(css).toMatch(/--layout-rail-compact:\s*224px/);
    expect(css).toMatch(/--layout-content:\s*1380px/);
    expect(css).toContain('width:var(--layout-rail);flex:0 0 var(--layout-rail)');
    expect(css).toContain('max-width:var(--layout-content)');
  });
  it('keeps form control sizing scoped and preserves text-area and comparison text sizes', () => {
    expect(css).toContain('input[type="checkbox"],input[type="radio"]');
    expect(css).toMatch(/textarea \{[^}]*min-height:75px/);
    expect(css).toContain('input:not([type="checkbox"]):not([type="radio"]):not([type="range"]):not([type="file"]),select {');
    expect(css).toContain('font-size:var(--type-sm)');
    expect(css).toMatch(/\.resume-comparison-texts pre \{ font-size:\.9rem; \}/);
    expect(css).toMatch(/\.application-tracking time/);
    expect(css).toMatch(/\.job-card-field-label/);
  });
  it('gives quiet buttons explicit hover, active and disabled styles',()=>{
    expect(css).toContain('.ui-button-quiet,button.quiet');
    expect(css).toContain('.ui-button-quiet:hover:not(:disabled),button.quiet:hover:not(:disabled)');
    expect(css).toContain('.ui-button-quiet:active:not(:disabled),button.quiet:active:not(:disabled)');
    expect(css).toContain('.ui-button.ui-button-quiet:disabled,button.quiet:disabled');
  });
  for (const theme of ['light', 'dark'] as const) {
    const block = themeBlock(theme);
    it(`${theme} defines the complete semantic palette`, () => {
      expect(block).toContain('color-scheme:');
      for (const token of tokens) expect(block, token).toMatch(new RegExp(`--${token}:`));
    });
    it(`${theme} text and control indicators meet contrast thresholds`, () => {
      const bg = color(block, 'color-bg');
      const surface = color(block, 'color-surface');
      expect(contrast(color(block, 'color-text'), bg)).toBeGreaterThanOrEqual(4.5);
      expect(contrast(color(block, 'color-muted'), surface)).toBeGreaterThanOrEqual(4.5);
      expect(contrast(color(block, 'color-primary'), bg)).toBeGreaterThanOrEqual(3);
      expect(contrast(color(block, 'color-primary-text'), color(block, 'color-primary'))).toBeGreaterThanOrEqual(4.5);
      expect(contrast(color(block, 'color-selection-text-native'), color(block, 'color-primary'))).toBeGreaterThanOrEqual(4.5);
      expect(contrast(color(block, 'color-border-control'), surface)).toBeGreaterThanOrEqual(3);
      expect(contrast(color(block, 'color-focus'), bg)).toBeGreaterThanOrEqual(3);
      expect(contrast(color(block, 'color-disabled-border'), color(block, 'color-disabled'))).toBeGreaterThanOrEqual(3);
      for (const state of ['success', 'warning', 'danger', 'info']) {
        expect(contrast(color(block, `color-${state}`), color(block, `color-${state}-bg`)), state).toBeGreaterThanOrEqual(4.5);
      }
    });
    it(`${theme} rail brand text meets normal-text contrast`,()=>{
      expect(css).toContain('.sidebar .brand span{color:var(--color-rail-text)}');
      expect(contrast(color(block,'color-rail-text'),color(block,'color-rail'))).toBeGreaterThanOrEqual(4.5);
    });
  }
});
