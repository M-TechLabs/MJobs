// @vitest-environment jsdom
import React, {act} from 'react';
import {readFileSync} from 'node:fs';
import {fileURLToPath} from 'node:url';
import {createRoot} from 'react-dom/client';
import {fireEvent, within} from '@testing-library/dom';
import {afterEach, describe, expect, it} from 'vitest';
import {DesignSystemShowcase, themeFromSearch} from './showcase';

const read = (path: string) => readFileSync(fileURLToPath(new URL(path, import.meta.url)), 'utf8');

function mount(theme: 'light' | 'dark' = 'light') {
  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  act(() => root.render(<DesignSystemShowcase initialTheme={theme}/>));
  return {host, cleanup: () => { act(() => root.unmount()); host.remove(); }};
}

describe('Career Ledger design-system reference page', () => {
  afterEach(() => { delete document.documentElement.dataset.theme; });

  it('demonstrates every shared area named by #1808', () => {
    const {host, cleanup} = mount();
    const page = within(host);
    expect(page.getByRole('heading', {level: 1, name: 'Career Ledger design system'})).toBeTruthy();
    for (const name of ['Colour', 'Type scale', 'Spacing, radius and elevation', 'Buttons', 'Inputs', 'Records and chips', 'List and detail', 'Empty, loading and error states', 'Dialogs and sheets']) {
      expect(page.getByRole('region', {name}), name).toBeTruthy();
    }
    for (const name of ['Save search', 'Open job', 'Clear filters', 'Delete draft', 'Edit']) expect(page.getByRole('button', {name})).toBeTruthy();
    expect((page.getByRole('button', {name: 'Saving search'}) as HTMLButtonElement).disabled).toBe(true);
    expect(page.getByRole('button', {name: 'Saving search'}).getAttribute('aria-busy')).toBe('true');
    expect((page.getByRole('button', {name: 'Export report'}) as HTMLButtonElement).disabled).toBe(true);
    expect(page.getByRole('textbox', {name: 'Minimum pay'}).getAttribute('aria-invalid')).toBe('true');
    expect(page.getByRole('textbox', {name: 'Search name'}).getAttribute('aria-describedby')).toBe('ds-search-name-hint');
    expect(page.getByRole('table', {name: 'Fictional jobs'})).toBeTruthy();
    expect(within(page.getByRole('table', {name: 'Fictional jobs'})).getAllByRole('columnheader').map(cell => cell.textContent)).toEqual(['Role and company', 'Match', 'Pay', 'Source']);
    expect(page.getByRole('region', {name: 'Selected job'})).toBeTruthy();
    cleanup();
  });

  it('exercises the empty, loading and error primitives together', () => {
    const {host, cleanup} = mount();
    const states = within(within(host).getByRole('region', {name: 'Empty, loading and error states'}));
    expect(states.getByRole('heading', {name: 'No saved searches yet'})).toBeTruthy();
    expect(states.getByRole('button', {name: 'Open jobs'})).toBeTruthy();
    expect(states.getByRole('status', {name: 'Loading records'}).querySelectorAll('.skeleton-row')).toHaveLength(4);
    const alert = states.getByRole('alert');
    expect(within(alert).getByRole('heading', {name: 'Jobs could not load'})).toBeTruthy();
    expect(alert.textContent).toContain('Check that the service is running, then retry.');
    expect(within(alert).getByRole('button', {name: 'Retry'})).toBeTruthy();
    expect(alert.textContent).not.toMatch(/sorry|oops/i);
    cleanup();
  });

  it('switches between light and dark themes and opens the shared dialog', () => {
    const {host, cleanup} = mount('dark');
    const page = within(host);
    expect(document.documentElement.dataset.theme).toBe('dark');
    act(() => { fireEvent.click(page.getByRole('button', {name: 'Light'})); });
    expect(document.documentElement.dataset.theme).toBe('light');
    expect(page.getByRole('button', {name: 'Light'}).getAttribute('aria-pressed')).toBe('true');
    act(() => { fireEvent.click(page.getByRole('button', {name: 'Open dialog'})); });
    const dialog = host.querySelector('dialog.ui-dialog') as HTMLDialogElement;
    expect(dialog.hasAttribute('open')).toBe(true);
    act(() => { fireEvent.click(within(dialog).getByRole('button', {name: 'Cancel', hidden: true})); });
    expect(dialog.hasAttribute('open')).toBe(false);
    cleanup();
  });

  it('reads the theme from the query string', () => {
    expect(themeFromSearch('?theme=dark')).toBe('dark');
    expect(themeFromSearch('?theme=light')).toBe('light');
    expect(themeFromSearch('')).toBe('light');
  });

  it('uses shared tokens only, fictional records only, and stays out of the production build', () => {
    const sources = [read('./showcase.tsx'), read('./showcase.css')].join('\n').replace(/\/\*[\s\S]*?\*\//g, '');
    expect(sources).not.toMatch(/#[0-9A-Fa-f]{3,8}\b/);
    expect(sources).not.toMatch(/rgba?\(/);
    expect(sources).not.toMatch(/fetch\(|from '\.\.\/api'/);
    expect(sources).not.toMatch(/@(?!example\.invalid)[a-z0-9-]+\.[a-z]{2,}/i);
    expect(read('../../vite.config.ts')).not.toContain('design-system');
    expect(read('../../design-system.html')).toContain('/src/design-system/showcase-main.tsx');
  });
});
