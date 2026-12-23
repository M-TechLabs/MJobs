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

type LoadedBatch = { scope: string; batch: DailyReviewBatch };
type ViewState = { scope: string; generation: number; batch: DailyReviewBatch | null; loading: boolean; error: string | null };

function profileSegment(profileId: string): string {
  const value = profileId.trim();
  if (!value || value !== profileId || value.length > 128 || /[\\/\u0000-\u001f\u007f]/.test(value)) {
    throw new Error('Invalid selected profile.');
  }
  return encodeURIComponent(value);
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

function validBatch(value: unknown, profileVersion?: string): DailyReviewBatch {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('Invalid daily inbox response.');
  const row = value as Record<string, unknown>;
  if (typeof row.profile_version !== 'string' || !/^[0-9a-f]{64}$/.test(row.profile_version) ||
      (profileVersion && row.profile_version !== profileVersion) ||
      typeof row.day !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(row.day) ||
      typeof row.timezone !== 'string' || !row.timezone || row.timezone.length > 128 ||
      (row.candidate_scan_truncated !== undefined && typeof row.candidate_scan_truncated !== 'boolean') ||
      typeof row.cutoff_start !== 'string' || !Number.isFinite(Date.parse(row.cutoff_start)) ||
      typeof row.cutoff_end !== 'string' || !Number.isFinite(Date.parse(row.cutoff_end)) ||
      typeof row.has_more !== 'boolean' || !Array.isArray(row.items) || row.items.length > 100) {
    throw new Error('Invalid daily inbox response.');
  }
  const seen = new Set<string>();
  for (const candidate of row.items) {
    if (!candidate || typeof candidate !== 'object' || Array.isArray(candidate)) throw new Error('Invalid daily inbox item.');
    const item = candidate as Record<string, unknown>;
    if (typeof item.job_id !== 'string' || !item.job_id || seen.has(item.job_id) ||
        (item.kind !== 'NEW_MATCH' && item.kind !== 'MATERIAL_CHANGE' && item.kind !== 'ATTENTION') ||
        typeof item.event_at !== 'string' || !Number.isFinite(Date.parse(item.event_at)) ||
        typeof item.title !== 'string' || typeof item.company !== 'string' ||
        !Array.isArray(item.match_rationale) || !item.match_rationale.every(v => typeof v === 'string') ||
        !Array.isArray(item.unknowns) || !item.unknowns.every(v => typeof v === 'string') ||
        !Array.isArray(item.source_evidence) || !item.source_evidence.every(source =>
          !!source && typeof source === 'object' && !Array.isArray(source) &&
          typeof (source as Record<string, unknown>).source === 'string' &&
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
  const [refreshToken, setRefreshToken] = useState(0);
  const [state, setState] = useState<ViewState>({ scope: '', generation: 0, batch: null, loading: false, error: null });
  const generation = useRef(0);
  const activeScope = useRef('');
  const renderedScope = useRef<{ key: string | null; epoch: number }>({ key: null, epoch: 0 });
  const controllers = useRef(new Map<string, Set<AbortController>>());
  const profile = profileId ? profileSegment(profileId) : '';
  const day = localReviewDay();
  const timezone = localReviewTimezone();
  const scopeKey = profile ? JSON.stringify([profileId, day, timezone]) : '';
  if (renderedScope.current.key !== scopeKey) {
    renderedScope.current = { key: scopeKey, epoch: renderedScope.current.epoch + 1 };
    generation.current += 1;
  }
  const scope = scopeKey ? JSON.stringify([scopeKey, renderedScope.current.epoch]) : '';
  activeScope.current = scope;

  const load = useCallback(async (wantedScope: string, profileValue: string, signal: AbortSignal) => {
    const params = new URLSearchParams({ day, timezone, limit: '25' });
    const value = await request(`/profiles/${profileValue}/daily-review-inbox?${params}`, { signal });
    const batch = validBatch(value);
    if (batch.day !== day || batch.timezone !== timezone) throw new Error('Daily inbox scope did not match the request.');
    return { scope: wantedScope, batch } satisfies LoadedBatch;
  }, [day, request, timezone]);

  useEffect(() => {
    const requestGeneration = ++generation.current;
    if (!profile || !scope) {
      setState({ scope: '', generation: requestGeneration, batch: null, loading: false, error: null });
      return;
    }
    const controller = new AbortController();
    const owned = controllers.current.get(scope) ?? new Set<AbortController>();
    owned.add(controller);
    controllers.current.set(scope, owned);
    setState({ scope, generation: requestGeneration, batch: null, loading: true, error: null });
    void load(scope, profile, controller.signal).then(result => {
      if (!controller.signal.aborted && generation.current === requestGeneration && activeScope.current === scope) {
        setState({ scope, generation: requestGeneration, batch: result.batch, loading: false, error: null });
      }
    }).catch(() => {
      if (generation.current === requestGeneration && activeScope.current === scope && !controller.signal.aborted) {
        setState({ scope, generation: requestGeneration, batch: null, loading: false, error: 'Daily matched jobs could not be loaded. Retry the request.' });
      }
    });
    return () => {
      for (const requestController of controllers.current.get(scope) ?? []) requestController.abort();
      controllers.current.delete(scope);
    };
  }, [load, profile, refreshToken, scope]);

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

    const controller = new AbortController();
    const owned = controllers.current.get(expectedScope) ?? new Set<AbortController>();
    owned.add(controller);
    controllers.current.set(expectedScope, owned);
    const receipt = await request(
      `/profiles/${profileSegment(selectedProfile)}/daily-review-inbox/${encodeURIComponent(jobId)}/decision`,
      { method: 'PUT', signal: controller.signal, body: JSON.stringify(decision) },
    ) as {status: string; snooze_until: string | null; timestamp: string};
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
    setState({ scope: expectedScope, generation: expectedGeneration, batch: latest.batch, loading: false, error: null });
  }, [load, profileId, request, scope, state]);

  const refresh = useCallback(() => setRefreshToken(value => value + 1), []);
  const refreshAction = <Button
    type="button"
    variant="quiet"
    size="small"
    onClick={refresh}
  >Refresh daily inbox</Button>;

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
  return <DailyReviewInbox profileId={profileId} batchProfileId={profileId} batch={visible.batch}
    snoozeUntil={nextLocalMidnight} onDecision={onDecision} onRefresh={refresh} headerAction={refreshAction} />;
}
