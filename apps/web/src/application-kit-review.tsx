import { useState } from 'react';
import { api } from './api';

export type KitArtifact = {
  artifact_type:string;
  state:string;
  artifact_id?:string|null;
  version?:string|number|null;
  states?:string[];
  review_required:boolean;
  answers?:{answer_id:string;review_required:boolean}[];
};

export type ApplicationKitManifest = {
  manifest_id:string;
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

function describe(artifact:KitArtifact) {
  if (artifact.state === 'missing') return 'Not prepared yet';
  if (artifact.state === 'ready') return 'Ready for your review';
  return 'Needs your review';
}

export function ApplicationKitReviewView({manifest, error, loading, onPrepare}:{
  manifest:ApplicationKitManifest|null;
  error:string|null;
  loading:boolean;
  onPrepare:()=>void;
}) {
  return <section className="panel" aria-label="Application kit review">
    <h3>Application kit</h3>
    <p>Preparing the kit only assembles a review package. Nothing is saved, sent or submitted by MJobs.</p>
    <button type="button" onClick={onPrepare} disabled={loading}>
      {loading ? 'Preparing kit…' : 'Prepare kit for review'}
    </button>
    {error ? <p role="alert">{error}</p> : null}
    {manifest ? <>
      <p>{manifest.review_required ? 'Some items need your review before use.' : 'All items are ready for your review.'}</p>
      <ul aria-label="Kit items">
        {Object.entries(manifest.artifacts).map(([key, artifact]) => <li key={key}>
          <strong>{ARTIFACT_LABELS[key] ?? key}</strong>: {describe(artifact)}
          {artifact.review_required && artifact.state !== 'missing' ? <span> (review required)</span> : null}
          {artifact.answers && artifact.answers.some(answer => answer.review_required)
            ? <span> · sensitive answers flagged for review</span> : null}
        </li>)}
      </ul>
      <p>Submission and sending are not authorized from this review.</p>
    </> : null}
  </section>;
}

export function ApplicationKitReview({profileId, applicationId}:{profileId:string; applicationId:string}) {
  const [manifest, setManifest] = useState<ApplicationKitManifest|null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string|null>(null);

  async function prepare() {
    setLoading(true);
    setError(null);
    try {
      setManifest(await api<ApplicationKitManifest>(applicationKitManifestPath(profileId, applicationId)));
    } catch {
      setError('The application kit could not be prepared. Try again.');
    } finally {
      setLoading(false);
    }
  }

  return <ApplicationKitReviewView manifest={manifest} error={error} loading={loading} onPrepare={prepare}/>;
}
