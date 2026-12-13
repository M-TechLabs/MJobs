import React, { useEffect, useRef, useState } from 'react';

export type SkillGapHeatmapSkill = {
  skill_id: string;
  skill: string;
  job_count: number;
  required_job_count: number;
  preferred_job_count: number;
  nice_to_have_job_count: number;
  unknown_posting_metadata_job_count: number;
  no_approved_evidence_job_count: number;
  approved_evidence_job_count: number;
  applied_job_count: number;
  interview_job_count: number;
  no_evidence_required_job_count: number;
  no_evidence_applied_job_count: number;
  no_evidence_interview_job_count: number;
  evidence_job_count: number;
  evidence_jobs: Array<{
    job_id: string;
    title: string | null;
    company: string | null;
    posting_strengths: string[];
    profile_evidence: string[];
    user_reported_applied: boolean;
    user_reported_interview: boolean;
  }>;
};

export type SkillGapHeatmapData = {
  profile_version: string;
  jobs_examined: number;
  unknown_requirements_job_count?: number;
  skills: SkillGapHeatmapSkill[];
};

export type SkillGapLearningPlanStatus = 'loading' | 'DISABLED' | 'EMPTY' | 'READY' | 'UNAVAILABLE';

export type SkillGapLearningPlanTheme = {
  stage: 'FOUNDATIONS' | 'PRACTICE' | 'PROJECT';
  label: 'Foundations' | 'Guided practice' | 'Applied project';
  skill_ids: string[];
};

export type SkillGapLearningPlan = {
  themes: SkillGapLearningPlanTheme[];
};

export type SkillGapLearningPlanResponse = {
  learning_plan_status: SkillGapLearningPlanStatus;
  learning_plan: SkillGapLearningPlan | null;
};

export type SkillGapHeatmapProps = {
  status: 'loading' | 'error' | 'ready';
  data?: SkillGapHeatmapData;
  error?: string;
  onRetry?: () => void;
  learningPlanStatus?: SkillGapLearningPlanStatus;
  learningPlan?: SkillGapLearningPlan | null;
  onGenerateLearningPlan?: () => void;
  onRequestLearningPlan?: () => void;
  onCreateLearningPlan?: () => void;
};

export type SkillGapLearningPlanHookOptions = {
  profileId: string;
  profileVersion: string;
  fetcher?: typeof fetch;
};

export type SkillGapLearningPlanHookState = {
  status: 'idle' | 'loading' | 'READY' | 'DISABLED' | 'EMPTY' | 'UNAVAILABLE';
  plan: SkillGapLearningPlan | null;
  requestLearningPlan: () => Promise<void>;
};

function validLearningPlan(value: unknown): value is SkillGapLearningPlan {
  if (!value || typeof value !== 'object') return false;
  const themes = (value as { themes?: unknown }).themes;
  if (!Array.isArray(themes) || themes.length === 0 || themes.length > 3) return false;
  const seenStages = new Set<string>();
  const seenSkills = new Set<string>();
  for (const theme of themes) {
    if (!theme || typeof theme !== 'object') return false;
    const stage = (theme as { stage?: unknown }).stage;
    const skillIds = (theme as { skill_ids?: unknown }).skill_ids;
    if (stage !== 'FOUNDATIONS' && stage !== 'PRACTICE' && stage !== 'PROJECT') return false;
    if (!Array.isArray(skillIds) || skillIds.length === 0 || skillIds.length > 20) return false;
    if (seenStages.has(stage)) return false;
    seenStages.add(stage);
    for (const skillId of skillIds) {
      if (typeof skillId !== 'string' || !/^[A-Z0-9][A-Z0-9._:-]{0,127}$/.test(skillId)) return false;
      if (seenSkills.has(skillId)) return false;
      seenSkills.add(skillId);
    }
  }
  return true;
}

export function useSkillGapLearningPlan({
  profileId,
  profileVersion,
  fetcher = fetch,
}: SkillGapLearningPlanHookOptions): SkillGapLearningPlanHookState {
  const [status, setStatus] = useState<SkillGapLearningPlanHookState['status']>('idle');
  const [plan, setPlan] = useState<SkillGapLearningPlan | null>(null);
  const controller = useRef<AbortController | null>(null);
  const scope = useRef(`${profileId}:${profileVersion}`);
  const requestSequence = useRef(0);

  useEffect(() => {
    const nextScope = `${profileId}:${profileVersion}`;
    scope.current = nextScope;
    requestSequence.current += 1;
    controller.current?.abort();
    controller.current = null;
    setStatus('idle');
    setPlan(null);
  }, [profileId, profileVersion]);

  useEffect(() => () => {
    requestSequence.current += 1;
    controller.current?.abort();
  }, []);

  async function requestLearningPlan() {
    if (!profileId || !/^[0-9a-f]{64}$/.test(profileVersion)) {
      setStatus('UNAVAILABLE');
      setPlan(null);
      return;
    }
    const requestScope = `${profileId}:${profileVersion}`;
    const sequence = ++requestSequence.current;
    controller.current?.abort();
    const activeController = new AbortController();
    controller.current = activeController;
    setStatus('loading');
    setPlan(null);
    try {
      const response = await fetcher(
        `/profiles/${encodeURIComponent(profileId)}/skill-gap-heatmap/learning-plan`,
        {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'X-Profile-ID': profileId,
          },
          body: JSON.stringify({ profile_version: profileVersion }),
          signal: activeController.signal,
        },
      );
      if (
        sequence !== requestSequence.current
        || scope.current !== requestScope
        || activeController.signal.aborted
      ) return;
      if (!response.ok) {
        setStatus('UNAVAILABLE');
        return;
      }
      const payload = await response.json() as Partial<SkillGapLearningPlanResponse>;
      if (
        sequence !== requestSequence.current
        || scope.current !== requestScope
        || activeController.signal.aborted
      ) return;
      const returnedStatus = payload.learning_plan_status;
      if (returnedStatus === 'DISABLED' || returnedStatus === 'EMPTY' || returnedStatus === 'UNAVAILABLE') {
        setStatus(returnedStatus);
        setPlan(null);
        return;
      }
      if (returnedStatus === 'READY' && validLearningPlan(payload.learning_plan)) {
        setStatus('READY');
        setPlan(payload.learning_plan);
        return;
      }
      setStatus('UNAVAILABLE');
      setPlan(null);
    } catch {
      if (
        sequence === requestSequence.current
        && scope.current === requestScope
        && !activeController.signal.aborted
      ) {
        setStatus('UNAVAILABLE');
        setPlan(null);
      }
    } finally {
      if (controller.current === activeController) controller.current = null;
    }
  }

  return { status, plan, requestLearningPlan };
}

function count(value: number) {
  return Number.isFinite(value) && value >= 0 ? Math.trunc(value) : 0;
}

function boundedCount(value: number, maximum: number) {
  return Math.min(count(value), count(maximum));
}

function jobs(value: number) {
  const safeCount = count(value);
  return `${safeCount} ${safeCount === 1 ? 'job' : 'jobs'}`;
}

function UnknownRequirementsNotice({ count: value, maximum }: { count?: number; maximum: number }) {
  const safeCount = boundedCount(value ?? 0, maximum);
  return safeCount > 0
    ? <p className="muted">Requirements metadata is missing or unclassifiable for {jobs(safeCount)}. Explicitly empty requirement lists are not counted.</p>
    : null;
}

function HeatmapSignal({ label, value, total }: { label: string; value: number; total: number }) {
  const safeTotal = count(total);
  const safeValue = boundedCount(value, safeTotal);

  return <div className="skill-gap-signal">
    <span>{label}</span>
    <meter min={0} max={safeTotal} value={safeValue}
      aria-label={`${label}: ${safeValue} of ${safeTotal} scored jobs`} />
    <output>{safeValue} / {safeTotal}</output>
  </div>;
}

export function SkillGapHeatmap({
  status,
  data,
  error,
  onRetry,
  learningPlanStatus,
  learningPlan,
  onGenerateLearningPlan,
  onRequestLearningPlan,
  onCreateLearningPlan,
}: SkillGapHeatmapProps) {
  const generateLearningPlan = onGenerateLearningPlan || onRequestLearningPlan || onCreateLearningPlan;
  if (status === 'loading') {
    return <section className="panel" aria-labelledby="skill-gap-title" aria-busy="true">
      <h2 id="skill-gap-title">Skill gap heatmap</h2>
      <p role="status">Loading skill gap heatmap…</p>
    </section>;
  }

  if (status === 'error') {
    return <section className="panel" aria-labelledby="skill-gap-title">
      <h2 id="skill-gap-title">Skill gap heatmap</h2>
      <div className="alert" role="alert">
        <p>{error || 'The skill gap heatmap could not be loaded.'}</p>
        {onRetry && <button type="button" onClick={onRetry}>Retry</button>}
      </div>
    </section>;
  }

  if (!data || count(data.jobs_examined) === 0) {
    return <section className="panel" aria-labelledby="skill-gap-title">
      <h2 id="skill-gap-title">Skill gap heatmap</h2>
      <p>No scored jobs to summarize.</p>
      {data && <UnknownRequirementsNotice count={data.unknown_requirements_job_count} maximum={data.jobs_examined} />}
      <p className="muted">The heatmap uses scored jobs for the selected profile and remains available without AI.</p>
    </section>;
  }

  if (data.skills.length === 0) {
    return <section className="panel" aria-labelledby="skill-gap-title">
      <h2 id="skill-gap-title">Skill gap heatmap</h2>
      <p>No recurring skill requirements found.</p>
      <UnknownRequirementsNotice count={data.unknown_requirements_job_count} maximum={data.jobs_examined} />
      <p className="muted">{count(data.jobs_examined)} scored jobs examined. The heatmap uses deterministic job and profile evidence and remains available without AI.</p>
    </section>;
  }

  const knownPlanSkillIds = new Set(data.skills.map(skill => skill.skill_id));
  const planSkillLabels = new Map(data.skills.map(skill => [skill.skill_id, skill.skill]));
  const seenPlanSkillIds = new Set<string>();

  return <section className="panel" aria-labelledby="skill-gap-title">
    <h2 id="skill-gap-title">Skill gap heatmap</h2>
    <p>{count(data.jobs_examined)} scored jobs examined. Priority order: interview-reported gaps, applied-reported gaps, required-gap frequency, then total gap frequency. Ties use the stable skill identifier.</p>
    <UnknownRequirementsNotice count={data.unknown_requirements_job_count} maximum={data.jobs_examined} />
    <p className="muted">Heatmap bars show raw distinct-job counts on a shared scored-job scale. The signals remain separate rather than being combined into a score.</p>

    <div className="notice" aria-label="How to read this heatmap">
      <strong>How to read this heatmap</strong>
      <p>“No approved profile evidence” means MJobs did not find approved evidence for that skill in your profile. It does not confirm that you lack the skill.</p>
      <p>Unknown posting skill data is shown separately and is not counted as a profile evidence gap. This deterministic heatmap works when AI is disabled or unavailable.</p>
    </div>

    {generateLearningPlan && <section aria-label="AI learning plan" className="notice">
      <h3>Optional learning plan</h3>
      <p>Use the selected profile’s existing heatmap gaps to group an advisory learning plan. This is not a capability judgment.</p>
      <button type="button" onClick={generateLearningPlan} disabled={learningPlanStatus === 'loading'}>
        {learningPlanStatus === 'loading' ? 'Generating learning plan…' : 'Generate learning plan'}
      </button>
      {learningPlanStatus === 'loading' && <p role="status">Generating learning plan…</p>}
      {learningPlanStatus === 'DISABLED' && <p role="status">AI learning plan is disabled. The skill-gap heatmap remains available.</p>}
      {learningPlanStatus === 'EMPTY' && <p role="status">No learning plan items are available from this heatmap.</p>}
      {learningPlanStatus === 'UNAVAILABLE' && <p role="status">Learning plan unavailable. The skill-gap heatmap remains available.</p>}
      {learningPlanStatus === 'READY' && learningPlan && <div aria-live="polite">
        {learningPlan.themes.map(theme => {
          const skillIds = theme.skill_ids.filter(skillId => {
            if (!knownPlanSkillIds.has(skillId) || seenPlanSkillIds.has(skillId)) return false;
            seenPlanSkillIds.add(skillId);
            return true;
          });
          if (skillIds.length === 0) return null;
          return <article className="fact" key={theme.stage}>
            <h4>{theme.stage === 'FOUNDATIONS' ? 'Foundations' : theme.stage === 'PRACTICE' ? 'Guided practice' : 'Applied project'}</h4>
            <ul aria-label={`${theme.label} learning skills`}>
              {skillIds.map(skillId => <li key={skillId}>{planSkillLabels.get(skillId) || skillId}</li>)}
            </ul>
          </article>;
        })}
      </div>}
    </section>}

    <h3>Skills without approved profile evidence</h3>
    <p className="muted">These counts describe scored-job mentions and approved profile evidence, not a definitive judgment about your abilities.</p>

    <div className="skill-gap-list" aria-label="Skill gap results">
      {data.skills.map(item => <article className="fact" key={item.skill_id}>
        <h3>{item.skill}</h3>
        <p>{count(item.no_approved_evidence_job_count)} of {jobs(item.job_count)} have no approved profile evidence for this skill.</p>
        <p>No approved evidence in {jobs(item.no_evidence_applied_job_count)} with a user-reported application and {jobs(item.no_evidence_interview_job_count)} with a user-reported interview.</p>
        <div className="skill-gap-signals" role="group" aria-label={`${item.skill} heatmap signals`}>
          <HeatmapSignal label="Evidence-gap frequency" value={item.no_approved_evidence_job_count} total={data.jobs_examined} />
          <HeatmapSignal label="Application-reported gaps" value={item.no_evidence_applied_job_count} total={data.jobs_examined} />
          <HeatmapSignal label="Interview-reported gaps" value={item.no_evidence_interview_job_count} total={data.jobs_examined} />
        </div>
        {item.evidence_job_count > 0 && <details>
          <summary>{count(item.evidence_jobs.length) === count(item.evidence_job_count)
            ? `View ${jobs(item.evidence_job_count)} behind this skill`
            : `View ${count(item.evidence_jobs.length)} of ${jobs(item.evidence_job_count)} behind this skill`}</summary>
          <ul aria-label={`${item.skill} scored job evidence`}>
            {item.evidence_jobs.map(job => {
              const strengths = job.posting_strengths.map(value => {
                if (value === 'REQUIRED') return 'Required';
                if (value === 'PREFERRED') return 'Preferred';
                if (value === 'NICE_TO_HAVE') return 'Nice to have';
                return 'Posting requirement strength unknown';
              });
              const evidence = job.profile_evidence.map(value => {
                if (value === 'APPROVED') return 'approved profile evidence';
                if (value === 'NO_APPROVED_EVIDENCE') return 'no approved profile evidence';
                return 'profile evidence unknown';
              });
              return <li key={job.job_id}>
                <strong>{job.title || 'Untitled job'}</strong>
                <span> — {job.company || 'Employer unknown'}</span>
                <p>{[...strengths, ...evidence].join('; ')}</p>
                {job.user_reported_applied && <p>Application reported by you</p>}
                {job.user_reported_interview && <p>Interview reported by you</p>}
              </li>;
            })}
          </ul>
          {item.evidence_jobs.length < item.evidence_job_count && <p className="muted">
            Showing the ten most relevant scored jobs. Aggregate counts above use every current scored job.
          </p>}
        </details>}
        <dl>
          <div>
            <dt>Required mentions without approved evidence</dt>
            <dd>{jobs(item.no_evidence_required_job_count)}</dd>
          </div>
          <div>
            <dt>Required mentions</dt>
            <dd>{jobs(item.required_job_count)}</dd>
          </div>
          <div>
            <dt>Preferred mentions</dt>
            <dd>{jobs(item.preferred_job_count)}</dd>
          </div>
          <div>
            <dt>Nice-to-have mentions</dt>
            <dd>{jobs(item.nice_to_have_job_count)}</dd>
          </div>
          <div>
            <dt>Posting skill data unavailable</dt>
            <dd>{count(item.unknown_posting_metadata_job_count)} of {jobs(item.job_count)} have unknown posting skill metadata for this skill.</dd>
          </div>
          <div>
            <dt>Approved profile evidence found</dt>
            <dd>{jobs(item.approved_evidence_job_count)}</dd>
          </div>
          <div>
            <dt>Applications (reported by you)</dt>
            <dd>{jobs(item.applied_job_count)}</dd>
          </div>
          <div>
            <dt>Interviews (reported by you)</dt>
            <dd>{jobs(item.interview_job_count)}</dd>
          </div>
        </dl>
      </article>)}
    </div>
    <p className="muted">This activity is based on statuses you reported; it does not verify employer receipt or interview attendance.</p>
  </section>;
}
