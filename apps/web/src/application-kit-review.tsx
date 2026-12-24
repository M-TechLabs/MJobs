import { useEffect, useRef, useState } from 'react';
import { api } from './api';

export type KitArtifact = {
  artifact_type:string;
  state:string;
  artifact_id?:string|null;
  version?:string|number|null;
  states?:string[];
  review_required:boolean;
  source_facts?:{fact_id:string;fingerprint:string}[];
  answers?:{answer_id:string;version?:string|number;review_required:boolean}[];
};

export type ApplicationKitManifest = {
  manifest_id:string;
  identity_sha256?:string;
  manifest_version?:number;
  created_at?:string;
  review_required:boolean;
  mode:string;
  submission_authorized:false;
  send_authorized:false;
  artifacts:Record<string, KitArtifact>;
};

const ARTIFACT_LABELS:Record<string,string> = {
  tailored_resume:'Tailored resume',
  cover_letter:'Cover letter',
  draft_answers:'Draft answers',
  follow_up:'Follow-up draft',
};

export function applicationKitManifestPath(profileId:string, applicationId:string) {
  return `/profiles/${encodeURIComponent(profileId)}/applications/${encodeURIComponent(applicationId)}/application-kit-manifest`;
}

export function applicationKitLatestManifestPath(profileId:string, applicationId:string) {
  return `/profiles/${encodeURIComponent(profileId)}/applications/${encodeURIComponent(applicationId)}/application-kit-manifests/latest`;
}

export function applicationKitManifestDownloadName(manifest:ApplicationKitManifest) {
  return `application-kit-manifest${manifest.manifest_version ? `-v${manifest.manifest_version}` : ''}.json`;
}

export function serializeApplicationKitManifest(manifest:ApplicationKitManifest) {
  return `${JSON.stringify(manifest, null, 2)}\n`;
}

export function downloadApplicationKitManifest(manifest:ApplicationKitManifest) {
  if (typeof document === 'undefined' || typeof URL === 'undefined' || typeof URL.createObjectURL !== 'function') return;
  const url = URL.createObjectURL(new Blob([serializeApplicationKitManifest(manifest)], { type: 'application/json' }));
  const link = document.createElement('a');
  link.href = url;
  link.download = applicationKitManifestDownloadName(manifest);
  link.click();
  URL.revokeObjectURL(url);
}

const REVIEW_STATE_LABELS:Record<string,string> = {
  missing_source: 'Missing source fact',
  foreign_source: 'Source fact belongs to another profile',
  stale_source: 'Source fact changed',
  pending_fact: 'Pending fact approval',
  unsupported_source: 'Unsupported source fact',
  unsupported: 'Unsupported artifact',
  unsupported_context: 'Unsupported context',
  foreign: 'Different profile or job',
  stale: 'Stale profile or job input',
  sensitive_review: 'Sensitive answer review required',
};

function reviewDetails(artifact:KitArtifact) {
  return Array.from(new Set((artifact.states ?? []).map(state => REVIEW_STATE_LABELS[state] ?? state)));
}

function describe(artifact:KitArtifact) {
  if (artifact.state === 'missing') return 'Not prepared yet (missing)';
  if (artifact.state === 'ready') return 'Ready for your review';
  return 'Needs your review';
}

export function ApplicationKitReviewView({manifest, error, loading, onPrepare, onDownload = downloadApplicationKitManifest}:{
  manifest:ApplicationKitManifest|null;
  error:string|null;
  loading:boolean;
  onPrepare:()=>void;
  onDownload?:(manifest:ApplicationKitManifest)=>void;
}) {
  return <section className="panel" aria-label="Application kit review">
    <h3>Application kit</h3>
    <p>Preparing the kit saves a versioned review manifest for the selected artifacts. It never generates documents, sends anything or submits an application.</p>
    <button type="button" onClick={onPrepare} disabled={loading}>
      {loading ? 'Preparing kit…' : 'Prepare kit for review'}
    </button>
    {error ? <p role="alert">{error}</p> : null}
    {manifest ? <>
      {manifest.manifest_version ? <p role="status">
        Saved kit version {manifest.manifest_version}{manifest.created_at ? ` · ${manifest.created_at}` : ''} · manifest {manifest.manifest_id.slice(0, 12)}…
      </p> : null}
      <p>{manifest.review_required ? 'Some items need your review before use.' : 'All items are ready for your review.'}</p>
      <ul aria-label="Kit items">
        {Object.entries(manifest.artifacts).map(([key, artifact]) => {
          const label = ARTIFACT_LABELS[key] ?? key;
          const details = reviewDetails(artifact);
          return <li key={key}>
            <strong>{label}</strong>: {describe(artifact)}
            {artifact.review_required && artifact.state !== 'missing' ? <span> (review required)</span> : null}
            {artifact.answers && artifact.answers.some(answer => answer.review_required)
              ? <span> · sensitive answers flagged for review</span> : null}
            {details.length > 0 ? <ul aria-label={`${label} review details`}>
              {details.map(detail => <li key={detail}>{detail}</li>)}
            </ul> : null}
            {artifact.answers && artifact.answers.length > 0 ? <ul aria-label={`${label} answer flags`}>
              {artifact.answers.map(answer => <li key={answer.answer_id}>
                {answer.review_required ? 'Sensitive answer — review required' : 'Reviewed export'} ({answer.answer_id})
              </li>)}
            </ul> : null}
          </li>;
        })}
      </ul>
      <p>Submission and sending are not authorized from this review.</p>
      {manifest.manifest_version ? <button type="button" onClick={() => onDownload(manifest)}>
        Download kit manifest
      </button> : null}
    </> : null}
  </section>;
}

export function ApplicationKitReview({profileId, applicationId}:{profileId:string; applicationId:string}) {
  const [manifest, setManifest] = useState<ApplicationKitManifest|null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string|null>(null);
  const requestSequence = useRef(0);

  useEffect(() => {
    const sequence = ++requestSequence.current;
    let active = true;
    api<ApplicationKitManifest>(applicationKitLatestManifestPath(profileId, applicationId))
      .then(result => {
        if (!active || requestSequence.current !== sequence) return;
        if (result.mode === 'PREPARATION_ONLY'
            && result.submission_authorized === false
            && result.send_authorized === false) setManifest(result);
      })
      .catch(() => { /* No persisted kit exists yet; Prepare remains available. */ });
    return () => { active = false; };
  }, [profileId, applicationId]);

  async function prepare() {
    const sequence = ++requestSequence.current;
    setLoading(true);
    setError(null);
    try {
      const result = await api<ApplicationKitManifest>(
        applicationKitManifestPath(profileId, applicationId), { method: 'POST' },
      );
      if (requestSequence.current !== sequence) return;
      if (result.mode !== 'PREPARATION_ONLY'
          || result.submission_authorized !== false
          || result.send_authorized !== false) {
        throw new Error('The prepared application kit did not preserve review-only safeguards.');
      }
      setManifest(result);
    } catch {
      if (requestSequence.current === sequence) {
        setError('The application kit could not be prepared. Try again.');
      }
    } finally {
      if (requestSequence.current === sequence) setLoading(false);
    }
  }

  return <ApplicationKitReviewView manifest={manifest} error={error} loading={loading} onPrepare={prepare}/>;
}
