import React, {useLayoutEffect, useMemo, useRef, useState} from 'react';
import {createResumeImpactAnalysisClient, type ResumeImpactAnalysisClient, type ResumeImpactHistory, type ResumeImpactRevision} from './resume-impact-analysis-client';

function requestId(): string {
  return globalThis.crypto?.randomUUID?.() || `resume-impact-${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

function decisionLabel(value: string | undefined): string {
  return value === 'ACKNOWLEDGED' ? 'Acknowledged' : value === 'DISMISSED' ? 'Dismissed' : 'Pending review';
}

type ScopeToken = {scope: string; generation: number; profileId: string; jobId: string;
  profileVersion: string; jobFingerprint: string; client: ResumeImpactAnalysisClient; active: boolean; loadId: number};
type ViewState = {scope: string; generation: number; history: ResumeImpactHistory | null;
  loading: boolean; busy: boolean; error: string | null};

export function ResumeImpactAnalysisConnected(props: {
  profileId: string; jobId: string; profileVersion: string; jobFingerprint: string;
  client?: ResumeImpactAnalysisClient; disabled?: boolean;
}) {
  const client = useMemo(() => props.client || createResumeImpactAnalysisClient(), [props.client]);
  const scope = JSON.stringify([props.profileId, props.jobId, props.profileVersion, props.jobFingerprint]);
  const active = useRef<ScopeToken | null>(null);
  const generation = useRef(0);
  const [state, setState] = useState<ViewState | null>(null);
  const stateRef = useRef<ViewState | null>(null);
  stateRef.current = state;

  const isActive = (token: ScopeToken) => token.active && active.current === token;
  const update = (token: ScopeToken, change: (previous: ViewState) => ViewState) => {
    if (!isActive(token)) return;
    setState(previous => previous && previous.scope === token.scope && previous.generation === token.generation
      && isActive(token) ? change(previous) : previous);
  };
  const currentRevision = (token: ScopeToken) => {
    const view = stateRef.current;
    return view?.scope === token.scope && view.generation === token.generation
      ? view.history?.current?.revision || 0 : 0;
  };
  const applyRevision = (token: ScopeToken, expected: number, row: ResumeImpactRevision) => {
    if (!isActive(token) || currentRevision(token) !== expected) return false;
    const view = stateRef.current;
    if (!view || view.scope !== token.scope || view.generation !== token.generation) return false;
    const old = view.history?.history || [];
    const history: ResumeImpactHistory = {
      profile_id: token.profileId, job_id: token.jobId, current: row,
      history: [row, ...old.filter(item => item.id !== row.id)], current_scope: true,
    };
    update(token, previous => ({...previous, history, error: null}));
    return true;
  };

  const refresh = async (token: ScopeToken, minimumRevision = currentRevision(token)) => {
    if (!isActive(token)) return;
    const loadId = ++token.loadId;
    update(token, previous => ({...previous, loading: true, error: null}));
    try {
      const result = await token.client.load(token.profileId, token.jobId);
      if (!isActive(token) || loadId !== token.loadId) return;
      if (result.profile_id !== token.profileId || result.job_id !== token.jobId
          || !Array.isArray(result.history) || (result.current && (result.current.profile_id !== token.profileId
            || result.current.job_id !== token.jobId))) {
        throw new Error('Impact history belongs to another profile or job. Reload the current selection.');
      }
      const observedRevision = result.current?.revision || 0;
      const localRevision = currentRevision(token);
      if (observedRevision < Math.max(minimumRevision, localRevision)) {
        update(token, previous => ({...previous, loading: false,
          error: 'The latest saved impact review could not be confirmed; the current readback is still shown.'}));
        return;
      }
      update(token, previous => ({...previous, history: result, loading: false, error: null}));
    } catch (failure) {
      if (!isActive(token) || loadId !== token.loadId) return;
      update(token, previous => ({...previous, loading: false,
        error: failure instanceof Error ? failure.message : 'Resume impact history could not be loaded.'}));
    }
  };

  useLayoutEffect(() => {
    const token: ScopeToken = {scope, generation: ++generation.current, profileId: props.profileId,
      jobId: props.jobId, profileVersion: props.profileVersion, jobFingerprint: props.jobFingerprint,
      client, active: true, loadId: 0};
    active.current = token;
    setState({scope, generation: token.generation, history: null, loading: true, busy: false, error: null});
    void refresh(token, 0);
    return () => { token.active = false; token.loadId += 1; if (active.current === token) active.current = null; };
  // A scope change invalidates all work from the previous selected profile/job snapshot.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [scope, client]);

  const token = active.current;
  const view = state && token && token.scope === scope && state.scope === scope
    && state.generation === token.generation ? state : null;
  const history = view?.history || null;
  const current = history?.current;
  const loading = !view || view.loading;

  async function analyze() {
    const request = active.current;
    if (!request || !isActive(request)) return;
    const expectedRevision = currentRevision(request);
    update(request, previous => ({...previous, busy: true, error: null}));
    try {
      const result = await request.client.analyze({profileId: request.profileId, jobId: request.jobId,
        profileVersion: request.profileVersion, jobFingerprint: request.jobFingerprint,
        expectedRevision, requestId: requestId()});
      const row = result.revision;
      if (!isActive(request) || currentRevision(request) !== expectedRevision) return;
      if (result.readback_verified !== true || row.profile_id !== request.profileId || row.job_id !== request.jobId
          || row.profile_version !== request.profileVersion || row.job_fingerprint !== request.jobFingerprint
          || row.revision !== expectedRevision + 1 || !Array.isArray(row.findings)) {
        throw new Error('Resume impact analysis readback did not match the current approved facts and saved job.');
      }
      if (applyRevision(request, expectedRevision, row)) await refresh(request, row.revision);
    } catch (failure) {
      if (isActive(request) && currentRevision(request) === expectedRevision) update(request, previous => ({...previous,
        error: failure instanceof Error ? failure.message : 'Resume impact analysis could not be saved.'}));
    } finally {
      if (isActive(request)) update(request, previous => ({...previous, busy: false}));
    }
  }

  async function decide(findingId: string, decision: 'ACKNOWLEDGED' | 'DISMISSED') {
    const request = active.current;
    const selected = stateRef.current?.history?.current;
    if (!request || !isActive(request) || !selected || !stateRef.current?.history?.current_scope) return;
    const expectedRevision = selected.revision;
    const analysisId = selected.analysis_id;
    update(request, previous => ({...previous, busy: true, error: null}));
    try {
      const result = await request.client.decide({profileId: request.profileId, jobId: request.jobId,
        analysisId, findingId, decision, note: null, profileVersion: request.profileVersion,
        jobFingerprint: request.jobFingerprint, expectedRevision, requestId: requestId()});
      const row = result.revision;
      if (!isActive(request) || currentRevision(request) !== expectedRevision) return;
      if (result.readback_verified !== true || result.original_fact_preserved !== true
          || row.profile_id !== request.profileId || row.job_id !== request.jobId
          || row.analysis_id !== analysisId || row.profile_version !== request.profileVersion
          || row.job_fingerprint !== request.jobFingerprint || row.revision !== expectedRevision + 1
          || row.decisions?.[findingId]?.status !== decision) {
        throw new Error('Resume impact decision readback did not preserve the current scope and original fact.');
      }
      if (applyRevision(request, expectedRevision, row)) await refresh(request, row.revision);
    } catch (failure) {
      if (isActive(request) && currentRevision(request) === expectedRevision) update(request, previous => ({...previous,
        error: failure instanceof Error ? failure.message : 'The impact review decision was not saved.'}));
    } finally {
      if (isActive(request)) update(request, previous => ({...previous, busy: false}));
    }
  }

  const currentFindings: ResumeImpactRevision['findings'] = current?.findings || [];
  return <section className="panel" aria-label="Resume impact analysis" data-profile-id={props.profileId} data-job-id={props.jobId}>
    <div className="toolbar"><div><h2>Resume impact analysis</h2><p>Review verified resume facts for measurable impact, specificity and readability. Suggestions do not change facts or draft replacement claims.</p></div></div>
    {loading && <p role="status">Loading impact review history…</p>}
    {view?.error && <p role="alert">{view.error}</p>}
    {!loading && history?.current && history.current_scope === false && <p role="alert">The saved profile or job changed. Run a fresh analysis before recording another decision; prior history remains available below.</p>}
    <button type="button" disabled={!!props.disabled || !!view?.busy || loading || !props.profileId || !props.jobId || !props.profileVersion || !props.jobFingerprint} onClick={() => void analyze()}>
      {view?.busy ? 'Saving impact review…' : 'Analyze approved resume bullets'}
    </button>
    {!loading && !current && <p className="muted">No analysis is saved for this profile and job yet.</p>}
    {current && <>
      <p className="muted">Analysis revision {current.revision} · profile version {current.profile_version} · job snapshot {current.job_fingerprint.slice(0, 12)}</p>
      {!currentFindings.length && <p className="muted">No approved resume bullets were available to analyze.</p>}
      <ol aria-label="Resume impact findings">
        {currentFindings.map(finding => {
          const status = current.decisions[finding.finding_id]?.status;
          return <li key={finding.finding_id} data-finding-id={finding.finding_id}>
            <blockquote>{finding.source_fact_text}</blockquote>
            <p>Verified source: {finding.evidence_source} · fact {finding.source_fact_id} · {finding.confidence}% confidence</p>
            <p>Specificity: {finding.assessments.specificity.replaceAll('_', ' ').toLowerCase()} · impact: {finding.assessments.impact.replaceAll('_', ' ').toLowerCase()} · readability: {finding.assessments.readability.replaceAll('_', ' ').toLowerCase()}</p>
            {finding.metrics.length > 0 && <ul aria-label={`Metrics for fact ${finding.source_fact_id}`}>
              {finding.metrics.map((metric, index) => <li key={`${metric.value}-${index}`}>
                <strong>{metric.value}</strong> · {metric.evidence_status === 'SOURCE_MATCH' ? `linked to verified fact ${metric.evidence_fact_id || finding.evidence_source_fact_id}` : 'source confirmation needed'}
                {metric.prompt && <p>{metric.prompt}</p>}
              </li>)}
            </ul>}
            {finding.prompts.length > 0 && <ul aria-label={`Review prompts for fact ${finding.source_fact_id}`}>{finding.prompts.map(prompt => <li key={prompt}>{prompt}</li>)}</ul>}
            <p role="status">Decision: {decisionLabel(status)}</p>
            {history?.current_scope && <div className="toolbar" aria-label={`Decide on finding ${finding.source_fact_id}`}>
              <button type="button" disabled={!!props.disabled || !!view?.busy || status === 'ACKNOWLEDGED'} onClick={() => void decide(finding.finding_id, 'ACKNOWLEDGED')}>Acknowledge finding</button>
              <button type="button" className="quiet" disabled={!!props.disabled || !!view?.busy || status === 'DISMISSED'} onClick={() => void decide(finding.finding_id, 'DISMISSED')}>Dismiss finding</button>
            </div>}
          </li>;
        })}
      </ol>
    </>}
    {history && history.history.length > 1 && <details><summary>Earlier decision history ({history.history.length - 1})</summary><ol aria-label="Earlier resume impact decision history">
      {history.history.slice(1).map(revision => <li key={revision.id}>
        <p>Revision {revision.revision} · {new Date(revision.created_at).toLocaleString()} · analysis {revision.analysis_id.slice(0, 12)}</p>
        <ul>{revision.findings.map(finding => <li key={finding.finding_id}>
          <blockquote>{finding.source_fact_text}</blockquote>
          <span>Decision: {decisionLabel(revision.decisions[finding.finding_id]?.status)}</span>
        </li>)}</ul>
      </li>)}
    </ol></details>}
  </section>;
}
