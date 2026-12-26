// @vitest-environment jsdom
import React, { act } from 'react';
import * as navigation from './navigation';
import { createRoot } from 'react-dom/client';
import { fireEvent, within } from '@testing-library/dom';
import { renderToStaticMarkup } from 'react-dom/server';
import { JSDOM } from 'jsdom';
import { describe, expect, it, vi } from 'vitest';
import { MAIN_TABS, MainNavigation } from './navigation';

describe('primary navigation destinations', () => {
  it('opens for a newly selected workspace destination while respecting explicit collapse', () => {
    const container = document.createElement('div');
    document.body.append(container);
    const root = createRoot(container);
    const onNavigate = vi.fn();
    const render = (tab: navigation.Tab, jobsCount = 0) => act(() => root.render(
      <MainNavigation tab={tab} jobsCount={jobsCount} applicationsCount={0}
        reviewQueueCount={0} onNavigate={onNavigate} />,
    ));
    const details = () => container.querySelector('details')!;
    const summary = () => container.querySelector('.workspace-tools summary')!;

    render('Dashboard');
    expect(details().open).toBe(false);
    render(navigation.firstRunNavigationTarget('create-profile')!.tab);
    expect(details().open).toBe(true);
    expect(within(container).getByRole('button', {name: 'Profile'}).getAttribute('aria-current')).toBe('page');
    act(() => fireEvent.click(summary()));
    expect(details().open).toBe(false);
    render('Profile', 1); // A profile/data refresh must not override the user's choice.
    expect(details().open).toBe(false);
    render(navigation.firstRunNavigationTarget('configure-ai')!.tab);
    expect(details().open).toBe(true);
    expect(within(container).getByRole('button', {name: 'Settings'}).getAttribute('aria-current')).toBe('page');
    expect(within(container).queryByRole('button', {name: 'AI Settings'})).toBeNull();
    render('Jobs');
    expect(details().open).toBe(true);
    expect(within(container).getByRole('button', {name: 'Settings'})).toBeTruthy();
    render('Profile');
    expect(details().open).toBe(true);
    act(() => root.unmount());
    container.remove();
  });

  it('shows the requested destinations first and routes them to working screens', () => {
    const html = renderToStaticMarkup(
      <MainNavigation
        tab="Jobs"
        jobsCount={3}
        applicationsCount={2}
        reviewQueueCount={1}
        onNavigate={() => {}}
      />,
    );
    const document=new JSDOM(html).window.document;
    const buttons = [...document.querySelectorAll('button')];
    const destinations = buttons.filter(button=>button.hasAttribute('data-navigation-destination')).slice(0, 12).map(button => {
      const label = button.querySelector('.nav-label')?.textContent||button.getAttribute('aria-label')||'';
      const target = button.getAttribute('data-navigation-destination');
      const anchor = button.getAttribute('data-navigation-anchor')||undefined;
      return [label, target, anchor];
    });

    expect(destinations).toEqual([
      ['Dashboard', 'Dashboard', 'dashboard'],
      ['Jobs', 'Jobs', undefined],
      ['Saved Searches', 'Jobs', 'saved-searches'],
      ['Companies', 'Sources', 'companies'],
      ['Applications', 'Applications', undefined],
      ['Review Queue', 'Review Queue', undefined],
      ['Documents', 'Documents', 'documents'],
      ['Automation', 'Automation', 'automation'],
      ['Sources', 'Sources', 'sources'],
      ['Analytics', 'Analytics', 'analytics'],
      ['Settings', 'AI Settings', undefined],
      ['Diagnostics', 'Diagnostics', 'diagnostics'],
    ]);
    expect(html).toContain('<summary>Workspace tools</summary>');
    expect(destinations).toHaveLength(12);
    expect(destinations).toHaveLength(12);
    const desktopDestinations=buttons.filter(button=>button.closest('.sidebar')&&button.hasAttribute('data-navigation-destination'));
    expect(desktopDestinations).toHaveLength(18);
    const workspaceDestinations = desktopDestinations.slice(12).map(button=>button.querySelector('.nav-label')?.textContent||button.getAttribute('aria-label'));
    expect(workspaceDestinations).toHaveLength(6);
    expect(workspaceDestinations).toEqual([
      'Pipeline',
      'Profile',
      'Career Stories',
      'Contacts',
      'Learning',
      'Activity',
    ]);
    expect(buttons.filter(button=>button.querySelector('.nav-label')?.textContent==='Settings')).toHaveLength(1);
    expect(buttons.some(button=>button.querySelector('.nav-label')?.textContent==='AI Settings')).toBe(false);
  });

  it('sends the selected destination and anchor to the app router', () => {
    const container = document.createElement('div');
    document.body.append(container);
    const root = createRoot(container);
    const onNavigate = vi.fn();
    act(() => root.render(
      <MainNavigation
        tab="Jobs"
        jobsCount={0}
        applicationsCount={0}
        reviewQueueCount={0}
        onNavigate={onNavigate}
      />,
    ));

    const buttons = within(container.querySelector('.sidebar nav[aria-label="Main navigation"]') as HTMLElement)
      .getAllByRole('button');
    buttons.forEach(button => fireEvent.click(button));

    expect(onNavigate.mock.calls).toEqual([
      ['Dashboard', 'dashboard'],
      ['Jobs', undefined],
      ['Saved Searches', 'saved-searches'],
      ['Companies', 'companies'],
      ['Applications', undefined],
      ['Review Queue', undefined],
      ['Documents', 'documents'],
      ['Automation', 'automation'],
      ['Sources', 'sources'],
      ['Analytics', 'analytics'],
      ['Settings', undefined],
      ['Diagnostics', 'diagnostics'],
    ]);

    const workspaceNavigation = within(container).getByRole('navigation', { name: 'Workspace tools' });
    const contactsButton = within(workspaceNavigation).getByRole('button', { name: 'Contacts' });
    expect(contactsButton.getAttribute('data-navigation-destination')).toBe('Contacts');
    expect(contactsButton.getAttribute('data-navigation-anchor')).toBeNull();
    fireEvent.click(contactsButton);
    expect(onNavigate).toHaveBeenLastCalledWith('Contacts', undefined);

    act(() => root.unmount());
    container.remove();
  });

  it('shows truthful rail service status and uses ready styling only for ready services', () => {
    for(const [servicesStatus,label,expectedClass] of [
      ['ready','Local services ready','good'],
      ['degraded','Local services degraded','warn'],
      ['unavailable','Local services unavailable','warn'],
    ] as const){
      const html=renderToStaticMarkup(<MainNavigation tab="Dashboard" jobsCount={0} applicationsCount={0} reviewQueueCount={0} servicesStatus={servicesStatus} onNavigate={()=>{}}/>);
      const status=new JSDOM(html).window.document.querySelector('.side-note .status');
      expect(status?.textContent).toContain(label);
      expect(status?.classList.contains(expectedClass)).toBe(true);
      if(servicesStatus!=='ready')expect(status?.classList.contains('good')).toBe(false);
    }
  });
});

describe('dashboard navigation', () => {
  it('offers a Dashboard destination in the main navigation', () => {
    const html = renderToStaticMarkup(
      <MainNavigation
        tab="Dashboard"
        jobsCount={0}
        applicationsCount={0}
        reviewQueueCount={0}
        onNavigate={vi.fn()}
      />,
    );

    expect(MAIN_TABS).toContain('Dashboard');
    expect(html).toContain('>Dashboard<');
    expect(html).toContain('aria-current="page"');
  });
});

describe('automation navigation and overview', () => {
  it('makes the Automation screen reachable and gives it a direct title', () => {
    expect(navigation.MAIN_TABS).toContain('Automation');
    expect(navigation.tabTitle('Automation' as navigation.Tab)).toBe('See automation at a glance.');
  });

  it('shows current automation state, schedules, counts, limits, and safety rules', () => {
    const screen = (navigation as unknown as Record<string, unknown>).AutomationScreen;
    expect(screen).toBeTypeOf('function');
    if (typeof screen !== 'function') return;

    const html = renderToStaticMarkup(React.createElement(
      screen as React.ComponentType<Record<string, unknown>>,
      {
        profileId: 'profile-1',
        schedulerReady: true,
        queueDepth: {queued: 2, running: 1, total: 3},
        pendingApplications: 4,
        dailySubmissionCount: 1,
        countScope: 'selected profile',
        externalSubmissionEnabled: false,
        limits: {hourly: 3, daily: 10, company: 1},
        sourceSchedules: [{id: 'source-1', name: 'Greenhouse Feed', enabled: true, intervalSeconds: 1800, status: 'HEALTHY'}],
        savedSearchSchedules: [{id: 'search-1', name: 'Remote roles', enabled: true, intervalSeconds: 3600}],
        companySchedules: [{
          id: 'company-1', companyName: 'Example Co', enabled: true,
          intervalSeconds: 7200, status: 'SCHEDULED', nextDue: '2026-12-06T18:00:00Z',
        }],
        onRefresh: () => undefined,
      },
    ));

    for (const text of [
      'Global automation state', 'Scheduler ready', 'Durable queue depth', '3',
      'Pending applications', '4', 'Source schedule', 'Greenhouse Feed', 'Remote roles',
      'daily submission count cover the selected profile',
      'Company discovery schedule', 'Example Co', 'Daily submission count (rolling 24 hours, UTC)',
      '1', 'only real submissions with a confirmed receipt', 'Hourly limit', '3',
      'Daily limit', '10', 'Per-company limit', '1', 'Automation rules',
      'does not submit applications',
    ]) expect(html).toContain(text);
  });

  it('keeps the daily submission count unavailable when its receipt read is unknown, even while OFF', () => {
    const screen = (navigation as unknown as Record<string, unknown>).AutomationScreen;
    expect(screen).toBeTypeOf('function');
    if (typeof screen !== 'function') return;

    const html = renderToStaticMarkup(React.createElement(
      screen as React.ComponentType<Record<string, unknown>>,
      {
        schedulerReady: null,
        queueDepth: null,
        pendingApplications: null,
        dailySubmissionCount: null,
        countScope: 'whole workspace',
        externalSubmissionEnabled: false,
        limits: null,
        sourceSchedules: [],
        savedSearchSchedules: [],
        companySchedules: [],
      },
    ));

    expect(html).toContain('Daily submission count');
    expect(html).toContain('>Unavailable</dd>');
    expect(html).toContain('could not establish an exact count');
    expect(html).not.toContain('>0</dd>');
  });

  it('shows zero only when the receipt query supplies a known zero', () => {
    const screen = (navigation as unknown as Record<string, unknown>).AutomationScreen;
    expect(screen).toBeTypeOf('function');
    if (typeof screen !== 'function') return;

    const html = renderToStaticMarkup(React.createElement(
      screen as React.ComponentType<Record<string, unknown>>,
      {
        schedulerReady: true,
        queueDepth: {queued: 0, running: 0, total: 0},
        pendingApplications: 0,
        dailySubmissionCount: 0,
        countScope: 'selected profile',
        externalSubmissionEnabled: false,
        limits: {hourly: 3, daily: 10, company: 1},
        sourceSchedules: [],
        savedSearchSchedules: [],
        companySchedules: [],
      },
    ));

    expect(html).toMatch(/<dt>Daily submission count \(rolling 24 hours, UTC\)<\/dt><dd>0<\/dd>/);
  });
});
