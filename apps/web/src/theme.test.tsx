import React from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import {describe, expect, it} from 'vitest';
import {readThemePreference, resolveTheme, saveThemePreference, ResponsiveThemeControl, ThemeControl} from './theme';
import {JSDOM} from 'jsdom';

describe('workspace appearance', () => {
  it('follows the system until a valid explicit preference is saved', () => {
    for (const value of [null, '', 'invalid', '<script>', 'DARK']) {
      expect(readThemePreference({getItem: () => value})).toBe('system');
    }
    for (const value of ['light', 'dark', 'system'] as const) {
      expect(readThemePreference({getItem: () => value})).toBe(value);
    }
    expect(resolveTheme('system', true)).toBe('dark');
    expect(resolveTheme('system', false)).toBe('light');
    expect(resolveTheme('light', true)).toBe('light');
    expect(resolveTheme('dark', false)).toBe('dark');
  });

  it('handles denied reads and writes without breaking appearance controls', () => {
    expect(readThemePreference({getItem: () => {throw new Error('denied');}})).toBe('system');
    expect(saveThemePreference({setItem: () => {throw new Error('quota');}}, 'dark')).toBe(false);
    const saved: string[] = [];
    expect(saveThemePreference({setItem: (key, value) => saved.push(key, value)}, 'dark')).toBe(true);
    expect(saved).toEqual(['mjobs-theme', 'dark']);
  });

  it('renders a labeled native keyboard control without requiring browser globals', () => {
    const html = renderToStaticMarkup(<ThemeControl/>);
    expect(html).toContain('Appearance');
    expect(html).toContain('System');
    expect(html).toContain('Light');
    expect(html).toContain('Dark');
    expect(html).toContain('for="workspace-theme"');
    expect(html).toContain('<select id="workspace-theme"');
  });

  it('renders uniquely labeled desktop and mobile Appearance controls for their responsive viewports', () => {
    const document=new JSDOM(renderToStaticMarkup(<ResponsiveThemeControl servicesStatus="ready"/>)).window.document;
    const selects=document.querySelectorAll('select[id^="workspace-theme"]');
    expect(selects).toHaveLength(2);
    expect(document.querySelectorAll('label[for="workspace-theme"]')).toHaveLength(1);
    expect(document.querySelectorAll('label[for="workspace-theme-mobile"]')).toHaveLength(1);
    expect([...document.querySelectorAll('label')].map(label=>label.textContent)).toContain('Appearance');
    expect(document.querySelector('.desktop-appearance select#workspace-theme')).toBeTruthy();
    expect(document.querySelector('.mobile-utilities select#workspace-theme-mobile')).toBeTruthy();
    expect(document.querySelector('.mobile-service-state')?.textContent).toContain('Local services ready');
  });

  it('marks degraded local services as a warning with truthful status text', () => {
    const document=new JSDOM(renderToStaticMarkup(<ResponsiveThemeControl servicesStatus="degraded"/>)).window.document;
    const state=document.querySelector('.mobile-service-state');
    expect(state?.textContent).toBe('Local services degraded');
    expect(state?.classList.contains('warn')).toBe(true);
    expect(state?.classList.contains('good')).toBe(false);
  });
});
