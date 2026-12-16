// @vitest-environment jsdom
import React, {act} from 'react';
import {createRoot, type Root} from 'react-dom/client';
import {fireEvent, getByRole} from '@testing-library/dom';
import {afterEach, beforeEach, describe, expect, it, vi} from 'vitest';
import {ResumeImpactAnalysisConnected} from './resume-impact-analysis';
import type {ResumeImpactAnalysisClient, ResumeImpactHistory, ResumeImpactRevision} from './resume-impact-analysis-client';

const finding = {
  finding_id: 'finding-1', source_fact_id: 'fact-1', source_fact_kind: 'accomplishment',
  source_fact_text: 'Cut incident backlog by 35%.', source_text_sha256: 'a'.repeat(64),
  evidence_source: 'Operations notebook, 2022.', evidence_source_fact_id: 'fact-1',
  verified: true, user_approved: true, confidence: 95,
  metrics: [{value: '35%', evidence_status: 'NEEDS_EVIDENCE' as const, evidence_fact_id: null,
    prompt: 'Confirm this number against its source or attach supporting evidence. No number was inferred.'}],
  assessments: {specificity: 'NO_GENERAL_WORDING_MATCHED', impact: 'NO_OUTCOME_MEASURE_FOUND', readability: 'NO_LENGTH_FLAG'},
  word_count: 5, prompts: ['One or more numbers need source confirmation before use.'],
  decision_options: ['ACKNOWLEDGED' as const, 'DISMISSED' as const],
};
const revision = {
  id: 'revision-1', analysis_id: 'analysis-1', profile_id: 'profile-1', job_id: 'job-1', revision: 1,
  profile_version: 'p'.repeat(64), job_fingerprint: 'j'.repeat(64), analyzer_version: 1,
  findings: [finding], decisions: {'finding-1': {status: 'PENDING' as const, note: null}},
  request_id: 'run-1', created_at: '2026-12-14T00:00:00Z',
};
const history: ResumeImpactHistory = {profile_id: 'profile-1', job_id: 'job-1', current: revision, history: [revision], current_scope: true};

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: Error) => void;
  const promise = new Promise<T>((accept, decline) => { resolve = accept; reject = decline; });
  return {promise, resolve, reject};
}

function scopedHistory(profileId: string, jobId: string, text: string, rowVersion = revision.profile_version,
                       scopeCurrent = true, revisionNumber = 1): ResumeImpactHistory {
  const scopedRevision = {...revision, id: `${profileId}-${jobId}-revision`, revision: revisionNumber,
    profile_id: profileId, job_id: jobId,
    profile_version: rowVersion, findings: [{...finding, source_fact_text: text}]};
  return {profile_id: profileId, job_id: jobId, current: scopedRevision,
    history: [scopedRevision], current_scope: scopeCurrent};
}

let container: HTMLDivElement;
let root: Root;
beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  container = document.createElement('div');
  document.body.append(container);
  root = createRoot(container);
});
afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  vi.unstubAllGlobals();
});

async function settle() {
  await act(async () => { await Promise.resolve(); await Promise.resolve(); });
}

describe('resume impact connected component', () => {
  it('shows exact source, evidence gaps, decision controls, and saved decision status', async () => {
    const acknowledgedRevision: ResumeImpactRevision = {...revision, id: 'revision-2', revision: 2,
      decisions: {'finding-1': {status: 'ACKNOWLEDGED', note: null}}};
    const acknowledgedHistory: ResumeImpactHistory = {...history, current: acknowledgedRevision,
      history: [acknowledgedRevision, revision]};
    const client = {
      load: vi.fn().mockResolvedValueOnce(history).mockResolvedValueOnce(acknowledgedHistory),
      analyze: vi.fn(),
      decide: vi.fn(async () => ({revision: acknowledgedRevision, replayed: false,
        original_fact_preserved: true, readback_verified: true})),
    } as unknown as ResumeImpactAnalysisClient;
    await act(async () => root.render(<ResumeImpactAnalysisConnected profileId="profile-1" jobId="job-1"
      profileVersion={revision.profile_version} jobFingerprint={revision.job_fingerprint} client={client}/>));
    await settle();

    expect(container.textContent).toContain(finding.source_fact_text);
    expect(container.textContent).toContain(finding.evidence_source);
    expect(container.textContent).toContain('35%');
    expect(container.textContent).toContain('source confirmation needed');
    expect(container.textContent).toContain('No number was inferred.');
    expect(container.textContent).toContain('Decision: Pending review');
    expect(container.textContent).not.toContain('Rewrite this bullet');
    expect(container.textContent).not.toContain('Generate resume');

    await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Acknowledge finding'})));
    expect(client.decide).toHaveBeenCalledWith(expect.objectContaining({
      profileId: 'profile-1', jobId: 'job-1', analysisId: 'analysis-1', findingId: 'finding-1',
      decision: 'ACKNOWLEDGED', expectedRevision: 1,
    }));
    expect(container.textContent).toContain('Decision: Acknowledged');
  });

  it('does not expose decision controls for a stale profile/job analysis', async () => {
    const stale = {...history, current_scope: false};
    const client = {load: vi.fn(async () => stale), analyze: vi.fn(), decide: vi.fn()} as unknown as ResumeImpactAnalysisClient;
    await act(async () => root.render(<ResumeImpactAnalysisConnected profileId="profile-1" jobId="job-1"
      profileVersion={revision.profile_version} jobFingerprint={revision.job_fingerprint} client={client}/>));
    await settle();

    expect(container.textContent).toContain('The saved profile or job changed');
    expect(container.querySelector('button[aria-label="Acknowledge finding"]')).toBeNull();
    expect(container.textContent).not.toContain('Dismiss finding');
  });

  it('shows prior source text and decisions in the immutable history', async () => {
    const previous = {...revision, id: 'revision-prior', revision: 1,
      decisions: {'finding-1': {status: 'DISMISSED' as const, note: 'Previously reviewed.'}}};
    const current = {...revision, id: 'revision-current', revision: 2,
      decisions: {'finding-1': {status: 'ACKNOWLEDGED' as const, note: null}}};
    const withHistory = {...history, current, history: [current, previous]};
    const client = {load: vi.fn(async () => withHistory), analyze: vi.fn(), decide: vi.fn()} as unknown as ResumeImpactAnalysisClient;
    await act(async () => root.render(<ResumeImpactAnalysisConnected profileId="profile-1" jobId="job-1"
      profileVersion={revision.profile_version} jobFingerprint={revision.job_fingerprint} client={client}/>));
    await settle();

    expect(container.textContent).toContain('Earlier decision history (1)');
    expect(container.textContent).toContain(finding.source_fact_text);
    expect(container.textContent).toContain('Decision: Dismissed');
  });

  it('fences delayed history refreshes across profile changes and A-B-A generations', async () => {
    const firstA = deferred<ResumeImpactHistory>();
    const middleB = deferred<ResumeImpactHistory>();
    const latestA = deferred<ResumeImpactHistory>();
    const client = {load: vi.fn()
      .mockReturnValueOnce(firstA.promise).mockReturnValueOnce(middleB.promise).mockReturnValueOnce(latestA.promise),
    analyze: vi.fn(), decide: vi.fn()} as unknown as ResumeImpactAnalysisClient;
    await act(async () => root.render(<ResumeImpactAnalysisConnected profileId="profile-1" jobId="job-1"
      profileVersion={revision.profile_version} jobFingerprint={revision.job_fingerprint} client={client}/>));
    await act(async () => root.render(<ResumeImpactAnalysisConnected profileId="profile-2" jobId="job-2"
      profileVersion="profile-version-b" jobFingerprint="job-fingerprint-b" client={client}/>));
    expect(container.textContent).not.toContain(finding.source_fact_text);
    await act(async () => root.render(<ResumeImpactAnalysisConnected profileId="profile-1" jobId="job-1"
      profileVersion={revision.profile_version} jobFingerprint={revision.job_fingerprint} client={client}/>));
    latestA.resolve(scopedHistory('profile-1', 'job-1', 'Latest A generation source.'));
    await settle();
    expect(container.textContent).toContain('Latest A generation source.');
    firstA.resolve(scopedHistory('profile-1', 'job-1', 'Stale first A source.'));
    middleB.resolve(scopedHistory('profile-2', 'job-2', 'Stale B source.'));
    await settle();
    expect(container.textContent).toContain('Latest A generation source.');
    expect(container.textContent).not.toContain('Stale first A source.');
    expect(container.textContent).not.toContain('Stale B source.');
  });

  it('ignores delayed decision success after profile and job selection changes', async () => {
    const decision = deferred<{revision: ResumeImpactRevision; replayed: boolean; original_fact_preserved: true; readback_verified: true}>();
    const client = {load: vi.fn().mockResolvedValueOnce(history)
      .mockResolvedValueOnce(scopedHistory('profile-2', 'job-2', 'Current B source.', 'profile-version-b')),
    analyze: vi.fn(), decide: vi.fn(() => decision.promise)} as unknown as ResumeImpactAnalysisClient;
    await act(async () => root.render(<ResumeImpactAnalysisConnected profileId="profile-1" jobId="job-1"
      profileVersion={revision.profile_version} jobFingerprint={revision.job_fingerprint} client={client}/>));
    await settle();
    await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Acknowledge finding'})));
    await act(async () => root.render(<ResumeImpactAnalysisConnected profileId="profile-2" jobId="job-2"
      profileVersion="profile-version-b" jobFingerprint="job-fingerprint-b" client={client}/>));
    expect(container.textContent).not.toContain(finding.source_fact_text);
    await settle();
    decision.resolve({revision: {...revision, revision: 2, decisions: {'finding-1': {status: 'ACKNOWLEDGED', note: null}}},
      replayed: false, original_fact_preserved: true, readback_verified: true});
    await settle();
    expect(container.textContent).toContain('Current B source.');
    expect(container.textContent).not.toContain(finding.source_fact_text);
  });

  it('retains the current revision when an older decision rejects after a revision transition', async () => {
    const decision = deferred<never>();
    const current = scopedHistory('profile-1', 'job-1', 'Revision two readback.', 'profile-version-two', false, 2);
    const client = {load: vi.fn().mockResolvedValueOnce(history).mockResolvedValueOnce(current),
      analyze: vi.fn(), decide: vi.fn(() => decision.promise)} as unknown as ResumeImpactAnalysisClient;
    await act(async () => root.render(<ResumeImpactAnalysisConnected profileId="profile-1" jobId="job-1"
      profileVersion={revision.profile_version} jobFingerprint={revision.job_fingerprint} client={client}/>));
    await settle();
    await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Acknowledge finding'})));
    await act(async () => root.render(<ResumeImpactAnalysisConnected profileId="profile-1" jobId="job-1"
      profileVersion="profile-version-two" jobFingerprint="job-fingerprint-two" client={client}/>));
    await settle();
    decision.reject(new Error('Old decision was refused.'));
    await settle();
    expect(container.textContent).toContain('Analysis revision 2');
    expect(container.textContent).toContain('Revision two readback.');
    expect(container.textContent).not.toContain('Old decision was refused.');
    expect(container.textContent).toContain('The saved profile or job changed');
  });

  it('ignores delayed history completion after component cleanup', async () => {
    const pending = deferred<ResumeImpactHistory>();
    const client = {load: vi.fn(() => pending.promise), analyze: vi.fn(), decide: vi.fn()} as unknown as ResumeImpactAnalysisClient;
    await act(async () => root.render(<ResumeImpactAnalysisConnected profileId="profile-1" jobId="job-1"
      profileVersion={revision.profile_version} jobFingerprint={revision.job_fingerprint} client={client}/>));
    await act(async () => root.unmount());
    pending.resolve(history);
    await settle();
    expect(container.textContent).toBe('');
  });
});
