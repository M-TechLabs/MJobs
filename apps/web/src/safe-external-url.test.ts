import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';
import { safeExternalHref } from './safe-external-url';

describe('safeExternalHref', () => {
  it('accepts credential-free http(s) URLs', () => {
    expect(safeExternalHref('https://example.com/jobs/1?x=1')).toBe('https://example.com/jobs/1?x=1');
    expect(safeExternalHref('http://example.com/a')).toBe('http://example.com/a');
  });
  it.each([
    'javascript:alert(1)', ' javascript:alert(1)', 'JaVaScRiPt:alert(1)', 'data:text/html,<script>alert(1)</script>',
    'vbscript:msgbox(1)', 'file:///etc/passwd', 'ftp://example.com/x', '//example.com/x', '/relative/path',
    'https://user:pw@example.com/', 'https://', 'not a url', '',
  ])('rejects %s', value => {
    expect(safeExternalHref(value)).toBeNull();
  });
  it('rejects non-strings and oversized values', () => {
    for (const value of [null, undefined, 42, {}, ['https://example.com']]) expect(safeExternalHref(value)).toBeNull();
    expect(safeExternalHref('https://example.com/' + 'a'.repeat(2100))).toBeNull();
  });
});

describe('job detail link sinks', () => {
  const mainSource = readFileSync(new URL('./main.tsx', import.meta.url), 'utf8');
  it('never binds backend-supplied URLs to href without the http(s) guard', () => {
    expect(mainSource).not.toMatch(/href=\{(?:detail|p)\.(?:source_url|application_url)\}/);
    expect(mainSource).toContain('href={safeExternalHref(detail.application_url)!}');
    expect(mainSource).toContain('href={safeExternalHref(p.source_url)!}');
    expect(mainSource).toContain('href={safeExternalHref(p.application_url)!}');
  });
});
