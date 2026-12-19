// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { renderToStaticMarkup } from 'react-dom/server';
import { fireEvent, getByLabelText, getByRole, getByText } from '@testing-library/dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { CompanyDiscovery } from './company-discovery';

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
  vi.restoreAllMocks();
});

describe('company discovery form', () => {
  it('explains public-only discovery and renders required HTTPS inputs', () => {
    const html = renderToStaticMarkup(
      <CompanyDiscovery busy={false} profileId="profile-1" onDiscover={vi.fn()} />,
    );
    expect(html).toContain('Add a company to look for jobs');
    expect(html).toContain('public pages only');
    expect(html).toContain('stays unverified');
    expect(html).toContain('Other recruiting systems may need review');
    expect(html).toContain('pattern="https://.*"');
    expect(html).toContain('Discover company jobs');
  });

  it('disables discovery while work is in progress', () => {
    const html = renderToStaticMarkup(
      <CompanyDiscovery busy={true} profileId="profile-1" onDiscover={vi.fn()} />,
    );
    expect((html.match(/disabled=""/g) || []).length).toBe(3);
  });

  it('disables discovery and prompts for a profile when none is selected', () => {
    const html = renderToStaticMarkup(
      <CompanyDiscovery busy={false} profileId={null} onDiscover={vi.fn()} />,
    );
    expect(html).toContain('Select a profile before starting company discovery.');
    expect((html.match(/disabled=""/g) || []).length).toBe(3);
  });

  it('passes the selected profile to the discovery callback', async () => {
    const onDiscover = vi.fn(async (
      _profileId: string, _companyName: string, _companyWebsite: string,
    ) => {});
    await act(async () => root!.render(
      <CompanyDiscovery busy={false} profileId="profile/one" onDiscover={onDiscover} />,
    ));
    const region = getByRole(container, 'region', {name: 'Add a company to look for jobs'});
    await act(async () => {
      fireEvent.change(getByLabelText(region, 'Company name'), {
        target: {value: '  Example Company  '},
      });
      fireEvent.change(getByLabelText(region, 'Company website (HTTPS)'), {
        target: {value: 'https://employer.example/'},
      });
    });
    await act(async () => fireEvent.submit(region.querySelector('form')!));

    expect(onDiscover).toHaveBeenCalledExactlyOnceWith(
      'profile/one', 'Example Company', 'https://employer.example/',
    );
  });
});
