import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';

const mainSource = readFileSync(new URL('./main.tsx', import.meta.url), 'utf8');

describe('ATS provider filter choices', () => {
  it('exposes and round-trips the supported Recruitee and Workable values', () => {
    expect(mainSource).toContain("type AtsProviderFilter = 'greenhouse'|'lever'|'recruitee'|'workable'|'mock-ats'|'';");
    expect(mainSource).toContain('<option value="recruitee">Recruitee</option><option value="workable">Workable</option>');
    expect(mainSource).toContain('setAtsProvider(filters.ats_provider||\'\')');
    expect(mainSource).toContain('ats_provider:atsProvider');
    expect(mainSource).toContain("params.set('ats_provider',current.atsProvider)");
  });
});
