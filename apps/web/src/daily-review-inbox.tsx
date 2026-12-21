import React, { useLayoutEffect, useRef, useState } from 'react';
import { Button, EmptyState, ErrorState, StatusChip } from './ui/components';
import './review-queue.css';

export type DailyReviewItem = {
  job_id: string;
  kind: 'NEW_MATCH' | 'MATERIAL_CHANGE' | 'ATTENTION';
  event_at: string;
  title: string;
  company: string;
  match_rationale: string[];
  source_evidence: { source: string; url?: string | null; posted_at?: string | null }[];
  unknowns: string[];
};

export type DailyReviewBatch = {
  profile_version: string;
  day: string;
  timezone: string;
  candidate_scan_truncated?: boolean;
  cutoff_start: string;
  cutoff_end: string;
  items: DailyReviewItem[];
  has_more: boolean;
};

export type DailyReviewDecision = 'REVIEWED' | 'SNOOZED';

export type DailyReviewDecisionRequest = {
  status: DailyReviewDecision;
  request_id: string;
  expected_profile_version: string;
  day: string;
  timezone: string;
  snooze_until?: string;
};

type Props = {
  /** Selected profile and profile that owned the request which returned batch. */
  profileId: string;
  batchProfileId: string;
  batch: DailyReviewBatch;
  /** Next daily boundary, calculated by the caller for this profile/timezone. */
  snoozeUntil: string | (() => string);
  onDecision: (profileId: string, jobId: string, request: DailyReviewDecisionRequest) => Promise<void>;
  /** Optional header action (e.g. refresh button) rendered alongside the heading. */
  headerAction?: React.ReactNode;
};

const KIND_META: Record<DailyReviewItem['kind'], { label: string; variant: 'current' | 'stale' | 'degraded'; icon: 'check' | 'clock' | 'warning' }> = {
  NEW_MATCH: { label: 'New match', variant: 'current', icon: 'check' },
  MATERIAL_CHANGE: { label: 'Material change', variant: 'stale', icon: 'clock' },
  ATTENTION: { label: 'Needs attention', variant: 'degraded', icon: 'warning' },
};

/** Inbox presentation only; decisions are persisted by the profile-scoped API. */
export function DailyReviewInbox({ profileId, batchProfileId, batch, snoozeUntil, onDecision, headerAction }: Props) {
  const scopeKey = JSON.stringify([profileId, batchProfileId, batch.profile_version, batch.day, batch.timezone]);
  const scopeRef = useRef({ key: scopeKey, generation: 0 });
  const scopeGeneration = scopeRef.current.key === scopeKey
    ? scopeRef.current.generation : scopeRef.current.generation + 1;
  const mountedRef = useRef(true);
  const requestIdsRef = useRef(new Map<string, DailyReviewDecisionRequest>());
  const [uiState, setUiState] = useState<{ scope: number; busy: string | null; error: string | null }>({
    scope: scopeGeneration, busy: null, error: null,
  });
  useLayoutEffect(() => {
    if (scopeRef.current.key !== scopeKey) {
      scopeRef.current = { key: scopeKey, generation: scopeRef.current.generation + 1 };
      requestIdsRef.current.clear();
      setUiState({ scope: scopeRef.current.generation, busy: null, error: null });
    }
  }, [scopeKey]);
  useLayoutEffect(() => {
    mountedRef.current = true;
    return () => { mountedRef.current = false; };
  }, []);
  const scopeMatches = profileId.length > 0 && profileId === batchProfileId && /^[0-9a-f]{64}$/.test(batch.profile_version);
  const currentState = uiState.scope === scopeGeneration ? uiState : { scope: scopeGeneration, busy: null, error: null };

  async function decide(jobId: string, decision: DailyReviewDecision) {
    if (!scopeMatches || currentState.busy) return;
    const actionScope = scopeGeneration;
    const requestKey = `${scopeKey}\u0000${jobId}\u0000${decision}`;
    const request: DailyReviewDecisionRequest = requestIdsRef.current.get(requestKey) ?? {
      status: decision,
      request_id: crypto.randomUUID(),
      expected_profile_version: batch.profile_version,
      day: batch.day,
      timezone: batch.timezone,
      ...(decision === 'SNOOZED' ? { snooze_until: typeof snoozeUntil === 'function' ? snoozeUntil() : snoozeUntil } : {}),
    };
    requestIdsRef.current.set(requestKey, request);
    setUiState({ scope: actionScope, busy: jobId, error: null });
    try {
      await onDecision(profileId, jobId, request);
      if (mountedRef.current && scopeRef.current.generation === actionScope) {
        requestIdsRef.current.delete(requestKey);
        setUiState({ scope: actionScope, busy: null, error: null });
      }
    } catch {
      if (mountedRef.current && scopeRef.current.generation === actionScope) {
        setUiState({ scope: actionScope, busy: null, error: 'The review choice could not be saved. Try again.' });
      }
    }
  }

  return <section className="daily-inbox-section" aria-label="Daily matched jobs inbox">
    <div className="ledger-section-heading">
      <div>
        <h2>Daily matched jobs</h2>
        <p>Matches and changes from today’s local review window.</p>
      </div>
      {headerAction && <div className="ledger-section-action">{headerAction}</div>}
    </div>
    {!scopeMatches ? <div className="review-queue-loading" role="status">
      <p className="review-queue-loading-text">Loading daily matched jobs for the selected profile.</p>
      <div className="skeleton-rows" aria-hidden="true">
        {[0, 1, 2].map(index => <div className="skeleton-row" key={index}><i /><span><b /><b /></span><i /></div>)}
      </div>
    </div> : <>
    <div className="daily-inbox-meta">
      <p className="num">For {batch.day} · {batch.timezone}</p>
      <p>Cutoff: <time dateTime={batch.cutoff_start}>{batch.cutoff_start}</time> to <time dateTime={batch.cutoff_end}>{batch.cutoff_end}</time></p>
      <p className="num">Profile {profileId} · Batch version {batch.profile_version}</p>
    </div>
    {currentState.error && <ErrorState
      title="Decision not saved"
      problem={currentState.error}
      recovery="Check local API connectivity and retry the action."
    />}
    {batch.items.length === 0
      ? <EmptyState
          title="No daily items"
          reason="No new matched jobs or review items in this daily window."
        />
      : <ol className="daily-inbox-list">{batch.items.map(item => {
        const meta = KIND_META[item.kind];
        return <li key={item.job_id}>
          <article className="daily-inbox-item" aria-label={`${item.title} at ${item.company}`}>
            <div className="daily-inbox-item-head">
              <div className="daily-inbox-item-title">
                <p className="daily-inbox-item-meta">
                  <StatusChip variant={meta.variant} icon={meta.icon}><strong>{meta.label}</strong></StatusChip>
                  <time dateTime={item.event_at}>{item.event_at}</time>
                </p>
                <h3>{item.title}</h3>
                <p className="daily-inbox-company">{item.company}</p>
              </div>
              <div className="daily-inbox-actions">
                <Button
                  type="button"
                  variant="secondary"
                  size="small"
                  disabled={currentState.busy !== null}
                  onClick={() => void decide(item.job_id, 'REVIEWED')}
                >Mark reviewed</Button>
                <Button
                  type="button"
                  variant="quiet"
                  size="small"
                  disabled={currentState.busy !== null}
                  onClick={() => void decide(item.job_id, 'SNOOZED')}
                >Snooze</Button>
              </div>
            </div>
            <div className="daily-inbox-evidence">
              <div className="daily-inbox-evidence-col">
                <h4>Why it matched</h4>
                {item.match_rationale.length ? <ul>{item.match_rationale.map((reason, index) => <li key={index}>{reason}</li>)}</ul> : <p>Match rationale unavailable.</p>}
              </div>
              <div className="daily-inbox-evidence-col">
                <h4>Source and date evidence</h4>
                {item.source_evidence.length ? <ul>{item.source_evidence.map((source, index) => <li key={`${source.source}-${index}`}>
                  {safeSourceHref(source.url) ? <a href={safeSourceHref(source.url)!} target="_blank" rel="noopener noreferrer">{source.source}</a> : source.source}
                  {source.posted_at ? ` · posted ${source.posted_at}` : ''}
                </li>)}</ul> : <p>Source evidence unavailable.</p>}
              </div>
              <div className="daily-inbox-evidence-col">
                <h4>Unknowns</h4>
                {item.unknowns.length ? <ul>{item.unknowns.map((unknown, index) => <li key={index}>{unknown}</li>)}</ul> : <p>No additional unknowns recorded.</p>}
              </div>
            </div>
          </article>
        </li>;
      })}</ol>}
    <div className="daily-inbox-notes">
      {batch.has_more && <p>More items are available beyond this bounded batch.</p>}
      {batch.candidate_scan_truncated === true && <p>This inbox checked the first 500 scored jobs.</p>}
      <p>Reviewing this inbox never submits an application.</p>
    </div>
    </>}
  </section>;
}

function safeSourceHref(value: string | null | undefined): string | null {
  if (typeof value !== 'string' || value.length > 2048) return null;
  try {
    const parsed = new URL(value);
    if ((parsed.protocol !== 'https:' && parsed.protocol !== 'http:') || !parsed.hostname ||
        parsed.username || parsed.password) return null;
    return parsed.href;
  } catch {
    return null;
  }
}
