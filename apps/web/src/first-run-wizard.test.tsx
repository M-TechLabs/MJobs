import React,{act} from 'react';
import {createRoot} from 'react-dom/client';
import {fireEvent} from '@testing-library/dom';
import { renderToStaticMarkup } from 'react-dom/server';
import { within } from '@testing-library/dom';
import { JSDOM } from 'jsdom';
import { afterEach, expect, it, vi } from 'vitest';

afterEach(() => vi.unstubAllGlobals());

const modules = import.meta.glob<{ FirstRunWizard: React.ComponentType<any> }>('./first-run-wizard.tsx');

function expectButtonsToHaveAccessibleNames(document: Document) {
  const buttons = [...document.querySelectorAll('button')];
  expect(buttons.length).toBeGreaterThan(0);
  const namedButtons = within(document.body).queryAllByRole('button', { name: /\S/ });
  expect(namedButtons).toHaveLength(buttons.length);
}

it('renders all ten setup steps and keeps external submission unavailable', async () => {
  const module = modules['./first-run-wizard.tsx'];
  expect(module, 'A connected first-run wizard component is required').toBeDefined();
  const { FirstRunWizard } = await module!();
  vi.stubGlobal('localStorage', { getItem: () => null, setItem: vi.fn(), removeItem: vi.fn() });
  const labels = [
    'Create profile', 'Upload resume', 'Review extracted facts', 'Configure desired jobs',
    'Configure location and remote preferences', 'Configure application preferences',
    'Configure AI', 'Enable sources', 'Choose automation level', 'Run first search',
  ];
  const steps = labels.map((label, index) => ({
    id: `step-${index + 1}`,
    label,
    description: `Description for ${label}`,
    complete: index === 0,
    action: index === 8 ? 'acknowledge' as const : index === 9 ? 'search' as const : 'navigate' as const,
    actionLabel: index === 8 ? 'Keep manual review only' : index === 9 ? 'Run first search' : `Open ${label}`,
  }));
  const html = renderToStaticMarkup(<FirstRunWizard
    profileId="profile-1"
    steps={steps}
    sources={[{ id: 'greenhouse:acme', name: 'Acme careers', provider: 'Greenhouse' }]}
    searches={[{ id: 'systems-admin', name: 'Systems Administrator' }]}
    selectedSourceId="greenhouse:acme"
    selectedSearchId="systems-admin"
    canRunSearch={false}
    busy={false}
    onNavigate={vi.fn()}
    onAcknowledge={vi.fn()}
    onSelectSource={vi.fn()}
    onSelectSearch={vi.fn()}
    onRunSearch={vi.fn()}
  />);

  expect(html).toContain('<ol aria-label="First-run steps">');
  expect(html).toContain('<span aria-hidden="true">1. </span>Create profile');
  expect(html).toContain('1 of 10 steps complete');
  expect(html).toContain('External submission stays off');
  expect(html).toContain('MJobs will not submit applications for you.');
  expect(html).not.toContain('Submit application');
  expect(html).not.toContain('Automatic applications');
});

it('expands the real ten-step setup once, keeps inline controls, collapses and resumes per profile',async()=>{
 const {FirstRunWizard}=await modules['./first-run-wizard.tsx']!();const storage=new Map<string,string>();
 vi.stubGlobal('localStorage',{getItem:(key:string)=>storage.get(key)||null,setItem:(key:string,value:string)=>storage.set(key,value),removeItem:(key:string)=>storage.delete(key)});
 const labels=['Create profile','Upload resume','Review extracted facts','Configure desired jobs','Configure location and remote preferences','Configure application preferences','Configure AI','Enable sources','Choose automation level','Run first search'];
 const steps=labels.map((label,index)=>({id:`step-${index}`,label,description:`Description ${label}`,complete:index<3,action:index===9?'search' as const:index===8?'acknowledge' as const:'navigate' as const,actionLabel:index===9?'Run first search':`Open ${label}`}));
 const host=document.createElement('div');document.body.append(host);const root=createRoot(host);
 let scheduledFocus:((time:number)=>void)|undefined;vi.stubGlobal('requestAnimationFrame',(callback:(time:number)=>void)=>{scheduledFocus=callback;return 1;});
 const render=(profileId:string)=>act(()=>root.render(<FirstRunWizard key={profileId} profileId={profileId} steps={steps} sources={[{id:'source-1',name:'Source',provider:'Local'}]} searches={[{id:'search-1',name:'Saved search'}]} selectedSourceId="source-1" selectedSearchId="search-1" canRunSearch busy={false} onNavigate={()=>{}} onAcknowledge={()=>{}} onSelectSource={()=>{}} onSelectSearch={()=>{}} onRunSearch={()=>{}}/>));
 render('profile-a');expect(host.querySelectorAll('ol[aria-label="First-run steps"]>li')).toHaveLength(10);expect(host.querySelector('ol')?.tagName).toBe('OL');expect(host.querySelector('ol li strong')?.textContent).toBe('1. Create profile');
 await act(async()=>{fireEvent.click([...host.querySelectorAll('button')].find(button=>button.textContent==='Collapse setup')!);});expect(host.textContent).toContain('3/10');expect(host.querySelector('[role="progressbar"]')?.getAttribute('aria-valuenow')).toBe('3');
 await act(async()=>{fireEvent.click(host.querySelector('button.primary')!);});act(()=>scheduledFocus?.(0));expect(document.activeElement?.textContent).toBe('4. Configure desired jobs');
 expect(host.querySelector('#first-run-source')).toBeTruthy();expect(host.querySelector('#first-run-search-profile')).toBeTruthy();expect(host.textContent).toContain('External submission stays off');
 const safety=host.querySelector('.setup-strip .safety');expect(safety?.querySelector('span')?.textContent).toContain('MJobs will not submit applications for you.');expect(safety?.firstElementChild?.tagName.toLowerCase()).toBe('svg');
 await act(async()=>{fireEvent.click([...host.querySelectorAll('button')].find(button=>button.textContent==='Set up later')!);});expect(storage.get('mjobs-first-run-wizard-hidden:profile-a')).toBe('1');
 expect(host.textContent).toContain('Resume first-run setup (3/10)');
 await act(async()=>{fireEvent.click(host.querySelector('button')!);});expect(host.querySelectorAll('ol[aria-label="First-run steps"]>li')).toHaveLength(10);expect(host.textContent).not.toContain('Resume first-run setup');
 render('profile-b');expect(host.querySelectorAll('ol[aria-label="First-run steps"]>li')).toHaveLength(10);expect(host.textContent).not.toContain('Resume first-run setup');await act(async()=>{fireEvent.click([...host.querySelectorAll('button')].find(button=>button.textContent==='Collapse setup')!);});expect(host.querySelector('[role="progressbar"]')?.getAttribute('aria-valuenow')).toBe('3');
 act(()=>root.unmount());host.remove();
});

it('renders native first-run controls with accessible names and non-submitting buttons', async () => {
  const { FirstRunWizard } = await modules['./first-run-wizard.tsx']!();
  vi.stubGlobal('localStorage', { getItem: () => null, setItem: vi.fn(), removeItem: vi.fn() });
  const html = renderToStaticMarkup(<FirstRunWizard
    profileId="profile-1"
    steps={[
      { id: 'profile', label: 'Create profile', description: 'Add profile details.', complete: false,
        action: 'navigate', actionLabel: 'Open profile', skipLabel: 'Skip profile setup' },
      { id: 'review', label: 'Review facts', description: 'Acknowledge the facts.', complete: false,
        action: 'acknowledge', actionLabel: 'Confirm local review' },
      { id: 'search', label: 'Run first search', description: 'Choose saved search and source.', complete: false,
        action: 'search', actionLabel: 'Run first search' },
    ]}
    sources={[{ id: 'source-1', name: 'Example source', provider: 'Greenhouse' }]}
    searches={[{ id: 'search-1', name: 'Systems Administrator' }]}
    selectedSourceId="source-1" selectedSearchId="search-1" canRunSearch={true} busy={false}
    onNavigate={vi.fn()} onAcknowledge={vi.fn()} onSelectSource={vi.fn()} onSelectSearch={vi.fn()}
    onRunSearch={vi.fn()}
  />);

  const document = new JSDOM(html).window.document;
  expectButtonsToHaveAccessibleNames(document);
  for (const button of document.querySelectorAll('button')) {
    expect(button.getAttribute('type')).toBe('button');
  }
  expect(html).toContain('Collapse setup');
  expect(html).toContain('first-run-search-profile');
  expect(html).toContain('first-run-source');
  expect(html).not.toMatch(/<(?:div|span)[^>]*role="button"/);
  expect(html).not.toMatch(/<(?:button|select)[^>]*tabindex="-1"/i);
});

it('rejects buttons whose content does not provide an accessible name', () => {
  const unnamedMarkup = [
    '<button type="button"><span></span></button>',
    '<button type="button"><span aria-hidden="true">Hidden label</span></button>',
    '<button type="button"><span hidden>Hidden label</span></button>',
  ];
  for (const markup of unnamedMarkup) {
    const document = new JSDOM(markup).window.document;
    expect(() => expectButtonsToHaveAccessibleNames(document)).toThrow();
  }
});

it('keeps the collapsed first-run resume action a named native button', async () => {
  const { FirstRunWizard } = await modules['./first-run-wizard.tsx']!();
  vi.stubGlobal('localStorage', { getItem: () => '1', setItem: vi.fn(), removeItem: vi.fn() });
  const html = renderToStaticMarkup(<FirstRunWizard
    profileId="profile-1" steps={[]} sources={[]} searches={[]}
    selectedSourceId="" selectedSearchId="" canRunSearch={false} busy={false}
    onNavigate={vi.fn()} onAcknowledge={vi.fn()} onSelectSource={vi.fn()} onSelectSearch={vi.fn()}
    onRunSearch={vi.fn()}
  />);

  expect(html).toContain('<button type="button" class="quiet">Resume first-run setup (0/0)</button>');
  expect(html).not.toContain('role="button"');
});
// @vitest-environment jsdom

it('keeps Dashboard setup optional and restores keyboard focus without changing other tabs', async () => {
  const { FirstRunWizard } = await modules['./first-run-wizard.tsx']!();
  const storage = new Map<string, string>();
  vi.stubGlobal('localStorage', {
    getItem: (key: string) => storage.get(key) ?? null,
    setItem: (key: string, value: string) => storage.set(key, value),
    removeItem: (key: string) => storage.delete(key),
  });
  let focus: FrameRequestCallback | undefined;
  vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => { focus = callback; return 1; });
  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  const page = within(host);
  const steps = ['Create profile', 'Upload resume'].map((label, index) => ({
    id: String(index), label, complete: index === 0, description: label,
    action: 'navigate' as const, actionLabel: 'Open ' + label,
  }));
  const render = (dashboard: boolean) => act(() => root.render(<FirstRunWizard
    dashboard={dashboard} profileId="example" steps={steps} sources={[]} searches={[]}
    selectedSourceId="" selectedSearchId="" canRunSearch={false} busy={false}
    onNavigate={vi.fn()} onAcknowledge={vi.fn()} onSelectSource={vi.fn()}
    onSelectSearch={vi.fn()} onRunSearch={vi.fn()}
  />));
  const click = (name: RegExp) => {
    act(() => { fireEvent.click(page.getByRole('button', { name })); });
    act(() => focus?.(0));
    focus = undefined;
  };
  try {
    render(false);
    expect(page.getAllByRole('listitem')).toHaveLength(2);
    render(true);
    const toggle = page.getByRole('button', { name: /Setup 1\/2 Next: Upload resume/ });
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    expect(toggle.getAttribute('aria-controls')).toBeNull();
    expect(page.queryByRole('list')).toBeNull();
    click(/^Setup/);
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    const setupContentId = toggle.getAttribute('aria-controls');
    expect(setupContentId).toBeTruthy();
    expect(document.getElementById(setupContentId!)?.tagName).toBe('OL');
    expect(document.activeElement?.textContent).toBe('2. Upload resume');
    click(/Collapse setup/);
    expect(toggle.getAttribute('aria-controls')).toBeNull();
    expect(document.activeElement).toBe(toggle);
    click(/^Setup/);
    click(/Set up later/);
    expect(document.activeElement).toBe(page.getByRole('button', { name: /Resume first-run/ }));
    click(/Resume first-run/);
    expect(document.activeElement?.textContent).toBe('2. Upload resume');
    click(/Collapse setup/);
    render(false);
    expect(page.getAllByRole('listitem')).toHaveLength(2);
  } finally {
    act(() => root.unmount());
    host.remove();
  }
});

it('keeps the semantic ordered setup steps and makes only the duplicate manual number presentational', async () => {
  const { FirstRunWizard } = await modules['./first-run-wizard.tsx']!();
  vi.stubGlobal('localStorage', { getItem: () => null, setItem: vi.fn(), removeItem: vi.fn() });
  const labels = [
    'Create profile', 'Upload resume', 'Review extracted facts', 'Configure desired jobs',
    'Configure location and remote preferences', 'Configure application preferences',
    'Configure AI', 'Enable sources', 'Choose automation level', 'Run first search',
  ];
  const steps = labels.map((label, index) => ({
    id: `step-${index + 1}`,
    label,
    description: `Description for ${label}`,
    complete: index === 0,
    action: index === 9 ? 'search' as const : index === 8 ? 'acknowledge' as const : 'navigate' as const,
    actionLabel: index === 9 ? 'Run saved search' : `Open ${label}`,
  }));
  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  const navigations: string[] = [];
  const searches: string[] = [];
  const sources: string[] = [];
  let ranSearch = 0;
  try {
    await act(async () => {
      root.render(<FirstRunWizard
        profileId="fixture-profile"
        steps={steps}
        sources={[{ id: 'source-1', name: 'Harborlight Careers', provider: 'Greenhouse' }]}
        searches={[{ id: 'search-1', name: 'Systems Administrator' }]}
        selectedSourceId="source-1" selectedSearchId="search-1" canRunSearch busy={false}
        onNavigate={(id: string) => navigations.push(id)}
        onAcknowledge={vi.fn()}
        onSelectSource={(id: string) => sources.push(id)}
        onSelectSearch={(id: string) => searches.push(id)}
        onRunSearch={() => { ranSearch += 1; }}
      />);
    });
    const list = within(host).getByRole('list', { name: 'First-run steps' });
    expect(list.tagName).toBe('OL');
    const items = [...list.children].filter(child => child.tagName === 'LI');
    expect(items).toHaveLength(labels.length);
    expect(within(host).getAllByRole('listitem')).toHaveLength(labels.length);
    items.forEach((item, index) => {
      const label = item.querySelector('strong')!;
      const number = label.querySelector('span[aria-hidden="true"]');
      expect(number?.textContent).toBe(`${index + 1}. `);
      expect(label.textContent).toBe(`${index + 1}. ${labels[index]}`);
      const readableText = [...label.childNodes]
        .filter(node => node !== number)
        .map(node => node.textContent)
        .join('');
      expect(readableText).toBe(labels[index]);
    });
    const searchFields = host.querySelectorAll('#first-run-search-profile, #first-run-source');
    expect(searchFields).toHaveLength(2);
    expect(searchFields[0].closest('li')).toBe(items[9]);
    expect(items[8].querySelector('#first-run-source')).toBeNull();
    await act(async () => {
      fireEvent.click(within(items[3] as HTMLElement).getByRole('button', { name: 'Open Configure desired jobs' }));
      fireEvent.change(host.querySelector('#first-run-search-profile')!, { target: { value: 'search-1' } });
      fireEvent.change(host.querySelector('#first-run-source')!, { target: { value: 'source-1' } });
      fireEvent.click(within(items[9] as HTMLElement).getByRole('button', { name: 'Run saved search' }));
    });
    expect(navigations).toEqual(['step-4']);
    expect(searches).toEqual(['search-1']);
    expect(sources).toEqual(['source-1']);
    expect(ranSearch).toBe(1);
  } finally {
    act(() => root.unmount());
    host.remove();
  }
});
