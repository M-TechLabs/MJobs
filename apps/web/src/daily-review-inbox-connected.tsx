import React, { useCallback, useEffect, useRef, useState } from 'react';
import { api } from './api';
import {
  DailyReviewInbox,
  type DailyReviewBatch,
  type DailyReviewDecisionRequest,
} from './daily-review-inbox';
import { Button, EmptyState, ErrorState } from './ui/components';
import './review-queue.css';

type Request = (path: string, init?: RequestInit) => Promise<unknown>;

type DecisionErrorDetails = {
  problem: string;
  recovery: string;
  refreshable: boolean;
};

type PreservedDecisionError = {
  scope: string;
  generation: number;
  jobId: string;
  itemTitle: string;
  itemCompany: string;
  expectedProfileVersion: string;
  request: DailyReviewDecisionRequest;
  code: string | undefined;
  details: DecisionErrorDetails;
  /** True once a newer same-version batch ref replaced the child's internal alert. */
  supersededByBatch: boolean;
};

function timeoutContext(error: PreservedDecisionError): string {
  const action = error.request.status === 'REVIEWED' ? 'Mark reviewed' : 'Snooze';
  return `${action}: ${error.itemTitle} at ${error.itemCompany} (${error.jobId})`;
}

type LoadedBatch = { scope: string; batch: DailyReviewBatch };
type ViewState = {
  scope: string;
  generation: number;
  batch: DailyReviewBatch | null;
  loading: boolean;
  error: string | null;
  decisionError: PreservedDecisionError | null;
};

function decisionErrorCode(error: unknown): string | undefined {
  return error && typeof error === 'object' && 'code' in error && typeof error.code === 'string'
    ? error.code
    : undefined;
}

function isUncertain(code: string | undefined): boolean {
  return code === 'REQUEST_TIMEOUT' || code === 'DAILY_REVIEW_UNCONFIRMED';
}

/** Mirrors DailyReviewInbox recovery copy so errors survive same-version refreshes without touching held UI. */
function decisionErrorDetails(error: unknown): DecisionErrorDetails {
  const code = decisionErrorCode(error);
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
  if (code === 'DAILY_REVIEW_UNCONFIRMED') {
    return {
      problem: 'The review choice could not be confirmed after it was sent.',
      recovery: 'Retry the same action to confirm its outcome, or dismiss this notice if you accept that the outcome is unknown.',
      refreshable: true,
    };
  }
  if (code === 'REQUEST_TIMEOUT') {
    return {
      problem: 'The review choice timed out before confirmation.',
      recovery: 'Retry the same action to confirm its outcome, or dismiss this notice if you accept that the outcome is unknown.',
      refreshable: true,
    };
  }
  return {
    problem: 'The review choice could not be saved. Try again.',
    recovery: 'Check local API connectivity and retry the action.',
    refreshable: false,
  };
}

function shouldPreserveDecisionError(
  decisionError: PreservedDecisionError,
  nextBatch: DailyReviewBatch,
): boolean {
  // A batch omitting an item is not a decision receipt, even if it is not
  // marked as truncated or the profile version has since changed.
  if (isUncertain(decisionError.code)) {
    return true;
  }
  if (nextBatch.profile_version !== decisionError.expectedProfileVersion) {
    return false;
  }
  if (decisionError.code === 'DAILY_REVIEW_PROFILE_STALE') {
    return true;
  }
  return nextBatch.has_more || nextBatch.candidate_scan_truncated === true ||
    nextBatch.items.some(item => item.job_id === decisionError.jobId);
}

function sameBatchContent(a: DailyReviewBatch, b: DailyReviewBatch): boolean {
  return a.profile_version === b.profile_version &&
    a.day === b.day &&
    a.timezone === b.timezone &&
    a.cutoff_start === b.cutoff_start &&
    a.cutoff_end === b.cutoff_end &&
    a.has_more === b.has_more &&
    (a.candidate_scan_truncated === true) === (b.candidate_scan_truncated === true) &&
    a.items.length === b.items.length &&
    a.items.every((item, index) => {
      const other = b.items[index];
      return item.job_id === other.job_id &&
        item.kind === other.kind &&
        item.event_at === other.event_at &&
        item.title === other.title &&
        item.company === other.company &&
        item.match_rationale.length === other.match_rationale.length &&
        item.match_rationale.every((value, i) => value === other.match_rationale[i]) &&
        item.unknowns.length === other.unknowns.length &&
        item.unknowns.every((value, i) => value === other.unknowns[i]) &&
        item.source_evidence.length === other.source_evidence.length &&
        item.source_evidence.every((source, i) => {
          const otherSource = other.source_evidence[i];
          return source.source === otherSource.source &&
            (source.url ?? null) === (otherSource.url ?? null) &&
            (source.posted_at ?? null) === (otherSource.posted_at ?? null);
        });
    });
}

const EXPLICIT_ISO_TIMESTAMP = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[+-]\d{2}:\d{2})$/;

function explicitTimestamp(value: unknown): number {
  return typeof value === 'string' && EXPLICIT_ISO_TIMESTAMP.test(value) ? Date.parse(value) : NaN;
}

function profileSegment(profileId: string): string {
  const value = profileId.trim();
  if (!value || value !== profileId || value.length > 128 || value === '.' || value === '..' ||
      /[\\/\u0000-\u001f\u007f]/.test(value)) {
    throw new Error('Invalid selected profile.');
  }
  return encodeURIComponent(value);
}

function selectedProfileSegment(profileId: string): { value: string; invalid: boolean } {
  try {
    return { value: profileSegment(profileId), invalid: false };
  } catch {
    return { value: '', invalid: true };
  }
}

export function localReviewDay(now = new Date()): string {
  const part = (value: number) => String(value).padStart(2, '0');
  return `${now.getFullYear()}-${part(now.getMonth() + 1)}-${part(now.getDate())}`;
}

export function localReviewTimezone(): string {
  return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
}

/** Uses local calendar arithmetic, so DST days still end at the next local midnight. */
export function nextLocalMidnight(now = new Date()): string {
  return new Date(now.getFullYear(), now.getMonth(), now.getDate() + 1, 0, 0, 0, 0).toISOString();
}

function validBatch(value: unknown, profileVersion?: string, profileId?: string): DailyReviewBatch {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('Invalid daily inbox response.');
  const row = value as Record<string, unknown>;
  const cutoffStart = explicitTimestamp(row.cutoff_start);
  const cutoffEnd = explicitTimestamp(row.cutoff_end);
  if (typeof row.profile_version !== 'string' || !/^[0-9a-f]{64}$/.test(row.profile_version) ||
      (profileVersion && row.profile_version !== profileVersion) ||
      (profileId !== undefined && row.profile_id !== undefined && row.profile_id !== profileId) ||
      typeof row.day !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(row.day) ||
      typeof row.timezone !== 'string' || !row.timezone || row.timezone.length > 128 ||
      (row.candidate_scan_truncated !== undefined && typeof row.candidate_scan_truncated !== 'boolean') ||
      !Number.isFinite(cutoffStart) || !Number.isFinite(cutoffEnd) || cutoffEnd < cutoffStart ||
      typeof row.has_more !== 'boolean' || !Array.isArray(row.items) || row.items.length > 100 ||
      (row.has_more === true && row.items.length === 0)) {
    throw new Error('Invalid daily inbox response.');
  }
  const seen = new Set<string>();
  for (const candidate of row.items) {
    if (!candidate || typeof candidate !== 'object' || Array.isArray(candidate)) throw new Error('Invalid daily inbox item.');
    const item = candidate as Record<string, unknown>;
    if (typeof item.job_id !== 'string' || !item.job_id || item.job_id === '.' || item.job_id === '..' ||
        seen.has(item.job_id) ||
        (item.kind !== 'NEW_MATCH' && item.kind !== 'MATERIAL_CHANGE' && item.kind !== 'ATTENTION') ||
        !Number.isFinite(explicitTimestamp(item.event_at)) ||
        typeof item.title !== 'string' || typeof item.company !== 'string' ||
        !Array.isArray(item.match_rationale) || !item.match_rationale.every(v => typeof v === 'string') ||
        !Array.isArray(item.unknowns) || !item.unknowns.every(v => typeof v === 'string') ||
        !Array.isArray(item.source_evidence) || !item.source_evidence.every(source =>
          !!source && typeof source === 'object' && !Array.isArray(source) &&
          typeof (source as Record<string, unknown>).source === 'string' &&
          ((source as Record<string, unknown>).source as string).trim().length > 0 &&
          ((source as Record<string, unknown>).url === null ||
            (source as Record<string, unknown>).url === undefined ||
            typeof (source as Record<string, unknown>).url === 'string') &&
          ((source as Record<string, unknown>).posted_at === null ||
            (source as Record<string, unknown>).posted_at === undefined ||
            typeof (source as Record<string, unknown>).posted_at === 'string'))) {
      throw new Error('Invalid daily inbox item.');
    }
    seen.add(item.job_id);
  }
  return row as unknown as DailyReviewBatch;
}

export type DailyReviewInboxConnectedProps = {
  /** The currently selected profile. Empty selection clears all inbox state. */
  profileId: string;
  /** Injectable for deterministic component tests; production uses the shared API client. */
  request?: Request;
};

/** Fetches the selected profile's local-day inbox and confirms decisions by durable readback. */
export function DailyReviewInboxConnected({ profileId, request = api }: DailyReviewInboxConnectedProps) {
  const [refreshState, setRefreshState] = useState({ token: 0, explicitReload: false });
  const { token: refreshToken, explicitReload } = refreshState;
  const [state, setState] = useState<ViewState>({
    scope: '',
    generation: 0,
    batch: null,
    loading: false,
    error: null,
    decisionError: null,
  });
  const [extraTimeouts, setExtraTimeouts] = useState<PreservedDecisionError[]>([]);
  const generation = useRef(0);
  const loadSequence = useRef(0);
  const activeScope = useRef('');
  const renderedScope = useRef<{ key: string | null; epoch: number }>({ key: null, epoch: 0 });
  const controllers = useRef(new Map<string, Set<AbortController>>());
  const decisionVersion = useRef(0);
  const loadInFlightRef = useRef(0);
  const deferredRefreshRef = useRef(false);
  const selection = profileId ? selectedProfileSegment(profileId) : { value: '', invalid: false };
  const profile = selection.value;
  const profileInvalid = selection.invalid;
  const day = localReviewDay();
  const timezone = localReviewTimezone();
  const scopeKey = profile ? JSON.stringify([profileId, day, timezone]) : '';
  if (renderedScope.current.key !== scopeKey) {
    renderedScope.current = { key: scopeKey, epoch: renderedScope.current.epoch + 1 };
    generation.current += 1;
    deferredRefreshRef.current = false;
  }
  const scope = scopeKey ? JSON.stringify([scopeKey, renderedScope.current.epoch]) : '';
  activeScope.current = scope;

  const load = useCallback(async (wantedScope: string, profileValue: string, signal: AbortSignal) => {
    if (signal.aborted) throw new DOMException('Daily inbox scope changed.', 'AbortError');
    const params = new URLSearchParams({ day, timezone, limit: '25' });
    const value = await request(`/profiles/${profileValue}/daily-review-inbox?${params}`, { signal });
    if (signal.aborted) throw new DOMException('Daily inbox scope changed.', 'AbortError');
    const batch = validBatch(value, undefined, decodeURIComponent(profileValue));
    if (batch.day !== day || batch.timezone !== timezone) throw new Error('Daily inbox scope did not match the request.');
    return { scope: wantedScope, batch } satisfies LoadedBatch;
  }, [day, request, timezone]);

  useEffect(() => {
    const requestGeneration = generation.current;
    const loadRequest = ++loadSequence.current;
    const observedDecisionVersion = decisionVersion.current;
    if (!profile || !scope) {
      loadInFlightRef.current = 0;
      setState({
        scope: '',
        generation: requestGeneration,
        batch: null,
        loading: false,
        error: null,
        decisionError: null,
      });
      return;
    }
    deferredRefreshRef.current = false;
    const controller = new AbortController();
    const owned = controllers.current.get(scope) ?? new Set<AbortController>();
    owned.add(controller);
    controllers.current.set(scope, owned);
    setState(previous => ({
      scope,
      generation: requestGeneration,
      batch: previous.scope === scope ? previous.batch : null,
      loading: true,
      error: null,
      decisionError: previous.scope === scope && previous.generation === requestGeneration
        ? previous.decisionError
        : null,
    }));
    loadInFlightRef.current = loadRequest;
    void load(scope, profile, controller.signal).then(result => {
      if (loadInFlightRef.current === loadRequest) loadInFlightRef.current = 0;
      if (!controller.signal.aborted && loadSequence.current === loadRequest &&
          activeScope.current === scope && decisionVersion.current === observedDecisionVersion) {
        setState(previous => {
          const prevBatch = previous.scope === scope ? previous.batch : null;
          const activeError = previous.scope === scope && previous.generation === requestGeneration
            ? previous.decisionError
            : null;
          const keepError = activeError !== null &&
            (!explicitReload || isUncertain(activeError.code)) &&
            shouldPreserveDecisionError(activeError, result.batch);
          if (keepError && !explicitReload && prevBatch !== null && sameBatchContent(prevBatch, result.batch)) {
            return {
              scope,
              generation: requestGeneration,
              batch: prevBatch,
              loading: false,
              error: null,
              decisionError: activeError,
            };
          }
          return {
            scope,
            generation: requestGeneration,
            batch: result.batch,
            loading: false,
            error: null,
            decisionError: keepError && activeError
              ? { ...activeError, supersededByBatch: true }
              : null,
          };
        });
      }
    }).catch(() => {
      if (loadInFlightRef.current === loadRequest) loadInFlightRef.current = 0;
      if (loadSequence.current === loadRequest && activeScope.current === scope &&
          !controller.signal.aborted && decisionVersion.current === observedDecisionVersion) {
        setState(previous => {
          const hadBatch = previous.scope === scope && previous.batch !== null;
          return {
            scope,
            generation: requestGeneration,
            batch: hadBatch ? previous.batch : null,
            loading: false,
            error: hadBatch
              ? 'Daily matched jobs could not be refreshed. Retry the request.'
              : 'Daily matched jobs could not be loaded. Retry the request.',
            decisionError: previous.scope === scope && previous.generation === requestGeneration
              ? previous.decisionError
              : null,
          };
        });
      }
    });
    return () => {
      controller.abort();
      if (loadInFlightRef.current === loadRequest) loadInFlightRef.current = 0;
      const current = controllers.current.get(scope);
      if (current) {
        current.delete(controller);
        if (current.size === 0) controllers.current.delete(scope);
      }
    };
  }, [explicitReload, load, profile, refreshToken, scope]);

  useEffect(() => {
    if (!scope) return;
    return () => {
      for (const requestController of controllers.current.get(scope) ?? []) requestController.abort();
      controllers.current.delete(scope);
    };
  }, [scope]);

  const onDecision = useCallback(async (selectedProfile: string, jobId: string,
    decision: DailyReviewDecisionRequest): Promise<void> => {
    const expectedScope = scope;
    const expectedGeneration = generation.current;
    if (!expectedScope || selectedProfile !== profileId || activeScope.current !== expectedScope) {
      throw new Error('Daily inbox scope changed.');
    }
    const current = state.scope === expectedScope ? state.batch : null;
    if (!current || current.profile_version !== decision.expected_profile_version ||
        current.day !== decision.day || current.timezone !== decision.timezone ||
        !current.items.some(item => item.job_id === jobId)) throw new Error('Daily inbox item is no longer current.');
    const priorTimeout = [state.decisionError, ...extraTimeouts].find(error =>
      error?.scope === expectedScope && isUncertain(error.code) && error.jobId === jobId);
    if (priorTimeout && (
      priorTimeout.request.request_id !== decision.request_id ||
      priorTimeout.request.status !== decision.status ||
      priorTimeout.request.expected_profile_version !== decision.expected_profile_version ||
      priorTimeout.request.day !== decision.day || priorTimeout.request.timezone !== decision.timezone ||
      priorTimeout.request.snooze_until !== decision.snooze_until
    )) {
      throw new Error('Resolve the earlier timed-out decision before changing this item.');
    }

    decisionVersion.current += 1;
    deferredRefreshRef.current = loadInFlightRef.current !== 0;
    setState(previous => previous.scope === expectedScope &&
      previous.generation === expectedGeneration &&
      previous.decisionError !== null
      ? { ...previous, decisionError: isUncertain(previous.decisionError.code)
        ? { ...previous.decisionError, supersededByBatch: true }
        : null }
      : previous);
    const controller = new AbortController();
    const owned = controllers.current.get(expectedScope) ?? new Set<AbortController>();
    owned.add(controller);
    controllers.current.set(expectedScope, owned);
    let writeReturned = false;
    try {
      const receipt = await request(
        `/profiles/${profileSegment(selectedProfile)}/daily-review-inbox/${encodeURIComponent(jobId)}/decision`,
        { method: 'PUT', signal: controller.signal, body: JSON.stringify(decision) },
      ) as {status: string; snooze_until: string | null; timestamp: string};
      writeReturned = true;
      if (controller.signal.aborted || generation.current !== expectedGeneration || activeScope.current !== expectedScope) {
        throw new DOMException('Daily inbox scope changed.', 'AbortError');
      }
      const snoozeMatches = decision.status === 'REVIEWED'
        ? receipt.snooze_until === null
        : typeof receipt.snooze_until === 'string' && typeof decision.snooze_until === 'string' &&
          Date.parse(receipt.snooze_until) === Date.parse(decision.snooze_until);
      if (receipt.status !== decision.status || !snoozeMatches || !Number.isFinite(Date.parse(receipt.timestamp))) {
        throw new Error('Daily inbox decision readback did not match.');
      }

      const latest = await load(expectedScope, profileSegment(selectedProfile), controller.signal);
      if (controller.signal.aborted || generation.current !== expectedGeneration || activeScope.current !== expectedScope) {
        throw new DOMException('Daily inbox scope changed.', 'AbortError');
      }
      if (latest.batch.profile_version !== decision.expected_profile_version ||
          latest.batch.items.some(item => item.job_id === jobId)) {
        throw new Error('Daily inbox decision was not reflected in the current batch.');
      }
      decisionVersion.current += 1;
      deferredRefreshRef.current = false;
      setState(previous => ({
        scope: expectedScope,
        generation: expectedGeneration,
        batch: latest.batch,
        loading: false,
        error: null,
        decisionError: isUncertain(previous.decisionError?.code) && previous.decisionError && previous.decisionError.jobId !== jobId
          ? { ...previous.decisionError, supersededByBatch: true } : null,
      }));
      setExtraTimeouts(previous => previous.filter(error => error.scope !== expectedScope || error.jobId !== jobId));
    } catch (error) {
      const reportedError = writeReturned
        ? Object.assign(new Error('Daily inbox decision could not be confirmed.'), { code: 'DAILY_REVIEW_UNCONFIRMED' })
        : error;
      const retryDeferredRefresh = deferredRefreshRef.current;
      deferredRefreshRef.current = false;
      if (!controller.signal.aborted &&
          generation.current === expectedGeneration && activeScope.current === expectedScope) {
        const nextDecisionError: PreservedDecisionError = {
          scope: expectedScope,
          generation: expectedGeneration,
          jobId,
          itemTitle: current.items.find(item => item.job_id === jobId)?.title ?? '',
          itemCompany: current.items.find(item => item.job_id === jobId)?.company ?? '',
          expectedProfileVersion: decision.expected_profile_version,
          request: decision,
          code: decisionErrorCode(reportedError),
          details: decisionErrorDetails(reportedError),
          supersededByBatch: false,
        };
        const trackedExtra = extraTimeouts.some(item => item.scope === expectedScope && item.jobId === jobId);
        if (isUncertain(nextDecisionError.code) && (trackedExtra ||
            (isUncertain(state.decisionError?.code) && state.decisionError && state.decisionError.jobId !== jobId))) {
          setExtraTimeouts(previous => [
            ...previous.filter(item => item.scope !== expectedScope || item.jobId !== jobId),
            { ...(priorTimeout ?? nextDecisionError), supersededByBatch: true },
          ]);
        }
        setState(previous => {
          if (previous.scope !== expectedScope || previous.generation !== expectedGeneration) return previous;
          const timeout = isUncertain(previous.decisionError?.code)
            ? previous.decisionError
            : isUncertain(nextDecisionError.code) && !trackedExtra ? nextDecisionError : null;
          return {
            ...previous,
            // Replace the batch reference so the held presentation component clears
            // its generic failure alert; the connected component owns the timeout notice.
            batch: isUncertain(nextDecisionError.code) && previous.batch ? { ...previous.batch } : previous.batch,
            decisionError: timeout ? { ...timeout, supersededByBatch: true } : trackedExtra ? null : nextDecisionError,
          };
        });
        if (retryDeferredRefresh) {
          setRefreshState(value => ({ token: value.token + 1, explicitReload: false }));
        }
      }
      throw reportedError;
    } finally {
      const current = controllers.current.get(expectedScope);
      if (current) {
        current.delete(controller);
        if (current.size === 0) controllers.current.delete(expectedScope);
      }
    }
  }, [extraTimeouts, load, profileId, request, scope, state]);

  const refresh = useCallback(() => {
    setRefreshState(value => ({ token: value.token + 1, explicitReload: false }));
  }, []);
  const reloadBatch = useCallback(() => {
    setRefreshState(value => ({ token: value.token + 1, explicitReload: true }));
  }, []);
  const dismissDecisionError = useCallback(() => {
    setState(previous => ({ ...previous, decisionError: null }));
  }, []);
  const refreshAction = <Button
    type="button"
    variant="quiet"
    size="small"
    onClick={refresh}
  >Refresh daily inbox</Button>;

  if (profileInvalid) return <section className="daily-inbox-section" aria-label="Daily matched jobs inbox">
    <div className="ledger-section-heading"><div><h2>Daily matched jobs</h2></div></div>
    <ErrorState
      title="Daily inbox unavailable"
      problem="The selected profile is not valid for the daily inbox."
      recovery="Select a valid profile to load its inbox."
    />
  </section>;
  if (!profile) return <section className="daily-inbox-section" aria-label="Daily matched jobs inbox">
    <div className="ledger-section-heading"><div><h2>Daily matched jobs</h2></div></div>
    <EmptyState title="No profile selected" reason="Select a profile to load its inbox." />
  </section>;
  const visible = state.scope === scope && state.generation === generation.current ? state : null;
  if (!visible?.batch) return <section className="daily-inbox-section" aria-label="Daily matched jobs inbox">
    <div className="ledger-section-heading"><div><h2>Daily matched jobs</h2></div></div>
    {visible?.error ? <ErrorState
      title="Daily inbox unavailable"
      problem={visible.error}
      recovery="Verify local API availability and retry loading this window."
      action={<Button type="button" variant="secondary" onClick={refresh}>Retry</Button>}
    /> : <div className="review-queue-loading" role="status">
      <p className="review-queue-loading-text">Loading daily matched jobs for the selected profile.</p>
      <div className="skeleton-rows" aria-hidden="true">
        {[0, 1, 2].map(index => <div className="skeleton-row" key={index}><i /><span><b /><b /></span><i /></div>)}
      </div>
    </div>}
  </section>;
  const showPreservedDecisionError = visible.decisionError?.supersededByBatch === true;
  const unconfirmed = showPreservedDecisionError && visible.decisionError?.code === 'DAILY_REVIEW_UNCONFIRMED'
    ? visible.decisionError : null;
  const inboxAction = <>
    {refreshAction}
    {unconfirmed && <ErrorState
      title={`Decision outcome unknown — ${timeoutContext(unconfirmed)}`}
      problem={unconfirmed.details.problem}
      recovery={unconfirmed.details.recovery}
      action={<>
        <Button type="button" variant="secondary" size="small" onClick={reloadBatch}>Reload batch</Button>
        <Button type="button" variant="quiet" size="small" onClick={dismissDecisionError}>
          {`Dismiss notice — ${timeoutContext(unconfirmed)}`}
        </Button>
      </>}
    />}
  </>;
  return <>
    <DailyReviewInbox profileId={profileId} batchProfileId={profileId} batch={visible.batch}
      snoozeUntil={nextLocalMidnight} onDecision={onDecision} onRefresh={reloadBatch} headerAction={inboxAction} />
    {showPreservedDecisionError && visible.decisionError && !unconfirmed && <div className="daily-inbox-section">
      <ErrorState
        title={isUncertain(visible.decisionError.code)
          ? `Decision outcome unknown — ${timeoutContext(visible.decisionError)}` : 'Decision not saved'}
        problem={visible.decisionError.details.problem}
        recovery={visible.decisionError.details.recovery}
        action={isUncertain(visible.decisionError.code)
          ? <>
            <Button type="button" variant="secondary" size="small" onClick={reloadBatch}>Reload batch</Button>
            <Button type="button" variant="quiet" size="small" onClick={dismissDecisionError}>
              {`Dismiss notice — ${timeoutContext(visible.decisionError)}`}
            </Button>
          </>
          : visible.decisionError.details.refreshable
            ? <Button type="button" variant="secondary" size="small" onClick={reloadBatch}>Reload batch</Button>
            : undefined}
      />
    </div>}
    {extraTimeouts.filter(error => error.scope === scope).map(error => <div className="daily-inbox-section" key={error.jobId}>
      <ErrorState
        title={`Decision outcome unknown — ${timeoutContext(error)}`}
        problem={error.details.problem}
        recovery={error.details.recovery}
        action={<Button type="button" variant="quiet" size="small" onClick={() =>
          setExtraTimeouts(previous => previous.filter(item => item !== error))}>{`Dismiss notice — ${timeoutContext(error)}`}</Button>}
      />
    </div>)}
    {visible.error && <div className="daily-inbox-section">
      <ErrorState
        title="Daily inbox refresh failed"
        problem={visible.error}
        recovery="Keep reviewing the current batch and retry loading this window."
        action={<Button type="button" variant="secondary" size="small" onClick={refresh}>Retry</Button>}
      />
    </div>}
  </>;
}
