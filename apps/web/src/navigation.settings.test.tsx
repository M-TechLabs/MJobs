// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import { fireEvent, within } from '@testing-library/dom';
import { renderToStaticMarkup } from 'react-dom/server';
import { JSDOM } from 'jsdom';
import { describe, expect, it, vi } from 'vitest';
import {
  MainNavigation,
  VISIBLE_WORKSPACE_TABS,
  firstRunNavigationTarget,
  focusMainContent,
  navigationAnchor,
  navigationSurface,
  tabTitle,
} from './navigation';

function appendMain() {
  const main = document.createElement('main');
  main.id = 'main-content';
  main.tabIndex = -1;
  const scrollIntoView = vi.fn();
  main.scrollIntoView = scrollIntoView;
  document.body.append(main);
  return { main, scrollIntoView };
}

function mockReducedMotion(reduced: boolean) {
  const original = window.matchMedia;
  const matchMedia = vi.fn().mockImplementation((query: string) => ({
    matches: query === '(prefers-reduced-motion: reduce)' ? reduced : false,
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
  Object.defineProperty(window, 'matchMedia', { configurable: true, writable: true, value: matchMedia });
  return () => {
    Object.defineProperty(window, 'matchMedia', { configurable: true, writable: true, value: original });
  };
}

function renderStatic(tab: Parameters<typeof MainNavigation>[0]['tab']) {
  return new JSDOM(renderToStaticMarkup(
    <MainNavigation tab={tab} jobsCount={0} applicationsCount={0} reviewQueueCount={0} onNavigate={() => {}} />,
  )).window.document;
}

describe('Settings navigation deduplication and aliases', () => {
  it('renders one Settings destination while preserving aliases, destination id and anchors', () => {
    const document = renderStatic('Settings');
    const destinationButtons = [...document.querySelectorAll('button[data-navigation-destination]')];
    expect(destinationButtons).toHaveLength(18);
    const settingsButtons = destinationButtons.filter(button => button.querySelector('.nav-label')?.textContent === 'Settings');
    expect(settingsButtons).toHaveLength(1);
    expect(settingsButtons[0].getAttribute('data-navigation-destination')).toBe('AI Settings');
    expect(settingsButtons[0].getAttribute('data-navigation-anchor')).toBeNull();
    expect(settingsButtons[0].getAttribute('aria-current')).toBe('page');
    expect(destinationButtons.some(button => button.querySelector('.nav-label')?.textContent === 'AI Settings')).toBe(false);
    expect(navigationSurface('Settings')).toBe('AI Settings');
    expect(navigationSurface('AI Settings')).toBe('AI Settings');
    expect(navigationAnchor('Settings')).toBeUndefined();
    expect(firstRunNavigationTarget('configure-ai')).toEqual({ tab: 'AI Settings', anchor: '' });
    expect(tabTitle('Settings')).toBe('Configure workspace settings.');
    expect(tabTitle('AI Settings')).toBe('Choose models by task.');
    expect(VISIBLE_WORKSPACE_TABS).not.toContain('AI Settings');
  });

  it('keeps the alias route current on the single visible Settings destination', () => {
    const document = renderStatic('AI Settings');
    const buttons = [...document.querySelectorAll('button[data-navigation-destination]')];
    expect(buttons).toHaveLength(18);
    const settings = buttons.filter(button => button.querySelector('.nav-label')?.textContent === 'Settings');
    expect(settings).toHaveLength(1);
    expect(settings[0].getAttribute('data-navigation-destination')).toBe('AI Settings');
    expect(settings[0].getAttribute('aria-current')).toBe('page');
    expect(buttons.some(button => button.querySelector('.nav-label')?.textContent === 'AI Settings')).toBe(false);
  });
});

describe('reduced-motion-aware focus transfer', () => {
  it.each([false, true])('moves focus to main content on desktop destination activation (reduced=%s)', reduced => {
    const { main, scrollIntoView } = appendMain();
    const restore = mockReducedMotion(reduced);
    const host = document.createElement('div');
    document.body.append(host);
    const root = createRoot(host);
    const navigate = vi.fn();
    act(() => root.render(
      <MainNavigation tab="Jobs" jobsCount={0} applicationsCount={0} reviewQueueCount={0} onNavigate={navigate} />,
    ));
    const button = within(host).getByRole('button', { name: 'Settings' });
    button.focus();
    act(() => fireEvent.click(button));
    expect(navigate).toHaveBeenCalledWith('Settings', undefined);
    expect(scrollIntoView).toHaveBeenCalledWith({ behavior: reduced ? 'auto' : 'smooth', block: 'start' });
    expect(document.activeElement).toBe(main);
    act(() => root.unmount());
    host.remove();
    main.remove();
    restore();
  });

  it('leaves existing anchor scrolling to main and still transfers focus', () => {
    const { main, scrollIntoView } = appendMain();
    const restore = mockReducedMotion(false);
    const host = document.createElement('div');
    document.body.append(host);
    const root = createRoot(host);
    const navigate = vi.fn();
    act(() => root.render(
      <MainNavigation tab="Jobs" jobsCount={0} applicationsCount={0} reviewQueueCount={0} onNavigate={navigate} />,
    ));
    act(() => fireEvent.click(within(host).getByRole('button', { name: 'Documents' })));
    expect(navigate).toHaveBeenCalledWith('Documents', 'documents');
    expect(scrollIntoView).not.toHaveBeenCalled();
    expect(document.activeElement).toBe(main);
    act(() => root.unmount());
    host.remove();
    main.remove();
    restore();
  });

  it('is a no-op without a main landmark and focuses it directly when called', () => {
    const restore = mockReducedMotion(false);
    expect(() => focusMainContent('section')).not.toThrow();
    const { main, scrollIntoView } = appendMain();
    focusMainContent();
    expect(scrollIntoView).toHaveBeenCalledWith({ behavior: 'smooth', block: 'start' });
    expect(document.activeElement).toBe(main);
    main.remove();
    restore();
  });
});

describe('mobile More sheet Settings destination and focus', () => {
  it('shows one Settings destination, marks alias current, and focuses main after selection', () => {
    const previousWidth = window.innerWidth;
    Object.defineProperty(window, 'innerWidth', { configurable: true, value: 390 });
    const { main } = appendMain();
    const restore = mockReducedMotion(false);
    const host = document.createElement('div');
    document.body.append(host);
    const root = createRoot(host);
    const navigate = vi.fn();
    act(() => root.render(
      <MainNavigation tab="AI Settings" jobsCount={0} applicationsCount={0} reviewQueueCount={0} onNavigate={navigate} />,
    ));
    const more = host.querySelector('.mobile-bottom-nav button[aria-expanded]') as HTMLButtonElement;
    expect(more.getAttribute('aria-label')).toBe('More · Settings');
    act(() => fireEvent.click(more));
    const dialog = within(host).getByRole('dialog', { name: 'More pages' });
    expect([...dialog.querySelectorAll('.more-sheet-item strong')].filter(strong => strong.textContent === 'Settings')).toHaveLength(1);
    expect([...dialog.querySelectorAll('.more-sheet-item strong')].some(strong => strong.textContent === 'AI Settings')).toBe(false);
    expect(dialog.querySelector('.current-marker')?.parentElement?.querySelector('strong')?.textContent).toBe('Settings');
    const settingsItem = [...dialog.querySelectorAll<HTMLButtonElement>('.more-sheet-item')]
      .find(item => item.querySelector('strong')?.textContent === 'Settings')!;
    act(() => fireEvent.click(settingsItem));
    expect(navigate).toHaveBeenCalledWith('Settings', undefined);
    expect(host.querySelector('dialog')?.hasAttribute('open')).toBe(false);
    expect(document.activeElement).toBe(main);
    act(() => root.unmount());
    host.remove();
    main.remove();
    restore();
    Object.defineProperty(window, 'innerWidth', { configurable: true, value: previousWidth });
  });
});
