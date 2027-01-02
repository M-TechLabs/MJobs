// @vitest-environment jsdom
import { existsSync, readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import React, { act, createRef } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { fireEvent, within } from '@testing-library/dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  APPLICATION_EXTERNAL_DISCLOSURE_ID,
  APPLICATION_PREPARATION_DISCLOSURE_ID,
  ApplicationDisclosure,
  focusApplicationExternalForm,
  prefersReducedMotion,
} from './applications-disclosure';

const cssPath = existsSync(resolve(process.cwd(), 'src/applications-screen.css'))
  ? resolve(process.cwd(), 'src/applications-screen.css')
  : resolve(process.cwd(), 'apps/web/src/applications-screen.css');
const css = readFileSync(cssPath, 'utf8').replace(/\/\*[\s\S]*?\*\//g, '');

let host: HTMLDivElement;
let root: Root;

beforeEach(() => {
  (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement('div');
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  vi.unstubAllGlobals();
  await act(async () => root.unmount());
  host.remove();
});

function render(node: React.ReactNode) {
  act(() => root.render(node));
}

describe('Applications progressive disclosure', () => {
  it('starts collapsed with matching accessible trigger name and keeps children mounted', () => {
    render(
      <ApplicationDisclosure
        id={APPLICATION_PREPARATION_DISCLOSURE_ID}
        title="Advanced preparation"
        hint="Tasks, automation and reported email status."
      >
        <p>Mounted preparation controls</p>
      </ApplicationDisclosure>,
    );
    const trigger = within(host).getByRole('button', { name: 'Advanced preparation' });
    const panel = host.querySelector(`#${APPLICATION_PREPARATION_DISCLOSURE_ID}-panel`) as HTMLElement;
    expect(trigger.getAttribute('aria-expanded')).toBe('false');
    expect(trigger.getAttribute('aria-controls')).toBe(panel.id);
    expect(trigger.getAttribute('aria-describedby')).toBe(`${APPLICATION_PREPARATION_DISCLOSURE_ID}-hint`);
    expect(host.querySelector(`#${APPLICATION_PREPARATION_DISCLOSURE_ID}-hint`)?.textContent).toBe(
      'Tasks, automation and reported email status.',
    );
    expect(panel.hasAttribute('hidden')).toBe(true);
    expect(panel.getAttribute('role')).toBe('region');
    expect(panel.getAttribute('aria-labelledby')).toBe(trigger.id);
    expect(panel.textContent).toContain('Mounted preparation controls');
  });

  it('toggles expanded state from its native button trigger and honors defaultOpen', () => {
    render(
      <ApplicationDisclosure id="advanced" title="Advanced preparation">
        <p>Panel body</p>
      </ApplicationDisclosure>,
    );
    const trigger = within(host).getByRole('button', { name: 'Advanced preparation' });
    const panel = host.querySelector('#advanced-panel') as HTMLElement;
    act(() => { fireEvent.click(trigger); });
    expect(trigger.getAttribute('aria-expanded')).toBe('true');
    expect(panel.hasAttribute('hidden')).toBe(false);
    act(() => { fireEvent.click(trigger); });
    expect(trigger.getAttribute('aria-expanded')).toBe('false');
    expect(panel.hasAttribute('hidden')).toBe(true);

    render(
      <ApplicationDisclosure key="open-by-default" id="open-by-default" title="Open section" defaultOpen>
        <p>Initially visible</p>
      </ApplicationDisclosure>,
    );
    const openTrigger = within(host).getByRole('button', { name: 'Open section' });
    expect(openTrigger.getAttribute('aria-expanded')).toBe('true');
    expect(host.querySelector('#open-by-default-panel')?.hasAttribute('hidden')).toBe(false);
  });

  it('supports controlled open state and reports requested changes', () => {
    const onOpenChange = vi.fn();
    render(
      <ApplicationDisclosure
        id={APPLICATION_EXTERNAL_DISCLOSURE_ID}
        title="Log an application completed outside MJobs"
        open={false}
        onOpenChange={onOpenChange}
      >
        <input aria-label="External application company" />
      </ApplicationDisclosure>,
    );
    const trigger = within(host).getByRole('button', {
      name: 'Log an application completed outside MJobs',
    });
    act(() => { fireEvent.click(trigger); });
    expect(onOpenChange).toHaveBeenCalledWith(true);
    expect(trigger.getAttribute('aria-expanded')).toBe('false');

    render(
      <ApplicationDisclosure
        id={APPLICATION_EXTERNAL_DISCLOSURE_ID}
        title="Log an application completed outside MJobs"
        open
        onOpenChange={onOpenChange}
      >
        <input aria-label="External application company" />
      </ApplicationDisclosure>,
    );
    expect(trigger.getAttribute('aria-expanded')).toBe('true');
    expect(host.querySelector(`#${APPLICATION_EXTERNAL_DISCLOSURE_ID}-panel`)?.hasAttribute('hidden')).toBe(false);
  });

  it.each([
    { reduced: true, behavior: 'auto' },
    { reduced: false, behavior: 'smooth' },
  ])('focuses the external form on open with $behavior scroll when reduced motion is $reduced', ({ reduced, behavior }) => {
    vi.stubGlobal(
      'matchMedia',
      vi.fn(() => ({ matches: reduced, addEventListener() {}, removeEventListener() {} })),
    );
    const scrollIntoView = vi.fn();
    const focusTarget = createRef<HTMLInputElement>();
    render(
      <ApplicationDisclosure
        id={APPLICATION_EXTERNAL_DISCLOSURE_ID}
        title="Log an application completed outside MJobs"
        defaultOpen={false}
        focusOnOpenRef={focusTarget}
      >
        <input ref={focusTarget} aria-label="External application company" />
      </ApplicationDisclosure>,
    );
    const input = within(host).getByLabelText('External application company') as HTMLInputElement;
    Object.defineProperty(input, 'scrollIntoView', { configurable: true, value: scrollIntoView });
    const focusSpy = vi.spyOn(input, 'focus');
    expect(focusSpy).not.toHaveBeenCalled();
    expect(scrollIntoView).not.toHaveBeenCalled();
    expect(prefersReducedMotion()).toBe(reduced);
    const trigger = within(host).getByRole('button', {
      name: 'Log an application completed outside MJobs',
    });
    act(() => { fireEvent.click(trigger); });
    expect(scrollIntoView).toHaveBeenCalledWith({ behavior, block: 'center' });
    expect(focusSpy).toHaveBeenCalledWith({ preventScroll: true });
    expect(document.activeElement).toBe(input);
  });

  it('handles a missing external focus target without throwing', () => {
    expect(focusApplicationExternalForm(null)).toBe(false);
    expect(focusApplicationExternalForm(undefined)).toBe(false);
  });

  it('keeps Applications disclosure CSS token-based, focus-visible, reduced-motion and overflow-safe', () => {
    expect(css).not.toMatch(/#[0-9a-fA-F]{3,8}\b/);
    expect(css).not.toMatch(/\b(?:rgb|rgba|hsl|hsla|oklch)\s*\(/i);
    expect(css).not.toContain('!important');
    expect(css).not.toMatch(/[\s:]-(?:clamp|min|max|var)\(/);
    expect(css).toContain('@media (prefers-reduced-motion: reduce)');
    expect(css).toContain('outline: 3px solid var(--color-focus)');
    expect(css).toContain('overflow-wrap: anywhere');
    expect(css).toContain('.app-disclosure-panel[hidden]');
    expect(css).toContain('min-height: var(--height-control-touch)');
    expect(css).toContain('min-width: 0');
    expect(css).toContain(
      '.applications-screen .app-detail-status > .status-chip:first-child > span:last-child',
    );
    expect(css).toContain(
      '.applications-screen .app-detail-status > .status-chip:first-child:not(:has(svg))',
    );
    expect(css).toContain(
      '.applications-screen .app-detail-status > .app-detail-state-code',
    );
    expect(css).not.toMatch(/(^|\n)\s*\.status-chip\s*>\s*span\s*\{/);
  });
});
