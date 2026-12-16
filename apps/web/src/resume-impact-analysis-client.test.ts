import {describe, expect, it, vi} from 'vitest';
import {createResumeImpactAnalysisClient, resumeImpactHistoryUrl, type ResumeImpactRevision} from './resume-impact-analysis-client';

const finding = {
  finding_id: 'finding-1', source_fact_id: 'fact-1', source_fact_kind: 'accomplishment',
  source_fact_text: 'Reduced reopen rate to 4%.', source_text_sha256: 'a'.repeat(64),
  evidence_source: 'Synthetic service report: 4%.', evidence_source_fact_id: 'fact-1',
  verified: true, user_approved: true, confidence: 95,
  metrics: [{value: '4%', evidence_status: 'SOURCE_MATCH' as const, evidence_fact_id: null, prompt: null}],
  assessments: {specificity: 'NO_GENERAL_WORDING_MATCHED', impact: 'EVIDENCE_LINKED', readability: 'NO_LENGTH_FLAG'},
  word_count: 5, prompts: [], decision_options: ['ACKNOWLEDGED' as const, 'DISMISSED' as const],
};
const revision: ResumeImpactRevision = {
  id: 'revision-1', analysis_id: 'analysis-1', profile_id: 'profile/7', job_id: 'job 9',
  revision: 1, profile_version: 'profile-version', job_fingerprint: 'job-fingerprint',
  analyzer_version: 1, findings: [finding], decisions: {'finding-1': {status: 'PENDING', note: null}},
  request_id: 'request-1', created_at: '2026-12-14T00:00:00Z',
};
const history = {profile_id: revision.profile_id, job_id: revision.job_id, current: revision, history: [revision], current_scope: true};
const response = (body: unknown, status = 200) => new Response(JSON.stringify(body), {status, headers: {'content-type': 'application/json'}});

describe('resume impact analysis client', () => {
  it('encodes profile and job identifiers and validates durable scope readback', async () => {
    expect(resumeImpactHistoryUrl('profile/7', 'job 9')).toBe('/profiles/profile%2F7/jobs/job%209/resume-impact-analyses');
    const fetchImpl = vi.fn(async () => response(history)) as unknown as typeof fetch;
    const result = await createResumeImpactAnalysisClient({fetchImpl}).load('profile/7', 'job 9');
    expect(result.current?.analysis_id).toBe('analysis-1');
    expect(fetchImpl).toHaveBeenCalledWith('/profiles/profile%2F7/jobs/job%209/resume-impact-analyses', expect.objectContaining({method: 'GET'}));
  });

  it('posts scope-bound analysis input and checks persisted source facts match the preview', async () => {
    const fetchImpl = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => response({
      revision, analysis: {profile_id: revision.profile_id, profile_version: revision.profile_version,
        job_id: revision.job_id, job_fingerprint: revision.job_fingerprint, read_only: true, findings: [finding]},
      replayed: false, readback_verified: true,
    })) as unknown as typeof fetch;
    const client = createResumeImpactAnalysisClient({fetchImpl});
    const result = await client.analyze({profileId: 'profile/7', jobId: 'job 9', profileVersion: 'profile-version',
      jobFingerprint: 'job-fingerprint', expectedRevision: 0, requestId: 'request-1'});
    expect(result.revision.findings[0].source_fact_text).toBe(finding.source_fact_text);
    const init = (fetchImpl as unknown as ReturnType<typeof vi.fn>).mock.calls[0][1] as RequestInit;
    expect(JSON.parse(String(init.body))).toEqual({expected_profile_version: 'profile-version',
      expected_job_fingerprint: 'job-fingerprint', expected_revision: 0, request_id: 'request-1'});
  });

  it('posts an explicit decision and rejects mismatched durable decision readback', async () => {
    const saved = {...revision, revision: 2, decisions: {'finding-1': {status: 'ACKNOWLEDGED' as const, note: null}}};
    const fetchImpl = vi.fn(async () => response({revision: saved, replayed: false,
      original_fact_preserved: true, readback_verified: true})) as unknown as typeof fetch;
    const client = createResumeImpactAnalysisClient({fetchImpl});
    const result = await client.decide({profileId: 'profile/7', jobId: 'job 9', analysisId: 'analysis-1',
      findingId: 'finding-1', decision: 'ACKNOWLEDGED', note: null, profileVersion: 'profile-version',
      jobFingerprint: 'job-fingerprint', expectedRevision: 1, requestId: 'decision-1'});
    expect(result.revision.decisions['finding-1'].status).toBe('ACKNOWLEDGED');

    const badClient = createResumeImpactAnalysisClient({fetchImpl: vi.fn(async () => response({
      revision: {...saved, decisions: {'finding-1': {status: 'PENDING', note: null}}},
      replayed: false, original_fact_preserved: true, readback_verified: true,
    })) as unknown as typeof fetch});
    await expect(badClient.decide({profileId: 'profile/7', jobId: 'job 9', analysisId: 'analysis-1',
      findingId: 'finding-1', decision: 'ACKNOWLEDGED', note: null, profileVersion: 'profile-version',
      jobFingerprint: 'job-fingerprint', expectedRevision: 1, requestId: 'decision-1'}))
      .rejects.toThrow(/decision readback/);
  });

  it('maps stale server responses to a reload instruction', async () => {
    const client = createResumeImpactAnalysisClient({fetchImpl: vi.fn(async () => response({}, 409)) as unknown as typeof fetch});
    await expect(client.load('profile/7', 'job 9')).rejects.toThrow(/stale.*reload/i);
  });
});
