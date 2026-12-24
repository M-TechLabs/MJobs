import { describe, expect, it, vi } from 'vitest';
import {
  createJobComparisonClient,
  JobComparisonClientError,
  requireJobsMembership,
  type JobsMembershipContext,
} from './job-comparison-client';

const profileId = 'profile 7';
const searchProfileId = 'search #2';
const jobIds = ['job 2', 'job 1'];

const responseBody = {
  profile_id: profileId,
  search_profile_id: searchProfileId,
  job_ids: [...jobIds],
  jobs: [
    {
      job_id: 'job 2',
      title: 'Cloud Administrator',
      company: 'Company Two',
      match_score: 82.5,
      scoring_contributions: [{
        dimension: 'skills',
        weight: 70,
        raw_score: 90,
        weighted_contribution: 63,
        explanation: 'Stored deterministic score contribution.',
        provenance: { source: 'legacy_match', evidence_ref: 'match:job-2' },
      }],
    },
    {
      job_id: 'job 1',
      title: null,
      company: null,
      match_score: null,
      scoring_contributions: [],
    },
  ],
  shared_requirements: [{
    term: 'kubernetes',
    job_ids: ['job 2', 'job 1'],
    provenance: [
      { job_id: 'job 2', source: 'structured_feed', evidence_ref: 'req-2' },
      { job_id: 'job 1', source: 'structured_feed', evidence_ref: 'req-1' },
    ],
  }],
  job_specific_requirements: [{
    term: 'ansible',
    job_id: 'job 2',
    provenance: { source: 'structured_feed', evidence_ref: 'req-2-ansible' },
  }],
  unknowns: [
    { category: 'required_terms', job_ids: ['job 1'], reason: 'REQUIREMENTS_MISSING' },
    { category: 'match_score', job_ids: ['job 1'], reason: 'MATCH_SCORE_MISSING' },
    { category: 'contributions', job_ids: ['job 1'], reason: 'SCORING_CONTRIBUTIONS_MISSING' },
  ],
};

function jsonResponse(body: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
  } as Response;
}

describe('job comparison client', () => {
  it('posts only the selected scope and preserves stored scores, contributions, provenance, and unknowns', async () => {
    const fetchImpl = vi.fn().mockResolvedValue(jsonResponse(responseBody));
    const client = createJobComparisonClient(fetchImpl);

    const result = await client.compare(profileId, searchProfileId, jobIds);

    expect(result).toEqual(responseBody);
    expect(result.jobs[0].scoring_contributions[0].provenance).toEqual({
      source: 'legacy_match', evidence_ref: 'match:job-2',
    });
    expect(result.jobs[1].match_score).toBeNull();
    expect(result.unknowns).toContainEqual({
      category: 'match_score', job_ids: ['job 1'], reason: 'MATCH_SCORE_MISSING',
    });
    expect(fetchImpl).toHaveBeenCalledExactlyOnceWith(
      '/profiles/profile%207/search-profiles/search%20%232/jobs/compare',
      {
        method: 'POST', signal: expect.any(AbortSignal),
        headers: { accept: 'application/json', 'content-type': 'application/json' },
        body: JSON.stringify({ job_ids: jobIds }),
      },
    );
  });

  it('posts the accepted membership context with explicit false and cleared text intact', async () => {
    const fetchImpl = vi.fn().mockResolvedValue(jsonResponse(responseBody));
    const client = createJobComparisonClient(fetchImpl);
    const context: JobsMembershipContext = {
      version: 2, profile_id: profileId, search_profile_id: searchProfileId,
      query: { title: '', include_dismissed: true, include_blacklisted: false },
    };

    await expect(client.compare(profileId, searchProfileId, jobIds, undefined, context)).resolves.toEqual(responseBody);
    expect(fetchImpl.mock.calls[0][1].body).toBe(JSON.stringify({
      job_ids: jobIds, membership_context: context,
    }));
  });

  it('requests a Jobs refresh when the current posting window no longer includes a selection', async () => {
    const client = createJobComparisonClient(vi.fn().mockResolvedValue(jsonResponse({
      detail: { code: 'JOB_COMPARISON_STALE_VIEW' },
    }, 409)));
    await expect(client.compare(profileId, searchProfileId, jobIds)).rejects.toMatchObject({
      kind: 'STALE_VIEW', state: 'STALE', status: 409, recovery: 'REFRESH', retryable: false,
      message: 'The posting window changed. Refresh Jobs results before comparing again.',
    });
  });


  it('binds the server view to the exact GET, including omitted filters and numeric values', () => {
    const params = new URLSearchParams('title=&salary_min=25.00&include_blacklisted=false&sort=score');
    const context = {
      version: 2, profile_id: profileId, search_profile_id: searchProfileId,
      query: { title: '', salary_min: 25, include_blacklisted: false },
    };
    expect(requireJobsMembership(context, profileId, searchProfileId, params)).toEqual(context);
    for (const query of [
      { ...context.query, title: 'other' }, { ...context.query, include_dismissed: false },
      { ...context.query, include_blacklisted: 'false' }, { title: '', salary_min: 25 },
    ]) {
      expect(() => requireJobsMembership({ ...context, query }, profileId, searchProfileId, params))
        .toThrow(JobComparisonClientError);
    }
  });

  it('requires an explicitly cleared application filter in the echoed Jobs scope', () => {
    const params = new URLSearchParams('application_link_status=&title=Engineer&sort=score');
    const context = {
      version: 2, profile_id: profileId, search_profile_id: searchProfileId,
      query: { application_link_status: '', title: 'Engineer' },
    };
    expect(requireJobsMembership(context, profileId, searchProfileId, params)).toEqual(context);
    expect(() => requireJobsMembership(
      { ...context, query: { title: 'Engineer' } }, profileId, searchProfileId, params,
    )).toThrow(JobComparisonClientError);
  });

  it('rejects a foreign, malformed or conflicting view before sending any comparison', async () => {
    const fetchImpl = vi.fn();
    const client = createJobComparisonClient(fetchImpl);
    const context: JobsMembershipContext = {
      version: 2, profile_id: profileId, search_profile_id: searchProfileId, query: {},
    };
    await expect(client.compare(profileId, searchProfileId, jobIds, { include_dismissed: true }, context))
      .rejects.toMatchObject({ kind: 'INVALID_REQUEST' });
    for (const view of [
      { ...context, version: 1 }, { ...context, profile_id: 'other' },
      { ...context, search_profile_id: 'other' }, { ...context, query: { sort: 'score' } },
      { ...context, query: { salary_min: Infinity } }, { ...context, query: { q: false } }, null,
    ]) {
      await expect(client.compare(profileId, searchProfileId, jobIds, undefined, view as JobsMembershipContext))
        .rejects.toBeInstanceOf(JobComparisonClientError);
    }
    expect(fetchImpl).not.toHaveBeenCalled();
  });

  it.each([
    { include_dismissed: true, include_blacklisted: false },
    { include_dismissed: false, include_blacklisted: true },
    { include_dismissed: false, include_blacklisted: false },
    { include_dismissed: true, include_blacklisted: true },
    { include_dismissed: true },
    { include_blacklisted: false },
    {},
  ])('preserves explicit temporary visibility without changing selected scope: %j', async visibility => {
    const fetchImpl = vi.fn().mockResolvedValue(jsonResponse(responseBody));
    const client = createJobComparisonClient(fetchImpl);
    const result = await client.compare(profileId, searchProfileId, jobIds, visibility);

    expect(result).toEqual(responseBody);
    const [url, init] = fetchImpl.mock.calls[0];
    expect(url).toBe('/profiles/profile%207/search-profiles/search%20%232/jobs/compare');
    expect(init.method).toBe('POST');
    expect(JSON.parse(init.body)).toEqual({ job_ids: jobIds, ...visibility });
  });

  it.each([
    null, [], true, 'false',
    { include_dismissed: 'true' },
    { include_blacklisted: 1 },
    { include_dismissed: {} },
    { unrelated: true },
    { job_ids: ['foreign-job-1', 'foreign-job-2'] },
    { include_dismissed: true, include_blacklisted: false, job_ids: ['foreign-job'] },
  ])('rejects invalid visibility before fetching: %j', async visibility => {
    const fetchImpl = vi.fn().mockResolvedValue(jsonResponse(responseBody));
    const client = createJobComparisonClient(fetchImpl);
    await expect(client.compare(profileId, searchProfileId, jobIds,
      visibility as unknown as NonNullable<Parameters<typeof client.compare>[3]>))
      .rejects.toMatchObject({ kind: 'INVALID_REQUEST', retryable: false });
    expect(fetchImpl).not.toHaveBeenCalled();
  });

  it('rejects mismatched profile or saved-search echoes without exposing the body', async () => {
    for (const override of [
      { profile_id: 'foreign-profile' },
      { search_profile_id: 'foreign-search' },
    ]) {
      const client = createJobComparisonClient(vi.fn().mockResolvedValue(jsonResponse({
        ...responseBody, ...override, private: 'do-not-leak',
      })));
      await expect(client.compare(profileId, searchProfileId, jobIds)).rejects.toMatchObject({
        kind: 'SCOPE_MISMATCH', retryable: false,
      });
    }
  });

  it('preserves signed feedback and preferred-skill deduction contributions', async () => {
    const reconciled = {
      ...responseBody,
      jobs: [
        {
          ...responseBody.jobs[0],
          match_score: 55.37,
          scoring_contributions: [
            ...responseBody.jobs[0].scoring_contributions,
            {
              dimension: 'feedback_preference_salary', weight: 15, raw_score: 0,
              weighted_contribution: -8.3,
              explanation: 'Reviewed salary feedback preference reduced the score.',
              provenance: { source: 'FEEDBACK_PREFERENCE_SALARY_FIT',
                evidence_ref: 'match:fit_factors/salary' },
            },
            {
              dimension: 'preferred_skill_deduction_kubernetes', weight: 3, raw_score: 0,
              weighted_contribution: -3,
              explanation: 'Preferred skill explicitly denied in approved profile evidence: Kubernetes (-3 points).',
              provenance: { source: 'EXPLICIT_APPROVED_DENIAL',
                evidence_ref: 'preferred_skill_denial:KUBERNETES' },
            },
          ],
        },
        responseBody.jobs[1],
      ],
    };
    const result = await createJobComparisonClient(
      vi.fn().mockResolvedValue(jsonResponse(reconciled)),
    ).compare(profileId, searchProfileId, jobIds);
    expect(result).toEqual(reconciled);
    expect(result.jobs[0].scoring_contributions.map(row => row.weighted_contribution))
      .toContain(-3);
  });

  it('rejects reordered or foreign selected-job IDs', async () => {
    const cases = [
      { ...responseBody, job_ids: ['job 1', 'job 2'] },
      { ...responseBody, jobs: [responseBody.jobs[1], responseBody.jobs[0]] },
      { ...responseBody, jobs: [{ ...responseBody.jobs[0], job_id: 'foreign-job' }, responseBody.jobs[1]] },
    ];
    for (const body of cases) {
      const client = createJobComparisonClient(vi.fn().mockResolvedValue(jsonResponse(body)));
      await expect(client.compare(profileId, searchProfileId, jobIds)).rejects.toMatchObject({
        kind: 'SCOPE_MISMATCH',
      });
    }
  });

  it('fails closed on missing or malformed unknown fields and requirement rows', async () => {
    const cases = [
      (() => { const { unknowns: _unknowns, ...missing } = responseBody; return missing; })(),
      { ...responseBody, unknowns: [{ category: 'candidate_qualification', job_ids: ['job 2'], reason: 'INFERRED' }] },
      { ...responseBody, unknowns: [{ category: 'required_terms', job_ids: ['foreign-job'], reason: 'REQUIREMENTS_MISSING' }] },
      { ...responseBody, shared_requirements: [{ ...responseBody.shared_requirements[0], provenance: [] }] },
      { ...responseBody, job_specific_requirements: [{ ...responseBody.job_specific_requirements[0], provenance: { source: '' } }] },
      { ...responseBody, jobs: [{ ...responseBody.jobs[0], scoring_contributions: [{ dimension: 'skills' }] }, responseBody.jobs[1]] },
      { ...responseBody, jobs: [responseBody.jobs[0], { ...responseBody.jobs[1], match_score: 90 }] },
    ];
    for (const body of cases) {
      const client = createJobComparisonClient(vi.fn().mockResolvedValue(jsonResponse(body)));
      await expect(client.compare(profileId, searchProfileId, jobIds)).rejects.toBeInstanceOf(
        JobComparisonClientError,
      );
    }
  });

  it('preserves separate unknown reasons for one job and category', async () => {
    const body = {
      ...responseBody,
      unknowns: [
        ...responseBody.unknowns,
        { category: 'required_terms' as const, job_ids: ['job 1'], reason: 'REQUIREMENT_TERM_UNKNOWN' as const },
        { category: 'required_terms' as const, job_ids: ['job 1'], reason: 'REQUIREMENT_PROVENANCE_UNKNOWN' as const },
      ],
    };
    const client = createJobComparisonClient(vi.fn().mockResolvedValue(jsonResponse(body)));

    const result = await client.compare(profileId, searchProfileId, jobIds);

    expect(result.unknowns.slice(-2)).toEqual(body.unknowns.slice(-2));
  });

  it('maps stale 409 to a safe refresh error without leaking response details', async () => {
    const fetchImpl = vi.fn().mockResolvedValue(jsonResponse({
      detail: { code: 'JOB_COMPARISON_STALE_CONTEXT', secret: 'private-server-detail' },
    }, 409));
    const client = createJobComparisonClient(fetchImpl);

    await expect(client.compare(profileId, searchProfileId, jobIds)).rejects.toMatchObject({
      kind: 'STALE_CONTEXT', state: 'STALE', status: 409, recovery: 'REFRESH', retryable: false,
    });
    try {
      await client.compare(profileId, searchProfileId, jobIds);
    } catch (error) {
      expect(error).toBeInstanceOf(JobComparisonClientError);
      expect((error as Error).message).toMatch(/refresh/i);
      expect((error as Error).message).not.toMatch(/private-server-detail|JOB_COMPARISON/);
      expect(error).not.toHaveProperty('response');
      expect(error).not.toHaveProperty('body');
    }
  });

  it('validates request IDs and the 2-to-10 unique selection before fetching', async () => {
    const fetchImpl = vi.fn();
    const client = createJobComparisonClient(fetchImpl);

    await expect(client.compare(profileId, searchProfileId, ['job-1'])).rejects.toMatchObject({
      kind: 'INVALID_REQUEST',
    });
    await expect(client.compare(profileId, searchProfileId, ['job-1', 'job-1'])).rejects.toMatchObject({
      kind: 'INVALID_REQUEST',
    });
    await expect(client.compare('profile/other', searchProfileId, jobIds)).rejects.toMatchObject({
      kind: 'INVALID_REQUEST',
    });
    expect(fetchImpl).not.toHaveBeenCalled();
  });
});
