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
                      ? ` — ${row.strength.toLowerCase().replaceAll('_', ' ')}`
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
