import {withRequestDeadline} from './api';

export type ResumeImpactMetric = {
  value: string;
  evidence_status: 'SOURCE_MATCH' | 'NEEDS_EVIDENCE';
  evidence_fact_id: string | null;
  prompt: string | null;
};
export type ResumeImpactFinding = {
  finding_id: string;
  source_fact_id: string;
  source_fact_kind: string;
  source_fact_text: string;
  source_text_sha256: string;
  evidence_source: string;
  evidence_source_fact_id: string;
  verified: boolean;
  user_approved: boolean;
  confidence: number;
  metrics: ResumeImpactMetric[];
  assessments: {specificity: string; impact: string; readability: string};
  word_count: number;
  prompts: string[];
  decision_options: ('ACKNOWLEDGED' | 'DISMISSED')[];
};
export type ResumeImpactRevision = {
  id: string;
  analysis_id: string;
  profile_id: string;
  job_id: string;
  revision: number;
  profile_version: string;
  job_fingerprint: string;
  analyzer_version: number;
  findings: ResumeImpactFinding[];
  decisions: Record<string, {status: 'PENDING' | 'ACKNOWLEDGED' | 'DISMISSED'; note: string | null}>;
  request_id: string;
  created_at: string;
};
export type ResumeImpactHistory = {
  profile_id: string;
  job_id: string;
  current: ResumeImpactRevision | null;
  history: ResumeImpactRevision[];
  current_scope: boolean;
};
export type ResumeImpactAnalysisClient = ReturnType<typeof createResumeImpactAnalysisClient>;

export class ResumeImpactClientError extends Error {
  constructor(message: string, readonly status: number) {
    super(message);
    this.name = 'ResumeImpactClientError';
  }
}

export function resumeImpactHistoryUrl(profileId: string, jobId: string): string {
  return `/profiles/${encodeURIComponent(profileId)}/jobs/${encodeURIComponent(jobId)}/resume-impact-analyses`;
}

export function createResumeImpactAnalysisClient(options: {baseUrl?: string; fetchImpl?: typeof fetch} = {}) {
  const base = (options.baseUrl || '').replace(/\/$/, '');
  const fetcher = options.fetchImpl || fetch;
  async function request(path: string, init?: RequestInit): Promise<Response> {
    const response = await fetcher(base + path, {
      ...init,
      headers: {...(init?.body ? {'content-type': 'application/json'} : {}), ...init?.headers},
    });
    if (!response.ok) {
      const message = response.status === 404 ? 'Resume impact analysis scope was not found.'
        : response.status === 409 ? 'Resume impact analysis is stale. Reload the current profile and job.'
          : `Resume impact analysis request failed (${response.status}).`;
      throw new ResumeImpactClientError(message, response.status);
    }
    return response;
  }
  const readHistory = async (profileId: string, jobId: string): Promise<ResumeImpactHistory> => {
    const result = await (await request(resumeImpactHistoryUrl(profileId, jobId), {method: 'GET'})).json() as ResumeImpactHistory;
    if (result.profile_id !== profileId || result.job_id !== jobId || !Array.isArray(result.history)
        || (result.current && (result.current.profile_id !== profileId || result.current.job_id !== jobId
          || !Array.isArray(result.current.findings) || typeof result.current.decisions !== 'object'))) {
      throw new Error('Resume impact history readback did not match the selected profile and job.');
    }
    return result;
  };
  return {
    load(profileId: string, jobId: string) {
      return withRequestDeadline(async () => readHistory(profileId, jobId), fetcher);
    },
    analyze(input: {profileId: string; jobId: string; profileVersion: string; jobFingerprint: string; expectedRevision: number; requestId: string}) {
      return withRequestDeadline(async () => {
        const response = await (await request(resumeImpactHistoryUrl(input.profileId, input.jobId), {
          method: 'POST',
          body: JSON.stringify({
            expected_profile_version: input.profileVersion,
            expected_job_fingerprint: input.jobFingerprint,
            expected_revision: input.expectedRevision,
            request_id: input.requestId,
          }),
        })).json();
        const row = response?.revision as ResumeImpactRevision | undefined;
        const analysis = response?.analysis as {profile_id?: string; profile_version?: string; job_id?: string; job_fingerprint?: string; read_only?: boolean; findings?: ResumeImpactFinding[]} | undefined;
        if (!row || row.profile_id !== input.profileId || row.job_id !== input.jobId
            || row.profile_version !== input.profileVersion || row.job_fingerprint !== input.jobFingerprint
            || !analysis || analysis.profile_id !== input.profileId || analysis.profile_version !== input.profileVersion
            || analysis.job_id !== input.jobId || analysis.job_fingerprint !== input.jobFingerprint
            || analysis.read_only !== true || !Array.isArray(analysis.findings)
            || JSON.stringify(row.findings) !== JSON.stringify(analysis.findings)
            || response.readback_verified !== true) {
          throw new Error('Resume impact analysis readback did not match the current approved facts and saved job.');
        }
        return response as {revision: ResumeImpactRevision; replayed: boolean; readback_verified: true};
      }, fetcher);
    },
    decide(input: {profileId: string; jobId: string; analysisId: string; findingId: string; decision: 'ACKNOWLEDGED' | 'DISMISSED'; note: string | null; profileVersion: string; jobFingerprint: string; expectedRevision: number; requestId: string}) {
      return withRequestDeadline(async () => {
        const path = `${resumeImpactHistoryUrl(input.profileId, input.jobId)}/${encodeURIComponent(input.analysisId)}/decisions`;
        const response = await (await request(path, {
          method: 'POST',
          body: JSON.stringify({
            finding_id: input.findingId,
            decision: input.decision,
            note: input.note,
            expected_profile_version: input.profileVersion,
            expected_job_fingerprint: input.jobFingerprint,
            expected_revision: input.expectedRevision,
            request_id: input.requestId,
          }),
        })).json();
        const row = response?.revision as ResumeImpactRevision | undefined;
        if (!row || row.profile_id !== input.profileId || row.job_id !== input.jobId
            || row.analysis_id !== input.analysisId || row.profile_version !== input.profileVersion
            || row.job_fingerprint !== input.jobFingerprint
            || row.decisions?.[input.findingId]?.status !== input.decision
            || response.original_fact_preserved !== true || response.readback_verified !== true) {
          throw new Error('Resume impact decision readback did not preserve the current scope and original fact.');
        }
        return response as {revision: ResumeImpactRevision; replayed: boolean; original_fact_preserved: true; readback_verified: true};
      }, fetcher);
    },
  };
}
