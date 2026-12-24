import React, { useEffect, useState } from 'react';
import { api } from './api';

type EvidenceQuote = {
  text: string;
  evidence_ref: string;
  attribution: 'SOURCE_FACT' | 'INFERENCE' | 'UNKNOWN';
  strength?: string;
  strength_attribution?: string;
};
type MatchFactor = {
  dimension: string;
  state: string;
  reason?: string;
  inference?: string;
  profile_fact_ref?: string;
  attribution?: string;
};
type SummaryHighlight = {
  section: string;
  text: string;
  evidence_ref: string;
  attribution: string;
  section_attribution?: string;
};
// Backend section values are lowercase: requirement, responsibility, risk.
type SkillRow = {
  skill: string;
  strength?: string;
  job_evidence_ref: string;
  status: string;
  profile_evidence_refs?: string[];
  decision_effect?: string;
  attribution?: string;
  strength_attribution?: string;
};
type DecisionSupport = {
  state: string;
  limitations?: string[];
  fit?: SkillRow[];
  gaps?: SkillRow[];
  unassessed_requirements?: EvidenceQuote[];
  risks?: { text?: string; code: string; evidence_refs: string[]; attribution: string }[];
  next_actions?: { code: string; action: string; evidence_refs: string[] }[];
};

function humanize(code: string): string {
  return code.replaceAll('_', ' ').toLowerCase();
}

function effectLabel(effect: string): string {
  const labels: Record<string, string> = {
    SUPPORTS_PURSUE: 'supports pursuing',
    SUPPORTS_SKIP: 'supports skipping',
    NEEDS_REVIEW: 'needs review',
    NEUTRAL: 'neutral',
  };
  return labels[effect] ?? humanize(effect);
}

function limitationLabel(code: string): string {
  const labels: Record<string, string> = {
    STRUCTURED_REQUIREMENTS_MISSING: 'The posting has no structured skill list.',
    APPROVED_PROFILE_FACTS_MISSING: 'No approved profile facts are available to compare.',
  };
  return labels[code] ?? `Limitation: ${humanize(code)}.`;
}

function summaryMethodLabel(method: string): string {
  if (method === 'AI_SELECTED_QUOTES') return 'AI-selected quotes from the saved description';
  if (method === 'DETERMINISTIC_EXTRACTIVE') return 'rule-based extract of the saved description';
  return humanize(method);
}

function summaryOmittedCount(summary: { omitted?: Record<string, number> }): number {
  return Object.values(summary.omitted ?? {}).reduce((total, count) => total + count, 0);
}
export type JobDecisionBriefData = {
  schema_version: number;
  scope: { job_id: string; profile_id: string; profile_version: string; source_version: string };
  title: string;
  responsibilities: EvidenceQuote[];
  requirements: EvidenceQuote[];
  risks: EvidenceQuote[];
  compensation: {
    state: 'KNOWN' | 'UNKNOWN' | 'CONFLICT';
    minimum?: number;
    maximum?: number;
    currency?: string;
    period?: string;
    sources?: { source: string }[];
  };
  match_rationale: { state: string; factors: MatchFactor[] };
  summary?: {
    method: string;
    state: string;
    reason?: string | null;
    highlights: SummaryHighlight[];
    omitted?: Record<string, number>;
    unclassified_statements?: number;
  };
  decision_support?: DecisionSupport;
  unknowns: string[];
};

export function JobDecisionBrief({
  profileId,
  jobId,
  load = api,
}: {
  profileId: string;
  jobId: string;
  load?: (path: string) => Promise<JobDecisionBriefData>;
}) {
  const [brief, setBrief] = useState<JobDecisionBriefData | null>(null);
  const [status, setStatus] = useState<'loading' | 'ready' | 'error'>('loading');
  const [revision, setRevision] = useState(0);

  useEffect(() => {
    let active = true;
    setStatus('loading');
    setBrief(null);
    void load(
      `/profiles/${encodeURIComponent(profileId)}/jobs/${encodeURIComponent(jobId)}/decision-brief`,
    )
      .then((value) => {
        if (active) {
          setBrief(value);
          setStatus('ready');
        }
      })
      .catch(() => {
        if (active) setStatus('error');
      });
    return () => {
      active = false;
    };
  }, [profileId, jobId, load, revision]);

  const retry = () => setRevision((value) => value + 1);
  return (
    <section
      className="job-detail-section job-decision-brief"
      aria-label="Job decision brief"
      aria-busy={status === 'loading'}
    >
      <h3>Decision brief</h3>
      {status === 'loading' ? (
        <p role="status">Loading the saved job and profile evidence…</p>
      ) : status === 'error' || !brief ? (
        <div>
          <p role="alert">
            The decision brief could not be loaded. Check this job’s saved source and profile, then
            try again.
          </p>
          <button type="button" className="quiet" onClick={retry}>
            Try again
          </button>
        </div>
      ) : (
        <>
          <p className="muted">
            Evidence for {brief.title}. Job facts cite saved source fields; match rationale is an
            inference from approved profile facts.
          </p>
          <p className="job-decision-brief-version">
            Source version {brief.scope.source_version.slice(0, 12)} · Profile version{' '}
            {brief.scope.profile_version.slice(0, 12)}
          </p>
          <section className="job-detail-subgroup" aria-label="Responsibilities">
            <h4>Responsibilities</h4>
            {brief.responsibilities.length ? (
              <ul>
                {brief.responsibilities.map((row, index) => (
                  <li key={`${row.evidence_ref}-${index}`}>
                    {row.text} <small className="muted">Source: {row.evidence_ref}</small>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="muted">
                No responsibilities could be verified from the saved description.
              </p>
            )}
          </section>
          <section className="job-detail-subgroup" aria-label="Requirements">
            <h4>Requirements</h4>
            {brief.requirements.length ? (
              <ul>
                {brief.requirements.map((row, index) => (
                  <li key={`${row.evidence_ref}-${index}`}>
                    {row.text}
                    {row.strength
                      ? ` — ${row.strength.toLowerCase().replaceAll('_', ' ')}${
                          row.strength_attribution === 'INFERENCE' ? ' (inferred from wording)' : ''
                        }`
                      : ''}{' '}
                    <small className="muted">Source: {row.evidence_ref}</small>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="muted">No requirements could be verified from the saved description.</p>
            )}
          </section>
          <section className="job-detail-subgroup" aria-label="Compensation">
            <h4>Compensation</h4>
            {brief.compensation.state === 'KNOWN' ? (
              <p>
                {brief.compensation.minimum != null && brief.compensation.maximum != null
                  ? `${brief.compensation.minimum.toLocaleString()}–${brief.compensation.maximum.toLocaleString()}`
                  : (
                      brief.compensation.minimum ?? brief.compensation.maximum
                    )?.toLocaleString()}{' '}
                {brief.compensation.currency} per {brief.compensation.period?.toLowerCase()}
              </p>
            ) : (
              <p className="muted">
                {brief.compensation.state === 'CONFLICT'
                  ? 'Saved sources disagree about compensation; no single range is selected.'
                  : 'Compensation is not stated in the saved sources.'}
              </p>
            )}
          </section>
          <section className="job-detail-subgroup" aria-label="Risks">
            <h4>Risks</h4>
            {brief.risks.length ? (
              <ul>
                {brief.risks.map((row, index) => (
                  <li key={`${row.evidence_ref}-${index}`}>
                    {row.text} <small className="muted">Source: {row.evidence_ref}</small>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="muted">No risks were verified from the saved sources.</p>
            )}
          </section>
          <section className="job-detail-subgroup" aria-label="Match rationale">
            <h4>Match rationale</h4>
            {brief.match_rationale.factors.length ? (
              <ul>
                {brief.match_rationale.factors.map((factor, index) => (
                  <li key={`${factor.dimension}-${index}`}>
                    <strong>{factor.dimension.replaceAll('_', ' ')}</strong>:{' '}
                    {factor.inference ||
                      factor.reason ||
                      factor.state.replaceAll('_', ' ').toLowerCase()}
                    {factor.profile_fact_ref && (
                      <>
                        {' '}
                        <small className="muted">Profile evidence: {factor.profile_fact_ref}</small>
                      </>
                    )}
                  </li>
                ))}
              </ul>
            ) : (
              <p className="muted">
                Match rationale is unknown because no current source-bound scoring evidence is
                available.
              </p>
            )}
          </section>
          {brief.summary && (
            <section className="job-detail-subgroup" aria-label="Description summary">
              <h4>Description summary</h4>
              <p className="muted">
                Method: {summaryMethodLabel(brief.summary.method)}. Quotes are copied from the saved
                description.
              </p>
              {brief.summary.highlights.length ? (
                <ul>
                  {brief.summary.highlights.map((row, index) => (
                    <li key={`${row.evidence_ref}-${index}`}>
                      <strong>{row.section.replaceAll('_', ' ').toLowerCase()}</strong>: {row.text}{' '}
                      <small className="muted">
                        Source: {row.evidence_ref}
                        {row.section_attribution === 'INFERENCE' ? ' · section label is an inference' : ''}
                      </small>
                    </li>
                  ))}
                </ul>
              ) : (
                <p className="muted">
                  No summary highlights could be verified from the saved description
                  {brief.summary.reason ? ` (${humanize(brief.summary.reason)})` : ''}.
                </p>
              )}
              {summaryOmittedCount(brief.summary) > 0 && (
                <p className="muted">
                  {summaryOmittedCount(brief.summary)} statement(s) are not shown because they are
                  longer than the display limit or exceed the per-section cap.
                </p>
              )}
              {(brief.summary.unclassified_statements ?? 0) > 0 && (
                <p className="muted">
                  {brief.summary.unclassified_statements} statement(s) did not match a section and
                  are not shown.
                </p>
              )}
            </section>
          )}
          {brief.decision_support && (
            <section className="job-detail-subgroup" aria-label="Fit and gaps">
              <h4>Fit and gaps</h4>
              {brief.decision_support.state === 'INSUFFICIENT_EVIDENCE' && (
                <p className="muted">Fit cannot be assessed from the saved sources.</p>
              )}
              {(brief.decision_support.limitations ?? []).length > 0 && (
                <ul aria-label="Assessment limitations">
                  {(brief.decision_support.limitations ?? []).map((code) => (
                    <li key={code} className="muted">
                      {limitationLabel(code)}
                    </li>
                  ))}
                </ul>
              )}
              {(brief.decision_support.fit ?? []).length > 0 && (
                <>
                  <p>Evidenced in approved profile facts (an inference from matching facts):</p>
                  <ul>
                    {(brief.decision_support.fit ?? []).map((row, index) => (
                      <li key={`fit-${row.job_evidence_ref}-${index}`}>
                        {row.skill} <small className="muted">Job source: {row.job_evidence_ref}</small>
                        {(row.profile_evidence_refs ?? []).length > 0 && (
                          <>
                            {' '}
                            <small className="muted">
                              Profile evidence: {row.profile_evidence_refs?.join(', ')}
                            </small>
                          </>
                        )}
                        {row.decision_effect && (
                          <>
                            {' '}
                            <small className="muted">Effect: {effectLabel(row.decision_effect)}</small>
                          </>
                        )}
                      </li>
                    ))}
                  </ul>
                </>
              )}
              {(brief.decision_support.gaps ?? []).some(
                (row) => row.status === 'NOT_EVIDENCED_IN_APPROVED_PROFILE',
              ) && (
                <>
                  <p>Not evidenced in approved profile facts (this is not a judgement that you lack the skill):</p>
                  <ul>
                    {(brief.decision_support.gaps ?? [])
                      .filter((row) => row.status === 'NOT_EVIDENCED_IN_APPROVED_PROFILE')
                      .map((row, index) => (
                        <li key={`gap-${row.job_evidence_ref}-${index}`}>
                          {row.skill} <small className="muted">Job source: {row.job_evidence_ref}</small>
                          {row.decision_effect && (
                            <>
                              {' '}
                              <small className="muted">Effect: {effectLabel(row.decision_effect)}</small>
                            </>
                          )}
                        </li>
                      ))}
                  </ul>
                </>
              )}
              {(brief.decision_support.gaps ?? []).some(
                (row) => row.status === 'CONFLICTING_PROFILE_EVIDENCE',
              ) && (
                <>
                  <p>Conflicting approved profile facts (review these before deciding; no skill is assumed):</p>
                  <ul>
                    {(brief.decision_support.gaps ?? [])
                      .filter((row) => row.status === 'CONFLICTING_PROFILE_EVIDENCE')
                      .map((row, index) => (
                        <li key={`conflict-${row.job_evidence_ref}-${index}`}>
                          {row.skill} <small className="muted">Job source: {row.job_evidence_ref}</small>
                          {(row.profile_evidence_refs ?? []).length > 0 && (
                            <>
                              {' '}
                              <small className="muted">
                                Profile evidence: {row.profile_evidence_refs?.join(', ')}
                              </small>
                            </>
                          )}
                          {row.decision_effect && (
                            <>
                              {' '}
                              <small className="muted">Effect: {effectLabel(row.decision_effect)}</small>
                            </>
                          )}
                        </li>
                      ))}
                  </ul>
                </>
              )}
              {(brief.decision_support.unassessed_requirements ?? []).length > 0 && (
                <>
                  <h4>Free-text requirements not assessed automatically</h4>
                  <ul>
                    {(brief.decision_support.unassessed_requirements ?? []).map((row, index) => (
                      <li key={`unassessed-${row.evidence_ref}-${index}`}>
                        {row.text} <small className="muted">Source: {row.evidence_ref}</small>
                      </li>
                    ))}
                  </ul>
                </>
              )}
              {(brief.decision_support.risks ?? []).length > 0 && (
                <>
                  <h4>Flagged conditions</h4>
                  <ul>
                    {(brief.decision_support.risks ?? []).map((row, index) => (
                      <li key={`flag-${row.code}-${index}`}>
                        {row.text ?? humanize(row.code)}
                        {row.attribution === 'INFERENCE' ? ' (inferred)' : ''}
                        {row.evidence_refs.length > 0 && (
                          <>
                            {' '}
                            <small className="muted">Source: {row.evidence_refs.join(', ')}</small>
                          </>
                        )}
                      </li>
                    ))}
                  </ul>
                </>
              )}
              {(brief.decision_support.next_actions ?? []).length > 0 && (
                <>
                  <h4>Next actions</h4>
                  <ul>
                    {(brief.decision_support.next_actions ?? []).map((row, index) => (
                      <li key={`action-${row.code}-${index}`}>
                        {row.action}
                        {row.evidence_refs.length > 0 && (
                          <>
                            {' '}
                            <small className="muted">Evidence: {row.evidence_refs.join(', ')}</small>
                          </>
                        )}
                      </li>
                    ))}
                  </ul>
                </>
              )}
            </section>
          )}
          {brief.unknowns.length > 0 && (
            <section className="job-detail-subgroup" aria-label="Unknowns">
              <h4>Unknowns</h4>
              <ul>
                {brief.unknowns.map((item) => (
                  <li key={item}>{item.toLowerCase().replaceAll('_', ' ')}</li>
                ))}
              </ul>
            </section>
          )}
        </>
      )}
    </section>
  );
}
