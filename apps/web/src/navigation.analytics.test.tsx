import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import { MainNavigation, type Tab } from './navigation';

describe('source attribution analytics navigation', () => {
  it('exposes an Analytics destination in the main navigation', () => {
    const html = renderToStaticMarkup(<MainNavigation
      tab={'Analytics' as Tab}
      jobsCount={0}
      applicationsCount={0}
      reviewQueueCount={0}
      onNavigate={vi.fn()}
    />);

    expect(html).toContain('aria-label="Analytics"');
    expect(html).toContain('data-navigation-destination="Analytics"');
  });
});
