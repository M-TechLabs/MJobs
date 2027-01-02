import React, { useEffect, useId, useLayoutEffect, useRef, useState } from 'react';
import { Icon } from './icons';
import { Button, EmptyState, ErrorState, StatusChip } from './ui/components';
import './review-queue.css';
import './daily-review-inbox.css';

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
  /** Optional refresh callback for recoverable conflict or stale-profile errors. */
  onRefresh?: () => void;
  /** Optional header action (e.g. refresh button) rendered alongside the heading. */
  headerAction?: React.ReactNode;
};

type DecisionError = {
  problem: string;
  recovery: string;
  refreshable: boolean;
};

type BusyAction = {
  jobId: string;
  status: DailyReviewDecision;
};

type UiState = {
  scope: number;
  busy: BusyAction | null;
  error: DecisionError | null;
  notice: string | null;
};

const COMPACT_RATIONALE_QUERY = '(max-width: 780px)';

/** Mobile keeps supporting detail on demand; desktop keeps the three evidence columns visible. */
function useCompactRationale(): boolean {
  const read = () => typeof window !== 'undefined' && typeof window.matchMedia === 'function'
    && window.matchMedia(COMPACT_RATIONALE_QUERY).matches;
  const [compact, setCompact] = useState(read);
  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return;
    const media = window.matchMedia(COMPACT_RATIONALE_QUERY);
    const update = () => setCompact(media.matches);
    update();
    if (typeof media.addEventListener === 'function') {
      media.addEventListener('change', update);
      return () => media.removeEventListener('change', update);
    }
    media.addListener?.(update);
    return () => media.removeListener?.(update);
  }, []);
  return compact;
}

const KIND_META: Record<DailyReviewItem['kind'], { label: string; variant: 'current' | 'stale' | 'degraded'; icon: 'check' | 'clock' | 'warning' }> = {
  NEW_MATCH: { label: 'New match', variant: 'current', icon: 'check' },
  MATERIAL_CHANGE: { label: 'Material change', variant: 'stale', icon: 'clock' },
  ATTENTION: { label: 'Needs attention', variant: 'degraded', icon: 'warning' },
};

function decisionErrorDetails(error: unknown): DecisionError {
  const code = error && typeof error === 'object' && 'code' in error && typeof error.code === 'string'
    ? error.code
    : undefined;
  if (code === 'DAILY_REVIEW_PROFILE_STALE') {
    return {
      problem: 'The active profile changed after this batch loaded, so the review choice was not saved.',
      recovery: 'Reload the batch to review items for the current profile version.',
      refreshable: true,
    };
  }
  if (code === 'DAILY_REVIEW_JOB_NOT_SELECTED' || code === 'DAILY_REVIEW_JOB_NOT_ELIGIBLE') {
    return {
      problem: 'This item is no longer in the current daily batch, so the review choice was not saved.',
      recovery: 'Reload the batch to view current items.',
      refreshable: true,
    };
  }
  if (code === 'DAILY_REVIEW_REQUEST_CONFLICT') {
    return {
      problem: 'This decision request conflicted with a previously saved choice.',
      recovery: 'Reload the batch to verify the saved status.',
      refreshable: true,
    };
  }
  if (code === 'REQUEST_TIMEOUT') {
    return {
      problem: 'The review choice timed out before confirmation.',
      recovery: 'Retry the action or reload the batch to confirm whether it was saved.',
      refreshable: true,
    };
  }
  return {
    problem: 'The review choice could not be saved. Try again.',
    recovery: 'Check local API connectivity and retry the action.',
    refreshable: false,
  };
}

/**
 * Decision control that never becomes natively disabled while a save is pending, so keyboard focus
 * stays on the acted control (native disabled drops focus to BODY). Blocked clicks are ignored.
 */
function DecisionButton({ variant, busy, blocked, onClick, children }: {
  variant: 'secondary' | 'quiet';
  busy: boolean;
  blocked: boolean;
  onClick: () => void;
  children: React.ReactNode;
}) {
  return <button
    type="button"
    className={`ui-button ui-button-${variant} ui-button-small`}
    aria-busy={busy || undefined}
    aria-disabled={blocked || busy || undefined}
    onClick={blocked || busy ? undefined : onClick}
  >{children}</button>;
}

function summarizeKinds(items: DailyReviewItem[]): string {
  let newMatches = 0;
  let materialChanges = 0;
  let attention = 0;
  for (const item of items) {
    if (item.kind === 'NEW_MATCH') newMatches += 1;
    else if (item.kind === 'MATERIAL_CHANGE') materialChanges += 1;
    else attention += 1;
  }
  const parts: string[] = [];
  if (newMatches > 0) parts.push(`${newMatches} new match${newMatches === 1 ? '' : 'es'}`);
  if (materialChanges > 0) parts.push(`${materialChanges} material change${materialChanges === 1 ? '' : 's'}`);
  if (attention > 0) parts.push(`${attention} needs attention`);
  return parts.join(', ');
}

function DailyReviewItemCard({ item, busy, compactRationale, onDecide }: {
  item: DailyReviewItem;
  busy: BusyAction | null;
  compactRationale: boolean;
  onDecide: (jobId: string, decision: DailyReviewDecision) => void;
}) {
  const meta = KIND_META[item.kind];
  const [rationaleOpen, setRationaleOpen] = useState(false);
  const rationaleId = useId();
  const supportingOpen = !compactRationale || rationaleOpen;
  const supportingCount = item.match_rationale.length + item.source_evidence.length + item.unknowns.length;
  return <li data-job-id={item.job_id}>
    <article className={`daily-inbox-item${supportingOpen ? '' : ' is-supporting-collapsed'}`} aria-label={`${item.title} at ${item.company}`}>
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
          <DecisionButton
            variant="secondary"
            busy={busy?.jobId === item.job_id && busy.status === 'REVIEWED'}
            blocked={busy !== null}
            onClick={() => onDecide(item.job_id, 'REVIEWED')}
          >Mark reviewed</DecisionButton>
          <DecisionButton
            variant="quiet"
            busy={busy?.jobId === item.job_id && busy.status === 'SNOOZED'}
            blocked={busy !== null}
            onClick={() => onDecide(item.job_id, 'SNOOZED')}
          >Snooze</DecisionButton>
        </div>
      </div>
      {compactRationale && <button
        type="button"
        className="daily-inbox-rationale-toggle"
        aria-expanded={supportingOpen}
        aria-controls={rationaleId}
        onClick={() => setRationaleOpen(open => !open)}
      >
        <Icon name="chevron" size={16} className="daily-inbox-rationale-icon" />
        <span>{supportingOpen ? 'Hide supporting rationale' : 'Show supporting rationale'}</span>
        <span className="daily-inbox-rationale-count num" aria-hidden="true">{supportingCount} details</span>
      </button>}
      <div id={rationaleId} className="daily-inbox-evidence" hidden={!supportingOpen}>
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
}

/** Inbox presentation only; decisions are persisted by the profile-scoped API. */
export function DailyReviewInbox({ profileId, batchProfileId, batch, snoozeUntil, onDecision, onRefresh, headerAction }: Props) {
  const scopeKey = JSON.stringify([profileId, batchProfileId, batch.profile_version, batch.day, batch.timezone]);
  const scopeRef = useRef({ key: scopeKey, generation: 0 });
  const scopeGeneration = scopeRef.current.key === scopeKey
    ? scopeRef.current.generation : scopeRef.current.generation + 1;
  const mountedRef = useRef(true);
  const headingRef = useRef<HTMLHeadingElement>(null);
  const listRef = useRef<HTMLOListElement>(null);
  /** After a saved decision removes its item, focus moves to the next item (or the heading) once the batch updates. */
  const pendingFocusRef = useRef<{ removed: string; target: string | null } | null>(null);
  const requestIdsRef = useRef(new Map<string, DailyReviewDecisionRequest>());
  const [uiState, setUiState] = useState<UiState>({
    scope: scopeGeneration, busy: null, error: null, notice: null,
  });
  useLayoutEffect(() => {
    if (scopeRef.current.key !== scopeKey) {
      scopeRef.current = { key: scopeKey, generation: scopeRef.current.generation + 1 };
      requestIdsRef.current.clear();
      setUiState({ scope: scopeRef.current.generation, busy: null, error: null, notice: null });
    }
  }, [scopeKey]);
  useLayoutEffect(() => {
    mountedRef.current = true;
    return () => { mountedRef.current = false; };
  }, []);
  useLayoutEffect(() => {
    setUiState(previous => previous.error ? { ...previous, error: null } : previous);
  }, [batch]);
  useLayoutEffect(() => {
    const pending = pendingFocusRef.current;
    if (!pending || batch.items.some(item => item.job_id === pending.removed)) return;
    pendingFocusRef.current = null;
    const next = pending.target === null ? undefined : Array.from(
      listRef.current?.querySelectorAll<HTMLElement>('li[data-job-id]') ?? [],
    ).find(element => element.dataset.jobId === pending.target);
    const nextButton = next?.querySelector<HTMLButtonElement>('button');
    (nextButton ?? headingRef.current)?.focus();
  });
  const scopeMatches = profileId.length > 0 && profileId === batchProfileId && /^[0-9a-f]{64}$/.test(batch.profile_version);
  const currentState = uiState.scope === scopeGeneration ? uiState : { scope: scopeGeneration, busy: null, error: null, notice: null };
  const itemCountLabel = batch.has_more
    ? `${batch.items.length} shown`
    : `${batch.items.length} item${batch.items.length === 1 ? '' : 's'}`;
  const kindSummary = summarizeKinds(batch.items);
  const compactRationale = useCompactRationale();

  async function decide(jobId: string, decision: DailyReviewDecision) {
    if (!scopeMatches || currentState.busy) return;
    const actionScope = scopeGeneration;
    const itemTitle = batch.items.find(item => item.job_id === jobId)?.title || 'item';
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
    pendingFocusRef.current = null;
    setUiState({ scope: actionScope, busy: { jobId, status: decision }, error: null, notice: null });
    try {
      await onDecision(profileId, jobId, request);
      if (mountedRef.current && scopeRef.current.generation === actionScope) {
        requestIdsRef.current.delete(requestKey);
        const index = batch.items.findIndex(item => item.job_id === jobId);
        const neighbour = batch.items[index + 1] ?? batch.items[index - 1];
        pendingFocusRef.current = { removed: jobId, target: neighbour?.job_id ?? null };
        const notice = decision === 'REVIEWED'
          ? `Marked ${itemTitle} as reviewed.`
          : `Snoozed ${itemTitle} until the next local review day.`;
        setUiState({ scope: actionScope, busy: null, error: null, notice });
      }
    } catch (error) {
      if (mountedRef.current && scopeRef.current.generation === actionScope) {
        setUiState({ scope: actionScope, busy: null, error: decisionErrorDetails(error), notice: null });
      }
    }
  }

  return <section className="daily-inbox-section daily-review-inbox" aria-label="Daily matched jobs inbox">
    <div className="ledger-section-heading daily-inbox-heading">
      <div>
        <h2 ref={headingRef} tabIndex={-1}>Daily matched jobs</h2>
        <p>Matches and changes from today’s local review window.</p>
      </div>
      {(scopeMatches || headerAction) && <div className="ledger-section-action">
        {scopeMatches && <span className={`tag count-badge review-queue-count num${batch.items.length > 0 ? ' is-attention' : ' is-clear'}`}>{itemCountLabel}</span>}
        {headerAction}
      </div>}
    </div>
    {!scopeMatches ? <div className="review-queue-loading" role="status">
      <p className="review-queue-loading-text">Loading daily matched jobs for the selected profile.</p>
      <div className="skeleton-rows" aria-hidden="true">
        {[0, 1, 2].map(index => <div className="skeleton-row" key={index}><i /><span><b /><b /></span><i /></div>)}
      </div>
    </div> : <>
    <div className="daily-inbox-meta">
      <div className="daily-inbox-meta-item daily-inbox-meta-window">
        <span className="daily-inbox-meta-label">Review day</span>
        <p className="num">For {batch.day} · {batch.timezone}</p>
      </div>
      <div className="daily-inbox-meta-item daily-inbox-meta-cutoff">
        <span className="daily-inbox-meta-label">Cutoff window</span>
        <p>Cutoff: <time dateTime={batch.cutoff_start}>{batch.cutoff_start}</time> to <time dateTime={batch.cutoff_end}>{batch.cutoff_end}</time></p>
      </div>
      <div className="daily-inbox-meta-item daily-inbox-meta-batch">
        <span className="daily-inbox-meta-label">Batch scope</span>
        <p className="num">Profile {profileId} · Batch version {batch.profile_version}</p>
      </div>
      {kindSummary && <div className="daily-inbox-meta-item daily-inbox-meta-mix">
        <span className="daily-inbox-meta-label">Today’s mix</span>
        <p className="num">{kindSummary}</p>
      </div>}
    </div>
    {currentState.notice && <p className="daily-inbox-feedback" role="status" aria-live="polite">{currentState.notice}</p>}
    {currentState.error && <ErrorState
      title="Decision not saved"
      problem={currentState.error.problem}
      recovery={currentState.error.recovery}
      action={currentState.error.refreshable && onRefresh
        ? <Button type="button" variant="secondary" size="small" onClick={onRefresh}>Reload batch</Button>
        : undefined}
    />}
    {batch.items.length === 0
      ? <EmptyState
          title="No daily items"
          reason="No new matched jobs or review items in this daily window."
        />
      : <ol className="daily-inbox-list" ref={listRef}>{batch.items.map(item => <DailyReviewItemCard
        key={item.job_id}
        item={item}
        busy={currentState.busy}
        compactRationale={compactRationale}
        onDecide={(jobId, decision) => void decide(jobId, decision)}
      />)}</ol>}
    <div className="daily-inbox-notes">
      {batch.has_more && <p>More items are available beyond this bounded batch.</p>}
      {batch.candidate_scan_truncated === true && <p>This inbox checked the first 500 scored jobs.</p>}
      <p className="daily-inbox-manual-only">Reviewing this inbox never submits an application.</p>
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
