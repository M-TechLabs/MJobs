// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { getByRole } from '@testing-library/dom';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { AIJobSourceEvidence } from './ai-search-provenance';

let container: HTMLDivElement;
let root: Root | null;

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  container = document.createElement('div');
  document.body.append(container);
  root = createRoot(container);
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  root = null;
  container.remove();
  vi.unstubAllGlobals();
});

it('shows a synthetic posting quote as text in the mounted evidence view', async () => {
  const quote = '<strong>Build Python & SQL services.</strong>';
  await act(async () => {
    root!.render(
      <AIJobSourceEvidence
        value={{
          status: 'VERIFIED_QUOTES',
          quotes: [{ field: 'description', quote }],
        }}
      />,
    );
  });

  const evidence = getByRole(container, 'region', { name: 'Checked posting quotes' });
  const blockquote = evidence.querySelector('blockquote');
  expect(blockquote?.querySelector('p')?.textContent).toBe(quote);
  expect(blockquote?.querySelector('strong')).toBeNull();
  expect(blockquote?.textContent).toContain('Source: captured job description');
});
