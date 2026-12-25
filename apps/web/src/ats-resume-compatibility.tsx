import React, {useEffect, useId, useMemo, useRef, useState} from 'react';
import {api} from './api';
import {
  Button,
  EmptyState,
  ErrorState,
  Field,
  SkeletonRows,
  StatusChip,
} from './ui/components';

export type AtsCompatibilityEvidence = {
  id: string;
  source: string;
  sha256: string;
};

export type AtsCompatibilityRule = {
  id: string;
  scope: 'GENERIC' | 'PROVIDER';
  evaluator: string;
  confidence: number;
  explanation: string;
  evidence_refs: string[];
};

export type AtsCompatibilityProfile = {
  ats_profile_id: string;
  provider: string | null;
  applicability: string;
  version: string;
  effective_from: string;
  expires_on: string;
  validity: string;
  rules: AtsCompatibilityRule[];
  evidence: AtsCompatibilityEvidence[];
  limitations: string[];
};

export type AtsCompatibilityProfilesResponse = {
  owner_profile_id: string;
  as_of: string | null;
  supported_ats_providers: string[];
  profiles: AtsCompatibilityProfile[];
};

export type AtsCompatibilitySignal = {
  id: string;
  scope: string;
  status: 'OBSERVED' | 'NOT_OBSERVED' | 'UNKNOWN';
  reason: string;
  applicability: string;
  confidence: number;
  explanation: string;
  evidence_refs: string[];
  applicability_evidence: unknown[];
};

export type AtsCompatibilityEvaluation = {
  schema_version: number;
  status: 'AVAILABLE' | 'UNKNOWN';
  reason: string;
  provider: string | null;
  profile?: {
    version: string;
    effective_from: string;
    expires_on: string;
    evidence?: AtsCompatibilityEvidence[];
  } | null;
  owner_profile_id: string;
  ats_profile_id: string | null;
  requested_ats_provider: string | null;
  profile_scope: string | null;
  document_sha256: string;
  input_sha256_after: string;
  document_unchanged: boolean;
  read_only: boolean;
  signals: AtsCompatibilitySignal[];
  score: number | null;
  score_kind: 'LOCAL_FORMAT_PARSE_COMPATIBILITY' | null;
  scoring_explanation: {
    basis: string;
    eligible_signal_ids: string[];
    excluded_unknown_signal_ids: string[];
    denominator: number;
  } | null;
  limitations: string[];
};

export type AtsCompatibilityDocument = {
  id: string;
  revision_id?: string;
  label?: string;
  filename?: string;
  version?: number;
  format?: string;
  sha256: string;
  document_kind?: string;
};

function documentKey(document: AtsCompatibilityDocument): string {
  return document.revision_id || document.id;
}

function documentLabel(document: AtsCompatibilityDocument): string {
  const name = document.label || document.filename || document.id;
  const version = typeof document.version === 'number' ? ` v${document.version}` : '';
  const format = document.format ? ` · ${document.format.toUpperCase()}` : '';
  return `${name}${version}${format}`;
}

function profileLabel(profile: AtsCompatibilityProfile): string {
  const provider = profile.provider || 'Generic local parser only';
  return `${provider} · v${profile.version} (${profile.effective_from} to ${profile.expires_on})`;
}

function isValidProfile(value: unknown): value is AtsCompatibilityProfile {
  if (!value || typeof value !== 'object') return false;
  const profile = value as Partial<AtsCompatibilityProfile>;
  return typeof profile.ats_profile_id === 'string'
    && (profile.provider === null || typeof profile.provider === 'string')
    && typeof profile.applicability === 'string'
    && typeof profile.version === 'string'
    && typeof profile.effective_from === 'string'
    && typeof profile.expires_on === 'string'
    && typeof profile.validity === 'string'
    && Array.isArray(profile.rules)
    && Array.isArray(profile.evidence)
    && Array.isArray(profile.limitations);
}

function isValidEvidence(value: unknown): value is AtsCompatibilityEvidence {
  if (!value || typeof value !== 'object') return false;
  const evidence = value as Partial<AtsCompatibilityEvidence>;
  return typeof evidence.id === 'string' && evidence.id.length > 0
    && typeof evidence.source === 'string' && evidence.source.length > 0
    && typeof evidence.sha256 === 'string' && /^[0-9a-f]{64}$/.test(evidence.sha256);
}

function isValidEvaluation(value: unknown): value is AtsCompatibilityEvaluation {
  if (!value || typeof value !== 'object') return false;
  const result = value as Partial<AtsCompatibilityEvaluation>;
  const validProfileMeta = result.profile === undefined || result.profile === null || (
    typeof result.profile === 'object'
    && typeof result.profile.version === 'string'
    && typeof result.profile.effective_from === 'string'
    && typeof result.profile.expires_on === 'string'
    && (result.profile.evidence === undefined
      || (Array.isArray(result.profile.evidence)
        && result.profile.evidence.every(isValidEvidence)))
  );
  return validProfileMeta
    && (result.status === 'AVAILABLE' || result.status === 'UNKNOWN')
    && typeof result.reason === 'string'
    && (result.provider === null || typeof result.provider === 'string')
    && typeof result.owner_profile_id === 'string'
    && (result.ats_profile_id === null || typeof result.ats_profile_id === 'string')
    && typeof result.document_sha256 === 'string'
    && typeof result.input_sha256_after === 'string'
    && typeof result.document_unchanged === 'boolean'
    && result.read_only === true
    && Array.isArray(result.signals)
    && Array.isArray(result.limitations)
    && (result.requested_ats_provider === null
      || typeof result.requested_ats_provider === 'string')
    && (result.profile_scope === null || typeof result.profile_scope === 'string')
    && (result.score === null || (typeof result.score === 'number'
      && Number.isInteger(result.score)
      && result.score >= 0 && result.score <= 100))
    && (result.score_kind === null || result.score_kind === 'LOCAL_FORMAT_PARSE_COMPATIBILITY')
    && (result.scoring_explanation === null || (
      typeof result.scoring_explanation === 'object'
      && typeof result.scoring_explanation.basis === 'string'
      && Array.isArray(result.scoring_explanation.eligible_signal_ids)
      && Array.isArray(result.scoring_explanation.excluded_unknown_signal_ids)
      && typeof result.scoring_explanation.denominator === 'number'
    ))
    && ((result.score === null && result.score_kind === null
      && result.scoring_explanation === null)
      || (result.score !== null
        && result.score_kind === 'LOCAL_FORMAT_PARSE_COMPATIBILITY'
        && result.scoring_explanation !== null));
}

function profileListPath(profileId: string): string {
  return `/profiles/${encodeURIComponent(profileId)}/ats-resume-compatibility/profiles`;
}

function evaluationPath(profileId: string, document: AtsCompatibilityDocument,
                        ats: {provider: string} | {profileId: string}): string {
  const params = new URLSearchParams();
  if (document.revision_id) params.set('revision_id', document.revision_id);
  else params.set('resume_id', document.id);
  if ('provider' in ats) params.set('ats_provider', ats.provider);
  else params.set('ats_profile_id', ats.profileId);
  return `/profiles/${encodeURIComponent(profileId)}/ats-resume-compatibility/evaluation?`
    + params.toString();
}

export function AtsResumeCompatibility(props: {
  profileId: string;
  resumes: AtsCompatibilityDocument[];
  disabled?: boolean;
}) {
  const [profiles, setProfiles] = useState<AtsCompatibilityProfile[]>([]);
  const [supportedProviders, setSupportedProviders] = useState<string[]>([]);
  const [profilesLoading, setProfilesLoading] = useState(false);
  const [profilesError, setProfilesError] = useState<string | null>(null);
  const [selectedDocumentId, setSelectedDocumentId] = useState('');
  const [selectedProfileId, setSelectedProfileId] = useState('');
  const [selectedProvider, setSelectedProvider] = useState('');
  const [evaluating, setEvaluating] = useState(false);
  const [evaluation, setEvaluation] = useState<AtsCompatibilityEvaluation | null>(null);
  const [error, setError] = useState<string | null>(null);
  const mounted = useRef(true);
  const loadSequence = useRef(0);
  const evaluationSequence = useRef(0);

  const fieldPrefix = useId();
  const documents = useMemo(
    () => (props.resumes || []).filter(document => document && typeof document.sha256 === 'string'),
    [props.resumes],
  );
  const selectedDocument = documents.find(
    document => documentKey(document) === selectedDocumentId,
  ) || null;
  const selectedProfile = profiles.find(
    profile => profile.ats_profile_id === selectedProfileId,
  ) || null;
  const scopeKey = JSON.stringify([
    props.profileId, selectedDocumentId, selectedProvider, selectedProfileId,
    selectedDocument?.sha256 || null,
  ]);
  const scopeKeyRef = useRef(scopeKey);
  scopeKeyRef.current = scopeKey;

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      loadSequence.current += 1;
      evaluationSequence.current += 1;
    };
  }, []);

  useEffect(() => {
    const sequence = ++loadSequence.current;
    evaluationSequence.current += 1;
    setProfiles([]);
    setSupportedProviders([]);
    setSelectedProfileId('');
    setSelectedProvider('');
    setSelectedDocumentId('');
    setEvaluation(null);
    setError(null);
    setProfilesError(null);
    setEvaluating(false);
    if (!props.profileId) {
      setProfilesLoading(false);
      return;
    }
    setProfilesLoading(true);
    void (async () => {
      try {
        const response = await api<AtsCompatibilityProfilesResponse>(
          profileListPath(props.profileId),
        );
        if (!mounted.current || sequence !== loadSequence.current) return;
        if (!response || response.owner_profile_id !== props.profileId
            || !Array.isArray(response.profiles)
            || !response.profiles.every(isValidProfile)
            || !Array.isArray(response.supported_ats_providers)
            || !response.supported_ats_providers.every(
              provider => typeof provider === 'string' && provider.length > 0,
            )) {
          throw new Error('Compatibility profiles belong to another profile or are malformed.');
        }
        setProfiles(response.profiles);
        setSupportedProviders(response.supported_ats_providers);
      } catch (failure) {
        if (!mounted.current || sequence !== loadSequence.current) return;
        setProfilesError(
          failure instanceof Error
            ? failure.message
            : 'ATS compatibility profiles could not be loaded.',
        );
      } finally {
        if (mounted.current && sequence === loadSequence.current) {
          setProfilesLoading(false);
        }
      }
    })();
  }, [props.profileId]);

  useEffect(() => {
    evaluationSequence.current += 1;
    setEvaluation(null);
    setError(null);
    setEvaluating(false);
  }, [scopeKey]);

  const canEvaluate = Boolean(
    props.profileId && selectedDocument && (selectedProvider || selectedProfile)
    && !props.disabled && !evaluating && !profilesLoading,
  );

  async function evaluate() {
    if (!canEvaluate || !selectedDocument || (!selectedProvider && !selectedProfile)) return;
    const provider = selectedProvider;
    const profile = selectedProfile;
    const atsProfileId = profile ? profile.ats_profile_id : null;
    const requestScope = scopeKey;
    const sequence = ++evaluationSequence.current;
    setEvaluating(true);
    setError(null);
    setEvaluation(null);
    try {
      const response = await api<AtsCompatibilityEvaluation>(
        evaluationPath(
          props.profileId,
          selectedDocument,
          provider ? {provider} : {profileId: atsProfileId ?? ''},
        ),
      );
      if (!mounted.current || sequence !== evaluationSequence.current
          || scopeKeyRef.current !== requestScope) return;
      if (!isValidEvaluation(response)
          || response.owner_profile_id !== props.profileId
          || (provider
            ? response.requested_ats_provider !== provider
            : response.ats_profile_id !== atsProfileId)
          || response.document_sha256 !== selectedDocument.sha256
          || response.input_sha256_after !== selectedDocument.sha256
          || response.document_unchanged !== true) {
        throw new Error(
          `ATS compatibility readback did not match the ${
            provider ? 'selected ATS provider' : 'selected profile'
          } and unchanged document.`,
        );
      }
      setEvaluation(response);
    } catch (failure) {
      if (!mounted.current || sequence !== evaluationSequence.current
          || scopeKeyRef.current !== requestScope) return;
      setError(
        failure instanceof Error
          ? failure.message
          : 'ATS compatibility observations could not be loaded.',
      );
    } finally {
      if (mounted.current && sequence === evaluationSequence.current
          && scopeKeyRef.current === requestScope) {
        setEvaluating(false);
      }
    }
  }

  return <section className="ledger-section documents-tool-section" aria-label="ATS resume compatibility"
    data-profile-id={props.profileId}>
    <div className="ledger-section-heading">
      <div>
        <h2>ATS resume compatibility</h2>
        <p>Select a stored resume document and an ATS compatibility profile to review local
          format and parse observations with their evidence and limitations. This is not an
          employer hiring score and it does not edit your document or career facts.</p>
      </div>
    </div>
    {!props.profileId && <EmptyState
      title="No profile selected"
      reason="Select a profile to check ATS resume compatibility."
    />}
    {props.profileId && <>
      {profilesLoading && <div className="documents-loading-slot">
        <p role="status" className="muted">Loading ATS compatibility profiles…</p>
        <SkeletonRows count={2}/>
      </div>}
      {profilesError && <div className="documents-error-slot">
        <ErrorState
          title="Could not load ATS compatibility profiles"
          problem={profilesError}
          recovery="Reload the Documents screen after confirming local workspace services are available."
        />
      </div>}
      {!documents.length && <p className="muted">Upload a resume document before checking ATS compatibility.</p>}
      {!profilesLoading && !profilesError && !profiles.length
        && <p className="muted">No ATS compatibility profiles are registered in this workspace.</p>}
      <div className="documents-tool-controls">
        <Field id={`${fieldPrefix}-doc`} label="Resume document">
          <select aria-label="Resume document" value={selectedDocumentId}
            disabled={!!props.disabled || evaluating}
            onChange={event => setSelectedDocumentId(event.target.value)}>
            <option value="">Select a stored resume</option>
            {documents.map(document => {
              const key = documentKey(document);
              return <option key={key} value={key}>{documentLabel(document)}</option>;
            })}
          </select>
        </Field>
        <Field id={`${fieldPrefix}-provider`} label="ATS provider (optional)">
          <select aria-label="ATS provider" value={selectedProvider}
            disabled={!!props.disabled || evaluating}
            onChange={event => {
              const provider = event.target.value;
              setSelectedProvider(provider);
              if (provider) setSelectedProfileId('');
            }}>
            <option value="">Use an explicit compatibility profile</option>
            {supportedProviders.map(provider => <option key={provider}
              value={provider}>{provider}</option>)}
          </select>
        </Field>
        <Field id={`${fieldPrefix}-profile`} label="ATS compatibility profile">
          <select aria-label="ATS compatibility profile" value={selectedProfileId}
            disabled={!!props.disabled || evaluating}
            onChange={event => {
              const profileId = event.target.value;
              setSelectedProfileId(profileId);
              if (profileId) setSelectedProvider('');
            }}>
            <option value="">Select an ATS profile</option>
            {profiles.map(profile => <option key={profile.ats_profile_id}
              value={profile.ats_profile_id}>{profileLabel(profile)}</option>)}
          </select>
        </Field>
        <div className="documents-tool-submit">
          <Button type="button" variant="secondary" disabled={!canEvaluate} loading={evaluating}
            onClick={() => void evaluate()}>
            {evaluating ? 'Checking ATS compatibility…' : 'Check ATS compatibility'}
          </Button>
        </div>
      </div>
      {error && <div className="documents-error-slot">
        <ErrorState
          title="ATS compatibility check failed"
          problem={error}
          recovery="Confirm the selected resume and compatibility profile, then run the check again."
        />
      </div>}
      {profiles.length > 0 && <details className="documents-disclosure">
        <summary>Registered compatibility profiles, rules and evidence references</summary>
        <ul>
          {profiles.map(profile => <li key={profile.ats_profile_id}>
            <strong>{profileLabel(profile)}</strong>
            {' · '}{profile.applicability.replaceAll('_', ' ').toLowerCase()}
            {' · '}validity {profile.validity.replaceAll('_', ' ').toLowerCase()}
            <ul aria-label={`Evidence for ${profile.ats_profile_id}`}>
              {profile.evidence.map(evidence => <li key={evidence.id}>
                <code>{evidence.id}</code> · {evidence.source} · SHA-256 {evidence.sha256}
              </li>)}
            </ul>
            <ul aria-label={`Rules for ${profile.ats_profile_id}`}>
              {profile.rules.map(rule => <li key={rule.id}>
                <code>{rule.id}</code> · {rule.scope} · {rule.evaluator} ·
                {' '}confidence {rule.confidence} · {rule.explanation} ·
                {' '}evidence {rule.evidence_refs.join(', ')}
              </li>)}
            </ul>
            {profile.limitations.length > 0 && <p className="muted">{profile.limitations.join(' ')}</p>}
          </li>)}
        </ul>
      </details>}
      {evaluation && selectedDocument && (selectedProvider || selectedProfile) && <section className="documents-result"
        aria-label="ATS compatibility result" data-status={evaluation.status}>
        <div className="documents-result-head">
          <h3>Compatibility observations: {evaluation.status}</h3>
          <StatusChip
            variant={evaluation.status === 'AVAILABLE' ? 'current' : 'stale'}
            icon={evaluation.status === 'AVAILABLE' ? 'check' : 'clock'}>
            {evaluation.status}
          </StatusChip>
        </div>
        <p>Reason: <code>{evaluation.reason}</code></p>
        <p>Selected ATS profile: <code>{evaluation.ats_profile_id || 'none'}</code>
          {evaluation.profile && <> · version {evaluation.profile.version}
            {' '}({evaluation.profile.effective_from} to {evaluation.profile.expires_on})</>}</p>
        <p>Requested ATS provider: {evaluation.requested_ats_provider || 'not specified'}
          {' '}· provider applicability: {evaluation.provider || 'UNKNOWN'}</p>
        <p>Original document SHA-256: <code className="documents-hash">
          {evaluation.document_sha256}</code></p>
        <p>{evaluation.document_unchanged
          && evaluation.input_sha256_after === evaluation.document_sha256
          ? 'Original document hash unchanged after read-only evaluation.'
          : 'Original document hash changed; do not trust this result.'}</p>
        <p className="muted">These are local format and parse observations, not an
          employer hiring score. Evaluation does not modify your resume document.</p>
        {evaluation.score === null
          && <p>No compatibility score is reported for this result.</p>}
        {evaluation.score !== null && evaluation.scoring_explanation && <section
          aria-label="Local compatibility score">
          <h4>Local format and parse compatibility: {evaluation.score}%</h4>
          <p>{evaluation.scoring_explanation.basis}. Score inputs:
            {' '}{evaluation.scoring_explanation.eligible_signal_ids.join(', ')}.
            {evaluation.scoring_explanation.excluded_unknown_signal_ids.length > 0
              && <> Unknown signals excluded:
                {' '}{evaluation.scoring_explanation.excluded_unknown_signal_ids.join(', ')}.</>}
          </p>
        </section>}
        {evaluation.signals.length > 0 ? <ol className="documents-signal-list" aria-label="Compatibility signals">
          {evaluation.signals.map(signal => <li key={signal.id} data-signal-id={signal.id}
            data-status={signal.status}>
            <div className="documents-signal-head">
              <strong>{signal.id}</strong>
              <StatusChip
                variant={signal.status === 'OBSERVED' ? 'current' : signal.status === 'NOT_OBSERVED' ? 'stale' : 'attribute'}
                icon={signal.status === 'OBSERVED' ? 'check' : signal.status === 'NOT_OBSERVED' ? 'warning' : undefined}>
                {signal.status}
              </StatusChip>
              <span className="muted">
                scope {signal.scope} · applicability {signal.applicability} · confidence {signal.confidence}
              </span>
            </div>
            <p>{signal.explanation}</p>
            <p>Reason: <code>{signal.reason}</code></p>
            <p>Evidence refs: <code>{signal.evidence_refs.join(', ') || 'none'}</code></p>
          </li>)}
        </ol> : <p>No evaluable compatibility signals are available; the result remains UNKNOWN.</p>}
        {evaluation.profile?.evidence && evaluation.profile.evidence.length > 0 && <>
          <h4>Evidence provenance</h4>
          <ul aria-label="Evaluation evidence provenance">
            {evaluation.profile.evidence.map(evidence => <li key={evidence.id}>
              <code>{evidence.id}</code> · {evidence.source} · SHA-256{' '}
              <code className="documents-hash">{evidence.sha256}</code>
            </li>)}
          </ul>
        </>}
        <h4>Limitations</h4>
        <ul aria-label="Compatibility limitations">
          {evaluation.limitations.map((limitation, index) => <li key={`${index}-${limitation}`}>
            {limitation}
          </li>)}
        </ul>
      </section>}
    </>}
  </section>;
}
