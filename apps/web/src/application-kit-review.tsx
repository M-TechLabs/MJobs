import { useEffect, useRef, useState } from 'react';
import { api, withRequestDeadline } from './api';

export type KitArtifact = {
  artifact_type:string;
  state:string;
  artifact_id?:string|null;
  version?:string|number|null;
  states?:string[];
  generation_error?:string;
  review_required:boolean;
  source_facts?:{fact_id:string;fingerprint:string}[];
  answers?:{answer_id:string;version?:string|number;review_required:boolean}[];
  profile_id?:string|null;
  profile_version?:string|null;
  job_id?:string|null;
  job_fingerprint?:string|null;
  sha256?:Record<string,string>|null;
};

export type ApplicationKitManifest = {
  manifest_id:string;
  identity_sha256?:string;
  manifest_version?:number;
  created_at?:string;
  application_id?:string;
  profile?:{id:string;version:string};
  job?:{id:string;fingerprint:string};
  review_required:boolean;
  mode:string;
  submission_authorized:false;
  send_authorized:false;
  artifacts:Record<string,KitArtifact>;
  invalid_artifacts?:string[];
};

type ArtifactDownloadFormat = 'pdf'|'docx'|'txt';

export type ApplicationKitArtifactDownload = {
  key:string;
  artifact_name:string;
  label:string;
  format:ArtifactDownloadFormat;
  mime:string;
  path:string;
  sha256:string;
  filename:string;
};

const ARTIFACT_LABELS:Record<string,string> = {
  tailored_resume:'Tailored resume',
  cover_letter:'Cover letter',
  draft_answers:'Draft answers',
  follow_up:'Follow-up draft',
};

const ARTIFACT_DOWNLOAD_SPECS:Record<string,{
  formats:readonly ArtifactDownloadFormat[];
  documentKind?:string;
}> = {
  tailored_resume:{formats:['pdf','docx','txt'], documentKind:'resume'},
  cover_letter:{formats:['pdf','docx','txt'], documentKind:'cover-letter'},
  draft_answers:{formats:['txt'], documentKind:'application-answer-export'},
  follow_up:{formats:['txt']},
};

const FORMAT_MIME:Record<ArtifactDownloadFormat,string> = {
  pdf:'application/pdf',
  docx:'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
  txt:'text/plain',
};

const SHA256_HEX = /^[0-9a-f]{64}$/;
const INVALID_ARTIFACT_DETAIL = 'Selected artifact failed integrity check';

function nonblank(value:unknown):value is string {
  return typeof value === 'string' && value.trim().length > 0;
}

function invalidArtifactNames(manifest:ApplicationKitManifest|null) {
  if (!manifest || !Array.isArray(manifest.invalid_artifacts)) return new Set<string>();
  return new Set(manifest.invalid_artifacts.filter(
    (name):name is string => typeof name === 'string' && name in ARTIFACT_LABELS));
}

function validArtifactVersion(value:unknown):value is string|number {
  return (typeof value === 'string' && value.trim().length > 0)
    || (typeof value === 'number' && Number.isSafeInteger(value) && value >= 1);
}

function safeFilenamePart(value:string|number):string {
  const part = String(value).replace(/[^a-zA-Z0-9._-]/g, '-').replace(/-+/g, '-').slice(0, 48);
  return part || 'artifact';
}

function manifestBinding(
  manifest:ApplicationKitManifest,
  profileId:string,
  applicationId:string,
):{profileVersion:string;jobId:string;jobFingerprint:string;manifestVersion:number}|null {
  if (!nonblank(profileId) || !nonblank(applicationId) || !nonblank(manifest.manifest_id)) return null;
  if (manifest.mode !== 'PREPARATION_ONLY'
      || manifest.submission_authorized !== false
      || manifest.send_authorized !== false) return null;
  if (manifest.application_id !== applicationId
      || !Number.isSafeInteger(manifest.manifest_version)
      || (manifest.manifest_version as number) < 1) return null;
  if (!manifest.profile || manifest.profile.id !== profileId
      || !nonblank(manifest.profile.version)) return null;
  if (!manifest.job || !nonblank(manifest.job.id)
      || !nonblank(manifest.job.fingerprint)) return null;
  return {
    profileVersion: manifest.profile.version,
    jobId: manifest.job.id,
    jobFingerprint: manifest.job.fingerprint,
    manifestVersion: manifest.manifest_version as number,
  };
}

/**
 * Return only artifacts explicitly bound to this exact manifest version,
 * application, profile and job snapshot with a supported format and digest.
 * Missing, stale, foreign, malformed or unsupported artifacts expose nothing.
 */
export function applicationKitArtifactDownloads(
  manifest:ApplicationKitManifest|null,
  profileId:string,
  applicationId:string,
):ApplicationKitArtifactDownload[] {
  if (!manifest || !manifest.artifacts || typeof manifest.artifacts !== 'object') return [];
  const binding = manifestBinding(manifest, profileId, applicationId);
  if (!binding) return [];
  const invalidArtifacts = invalidArtifactNames(manifest);
  const downloads:ApplicationKitArtifactDownload[] = [];
  for (const [name, artifact] of Object.entries(manifest.artifacts)) {
    const spec = ARTIFACT_DOWNLOAD_SPECS[name];
    const label = ARTIFACT_LABELS[name];
    if (!spec || !label || !artifact || typeof artifact !== 'object' || Array.isArray(artifact)) continue;
    if (invalidArtifacts.has(name)) continue;
    if (artifact.artifact_type !== name
        || (artifact.state !== 'ready' && artifact.state !== 'review_required')
        || (artifact.states ?? []).some(state => (
          state === 'stale' || state === 'foreign' || state === 'unsupported_context'
          || state === 'generation_failed'
        ))
        || !nonblank(artifact.artifact_id)
        || !validArtifactVersion(artifact.version)
        || artifact.profile_id !== profileId
        || artifact.profile_version !== binding.profileVersion
        || artifact.job_id !== binding.jobId
        || artifact.job_fingerprint !== binding.jobFingerprint
        || !artifact.sha256 || typeof artifact.sha256 !== 'object'
        || Array.isArray(artifact.sha256)) continue;
    for (const format of spec.formats) {
      const digest = artifact.sha256[format];
      if (typeof digest !== 'string' || !SHA256_HEX.test(digest)) continue;
      const path = spec.documentKind
        ? `/profiles/${encodeURIComponent(profileId)}/documents/${encodeURIComponent(artifact.artifact_id)}/${format}`
        : `/profiles/${encodeURIComponent(profileId)}/applications/${encodeURIComponent(applicationId)}/application-kit-manifests/${binding.manifestVersion}/follow-up`;
      const filename = spec.documentKind
        ? `${spec.documentKind}-v${safeFilenamePart(artifact.version)}.${format}`
        : `follow-up-kit-v${binding.manifestVersion}.txt`;
      downloads.push({
        key: `${name}:${format}`,
        artifact_name: name,
        label,
        format,
        mime: FORMAT_MIME[format],
        path,
        sha256: digest,
        filename,
      });
    }
  }
  return downloads;
}

async function sha256Hex(bytes:ArrayBuffer):Promise<string> {
  if (!globalThis.crypto?.subtle) {
    throw new Error('APPLICATION_KIT_ARTIFACT_HASH_UNAVAILABLE');
  }
  const digest = await globalThis.crypto.subtle.digest('SHA-256', bytes);
  return Array.from(new Uint8Array(digest),
    value => value.toString(16).padStart(2, '0')).join('');
}

/**
 * Download through the existing bounded same-origin client and verify the
 * response MIME, non-empty bytes and exact manifest SHA-256 before returning.
 */
export async function fetchApplicationKitArtifact(
  download:ApplicationKitArtifactDownload,
  fetcher:typeof fetch = globalThis.fetch,
  signal:AbortSignal|null = null,
):Promise<Blob> {
  return withRequestDeadline(async request => {
    const response = await request(download.path, {
      method: 'GET',
      headers: { Accept: download.mime },
    });
    if (!response.ok) throw new Error('APPLICATION_KIT_ARTIFACT_DOWNLOAD_FAILED');
    const mediaType = (response.headers.get('Content-Type') ?? '')
      .split(';', 1)[0].trim().toLowerCase();
    if (mediaType !== download.mime) {
      throw new Error('APPLICATION_KIT_ARTIFACT_MIME_MISMATCH');
    }
    const bytes = await response.arrayBuffer();
    if (!bytes || bytes.byteLength === 0) throw new Error('APPLICATION_KIT_ARTIFACT_EMPTY');
    if (await sha256Hex(bytes) !== download.sha256) {
      throw new Error('APPLICATION_KIT_ARTIFACT_HASH_MISMATCH');
    }
    return new Blob([bytes], { type: mediaType });
  }, fetcher, { signal });
}

export function saveApplicationKitArtifact(blob:Blob, filename:string) {
  if (typeof document === 'undefined' || typeof URL === 'undefined'
      || typeof URL.createObjectURL !== 'function') return;
  const href = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = href;
  link.download = filename;
  link.style.display = 'none';
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(href), 0);
}

function defaultFetchArtifact(
  download:ApplicationKitArtifactDownload,
  signal?:AbortSignal|null,
):Promise<Blob> {
  return fetchApplicationKitArtifact(download, globalThis.fetch, signal ?? null);
}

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
  generation_failed: 'Generation failed. Check your inputs and try again.',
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

export type KitAnswerBinding = {
  profileId:string;
  applicationId:string;
  jobId:string;
  profileVersion:string;
};

export type KitAnswerDraft = {
  question:string;
  text:string;
  answer_id?:string;
  reviewed:boolean;
  reviewedFor?:KitAnswerBinding;
};

function reviewedKitAnswers(drafts:readonly KitAnswerDraft[], binding:KitAnswerBinding|null) {
  if (!binding) return [];
  return drafts.flatMap(({question,text,answer_id,reviewed,reviewedFor}) => {
    if (reviewed !== true || !question.trim() || !text.trim()
        || reviewedFor?.profileId !== binding.profileId
        || reviewedFor.applicationId !== binding.applicationId
        || reviewedFor.jobId !== binding.jobId
        || reviewedFor.profileVersion !== binding.profileVersion) return [];
    return [{question, text, ...(answer_id ? {answer_id} : {}), reviewed:true}];
  });
}

function KitReviewedAnswerEditor({
  drafts, binding, bindingError, disabled, onAdd, onUpdate, onRemove,
}:{
  drafts:readonly KitAnswerDraft[];
  binding:KitAnswerBinding|null;
  bindingError:string|null;
  disabled:boolean;
  onAdd:()=>void;
  onUpdate:(index:number, patch:Partial<KitAnswerDraft>)=>void;
  onRemove:(index:number)=>void;
}) {
  return <section className="panel" aria-label="Kit reviewed answers">
    <h4>Reviewed answers for this kit</h4>
    <p className="muted">Add only answers you personally confirmed for this job and profile revision. Preparing the kit saves them as reviewed draft answers and never sends or submits anything.</p>
    {bindingError
      ? <p className="safety">{bindingError}</p>
      : !binding ? <p className="muted">The application revision is verified when a kit answer is added or the kit is prepared.</p> : null}
    {drafts.map((draft, index) => <div key={index} role="group" aria-label={`Kit answer ${index + 1}`}>
      <label>Kit question<textarea aria-label="Kit question" maxLength={2000} value={draft.question} disabled={disabled || !binding} onChange={event => onUpdate(index, {question:event.target.value, reviewed:false, reviewedFor:undefined})}/></label>
      <label>Kit answer<textarea aria-label="Kit answer" maxLength={10000} value={draft.text} disabled={disabled || !binding} onChange={event => onUpdate(index, {text:event.target.value, reviewed:false, reviewedFor:undefined})}/></label>
      <label className="consent"><input type="checkbox" checked={draft.reviewed} disabled={disabled || !binding || !draft.question.trim() || !draft.text.trim()} onChange={event => onUpdate(index, {reviewed:event.target.checked, reviewedFor:event.target.checked ? binding ?? undefined : undefined})}/> I reviewed this exact answer for this kit</label>
      <button type="button" disabled={disabled} onClick={() => onRemove(index)}>Remove kit answer</button>
    </div>)}
    <button type="button" disabled={disabled} onClick={onAdd}>Add kit answer</button>
  </section>;
}

export function ApplicationKitReviewView({
  manifest, error, loading, onPrepare, onDownload = downloadApplicationKitManifest,
  answerCount = 0,
  profileId = '', applicationId = '', onDownloadArtifact, downloadingKey = null, downloadError = null,
  readbackError = false, onRetryReadback,
}:{
  manifest:ApplicationKitManifest|null;
  error:string|null;
  loading:boolean;
  onPrepare:()=>void;
  answerCount?:number;
  onDownload?:(manifest:ApplicationKitManifest)=>void;
  profileId?:string;
  applicationId?:string;
  onDownloadArtifact?:(download:ApplicationKitArtifactDownload)=>void;
  downloadingKey?:string|null;
  downloadError?:string|null;
  readbackError?:boolean;
  onRetryReadback?:()=>void;
}) {
  const downloadsByArtifact = new Map<string,ApplicationKitArtifactDownload[]>();
  const invalidArtifacts = invalidArtifactNames(manifest);
  const hasInvalidArtifacts = invalidArtifacts.size > 0;
  for (const download of applicationKitArtifactDownloads(manifest, profileId, applicationId)) {
    const existing = downloadsByArtifact.get(download.artifact_name) ?? [];
    existing.push(download);
    downloadsByArtifact.set(download.artifact_name, existing);
  }
  return <section className="panel" aria-label="Application kit review">
    <h3>Application kit</h3>
    {answerCount > 0
      ? <p>Prepare will include {answerCount} reviewed {answerCount === 1 ? 'answer' : 'answers'} for this job and try to generate any missing resume or cover letter. Nothing will be sent or submitted.</p>
      : <p>Preparing the kit saves a versioned review manifest for the selected artifacts. It never generates documents, sends anything or submits an application.</p>}
    <button type="button" onClick={onPrepare} disabled={loading || !!downloadingKey}>
      {loading ? 'Preparing kit…' : 'Prepare kit for review'}
    </button>
    {error ? <p role="alert">{error}</p> : null}
    {readbackError ? <div><p role="alert">The saved application kit could not be loaded. Try again.</p>
      <button type="button" disabled={loading} onClick={onRetryReadback}>Retry loading saved kit</button></div> : null}
    {downloadError ? <p role="alert">{downloadError}</p> : null}
    {manifest ? <>
      {manifest.manifest_version ? <p role="status">
        Saved kit version {manifest.manifest_version}{manifest.created_at ? ` · ${manifest.created_at}` : ''} · manifest {manifest.manifest_id.slice(0, 12)}…
      </p> : null}
      <p>{manifest.review_required || hasInvalidArtifacts ? 'Some items need your review before use.' : 'All items are ready for your review.'}</p>
      <ul aria-label="Kit items">
        {Object.entries(manifest.artifacts).map(([key, artifact]) => {
          const label = ARTIFACT_LABELS[key] ?? key;
          const details = reviewDetails(artifact);
          const invalid = invalidArtifacts.has(key);
          const artifactDownloads = downloadsByArtifact.get(key) ?? [];
          return <li key={key}>
            <strong>{label}</strong>: {invalid ? INVALID_ARTIFACT_DETAIL : describe(artifact)}
            {(artifact.review_required || invalid) && artifact.state !== 'missing' ? <span> (review required)</span> : null}
            {artifact.answers && artifact.answers.some(answer => answer.review_required)
              ? <span> · sensitive answers flagged for review</span> : null}
            {details.length > 0 || invalid ? <ul aria-label={`${label} review details`}>
              {details.map(detail => <li key={detail}>{detail}</li>)}
              {invalid ? <li>{INVALID_ARTIFACT_DETAIL}</li> : null}
            </ul> : null}
            {artifact.answers && artifact.answers.length > 0 ? <ul aria-label={`${label} answer flags`}>
              {artifact.answers.map(answer => <li key={answer.answer_id}>
                {answer.review_required ? 'Sensitive answer — review required' : 'Reviewed export'} ({answer.answer_id})
              </li>)}
            </ul> : null}
            {artifactDownloads.length > 0 ? <div className="toolbar" role="group" aria-label={`${label} downloads`}>
              {artifactDownloads.map(download => <button key={download.key} type="button"
                disabled={loading || downloadingKey === download.key}
                onClick={() => onDownloadArtifact?.(download)}>
                Download {label} {download.format.toUpperCase()}
              </button>)}
            </div> : null}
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

export function ApplicationKitReview({
  profileId, applicationId, jobId, profileVersion, answerDrafts,
  fetchArtifact = defaultFetchArtifact,
  saveArtifact = saveApplicationKitArtifact,
}:{
  profileId:string;
  applicationId:string;
  jobId?:string;
  profileVersion?:string;
  answerDrafts?:readonly KitAnswerDraft[];
  fetchArtifact?:(download:ApplicationKitArtifactDownload, signal?:AbortSignal|null)=>Promise<Blob>;
  saveArtifact?:(blob:Blob, filename:string)=>void;
}) {
  const [manifest, setManifest] = useState<ApplicationKitManifest|null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string|null>(null);
  const [downloadError, setDownloadError] = useState<string|null>(null);
  const [downloadingKey, setDownloadingKey] = useState<string|null>(null);
  const [readbackError, setReadbackError] = useState(false);
  const [readbackAttempt, setReadbackAttempt] = useState(0);
  const [localDrafts, setLocalDrafts] = useState<KitAnswerDraft[]>([]);
  const [localBinding, setLocalBinding] = useState<{jobId:string;profileVersion:string}|null>(null);
  const [bindingError, setBindingError] = useState<string|null>(null);
  const [bindingLoading, setBindingLoading] = useState(false);
  const useExternalAnswers = answerDrafts !== undefined;
  const requestSequence = useRef(0);
  const downloadSequence = useRef(0);
  const bindingSequence = useRef(0);
  const bindingBusy = useRef(false);
  const currentSelection = useRef({profileId, applicationId, jobId, profileVersion});
  currentSelection.current = {profileId, applicationId, jobId, profileVersion};
  const manifestBindingKey = manifest
    ? `${profileId}:${applicationId}:${manifest.application_id ?? ''}:${manifest.manifest_version ?? ''}:${manifest.manifest_id}`
    : '';
  const currentManifestBinding = useRef(manifestBindingKey);
  currentManifestBinding.current = manifestBindingKey;

  useEffect(() => {
    setManifest(null);
    setError(null);
  }, [profileId, applicationId]);

  useEffect(() => {
    return () => { downloadSequence.current += 1; };
  }, [manifestBindingKey]);

  useEffect(() => {
    setDownloadError(null);
    setDownloadingKey(null);
  }, [manifestBindingKey]);

  useEffect(() => {
    bindingSequence.current += 1;
    bindingBusy.current = false;
    setBindingLoading(false);
    setLocalDrafts([]);
    setLocalBinding(null);
    setBindingError(null);
  }, [profileId, applicationId]);

  useEffect(() => {
    const sequence = ++requestSequence.current;
    let active = true;
    setLoading(false);
    setReadbackError(false);
    api<ApplicationKitManifest>(applicationKitLatestManifestPath(profileId, applicationId))
      .then(result => {
        if (!active || requestSequence.current !== sequence) return;
        if (result.mode === 'PREPARATION_ONLY'
            && result.submission_authorized === false
            && result.send_authorized === false) setManifest(result);
        else setReadbackError(true);
      })
      .catch((failure:unknown) => {
        if (!active || requestSequence.current !== sequence) return;
        const missing = typeof failure === 'object' && failure !== null
          && 'status' in failure && failure.status === 404
          && 'code' in failure && failure.code === 'APPLICATION_KIT_MANIFEST_NOT_FOUND';
        if (!missing) setReadbackError(true);
      });
    return () => { active = false; };
  }, [profileId, applicationId, readbackAttempt]);

  const binding:KitAnswerBinding|null = jobId && profileVersion
    ? {profileId, applicationId, jobId, profileVersion}
    : localBinding ? {profileId, applicationId, ...localBinding} : null;
  const selectedDrafts = useExternalAnswers ? (answerDrafts ?? []) : localDrafts;
  const answers = reviewedKitAnswers(selectedDrafts, binding);

  function selectionMatches(selection:{profileId:string;applicationId:string;jobId?:string;profileVersion?:string}) {
    return currentSelection.current.profileId === selection.profileId
      && currentSelection.current.applicationId === selection.applicationId
      && currentSelection.current.jobId === selection.jobId
      && currentSelection.current.profileVersion === selection.profileVersion;
  }

  async function loadLocalBinding():Promise<KitAnswerBinding|null> {
    if (jobId && profileVersion) return {profileId, applicationId, jobId, profileVersion};
    if (bindingBusy.current) return null;
    const sequence = ++bindingSequence.current;
    const selection = {...currentSelection.current};
    bindingBusy.current = true;
    setBindingLoading(true);
    try {
      try {
        const result = await api<{id?:string;job_id?:string;profile_version?:string}>(
          `/profiles/${encodeURIComponent(profileId)}/applications/${encodeURIComponent(applicationId)}`,
        );
        if (bindingSequence.current !== sequence || !selectionMatches(selection)) return null;
        if (result.id === applicationId && typeof result.job_id === 'string'
            && typeof result.profile_version === 'string') {
          const fresh = {jobId:result.job_id, profileVersion:result.profile_version};
          setLocalBinding(fresh);
          setBindingError(null);
          return {profileId, applicationId, ...fresh};
        }
      } catch { /* Fall through to the fixed unavailable message below. */ }
      if (bindingSequence.current !== sequence || !selectionMatches(selection)) return null;
      setLocalBinding(null);
      setBindingError('Application revision readback is unavailable. Reload the application before reviewing kit answers.');
      return null;
    } finally {
      finishBindingRead(sequence, selection);
    }
  }

  function finishBindingRead(sequence:number, selection:{profileId:string;applicationId:string;jobId?:string;profileVersion?:string}) {
    if (bindingSequence.current === sequence && selectionMatches(selection)) {
      bindingBusy.current = false;
      setBindingLoading(false);
    }
  }

  async function addLocalDraft() {
    const selection = {...currentSelection.current};
    if (!useExternalAnswers && !binding) {
      const loaded = await loadLocalBinding();
      if (!loaded) return;
    }
    if (!selectionMatches(selection)) return;
    setLocalDrafts(rows => [...rows, {question:'', text:'', reviewed:false}]);
  }

  async function prepare() {
    const sequence = ++requestSequence.current;
    const selection = {...currentSelection.current};
    const isCurrent = () => requestSequence.current === sequence
      && selectionMatches(selection);
    const baseManifestVersion = manifest?.manifest_version;
    const expectedManifestVersion = typeof baseManifestVersion === 'number'
      && Number.isSafeInteger(baseManifestVersion) && baseManifestVersion >= 1
      ? baseManifestVersion : undefined;
    const previousManifest = manifest;
    setLoading(true);
    setError(null);
    setReadbackError(false);
    try {
      let effectiveBinding = binding;
      let effectiveAnswers = answers;
      if (!useExternalAnswers && localDrafts.length) {
        let fresh:{jobId:string;profileVersion:string}|null = null;
        if (jobId && profileVersion) {
          fresh = {jobId, profileVersion};
        } else {
          try {
            const result = await api<{id?:string;job_id?:string;profile_version?:string}>(
              `/profiles/${encodeURIComponent(profileId)}/applications/${encodeURIComponent(applicationId)}`,
            );
            if (!isCurrent()) return;
            if (result.id === applicationId && typeof result.job_id === 'string'
                && typeof result.profile_version === 'string') {
              fresh = {jobId:result.job_id, profileVersion:result.profile_version};
            }
          } catch {
            if (!isCurrent()) return;
            fresh = null;
          }
        }
        if (!isCurrent()) return;
        if (!fresh) {
          setBindingError('Application revision readback is unavailable. Reload the application before reviewing kit answers.');
          setError('The application kit could not be prepared. Try again.');
          return;
        }
        setBindingError(null);
        const freshBinding = {profileId, applicationId, ...fresh};
        if (localBinding && (localBinding.jobId !== freshBinding.jobId
            || localBinding.profileVersion !== freshBinding.profileVersion)) {
          setLocalBinding(fresh);
          setLocalDrafts(rows => rows.map(row => ({...row, reviewed:false, reviewedFor:undefined})));
          setError('The application kit changed. Reload the application and review your answers again.');
          return;
        }
        if (!localBinding) setLocalBinding(fresh);
        effectiveBinding = freshBinding;
        effectiveAnswers = reviewedKitAnswers(localDrafts, effectiveBinding);
      }
      if (effectiveAnswers.length) setManifest(null);
      const result = await api<ApplicationKitManifest>(
        applicationKitManifestPath(profileId, applicationId), {
          method: 'POST',
          ...(effectiveAnswers.length ? { body: JSON.stringify({
            generate: true,
            ...(effectiveBinding?.profileVersion
              ? { expected_profile_version: effectiveBinding.profileVersion } : {}),
            ...(expectedManifestVersion !== undefined
              ? { expected_manifest_version: expectedManifestVersion } : {}),
            answers: effectiveAnswers,
          }) } : {}),
        },
      );
      if (!isCurrent()) return;
      if (result.mode !== 'PREPARATION_ONLY'
          || result.submission_authorized !== false
          || result.send_authorized !== false) {
        throw new Error('The prepared application kit did not preserve review-only safeguards.');
      }
      setManifest(result);
    } catch (problem) {
      if (!isCurrent()) return;
      const code = problem && typeof problem === 'object' && 'code' in problem
        ? problem.code : null;
      const changed = code === 'APPLICATION_KIT_INPUTS_CHANGED'
        || code === 'APPLICATION_KIT_MANIFEST_CHANGED';
      if (code === 'APPLICATION_KIT_MANIFEST_CHANGED') {
        let refreshed = previousManifest;
        try {
          const latest = await api<ApplicationKitManifest>(
            applicationKitLatestManifestPath(profileId, applicationId));
          if (!isCurrent()) return;
          if (latest.mode === 'PREPARATION_ONLY'
              && latest.submission_authorized === false
              && latest.send_authorized === false) {
            refreshed = latest;
          }
        } catch { /* Keep the last verified readback when refresh fails. */ }
        if (refreshed) setManifest(refreshed);
      }
      if (changed && !useExternalAnswers) {
        setLocalDrafts(rows => rows.map(row => ({...row, reviewed:false, reviewedFor:undefined})));
      }
      setError(changed
        ? 'The application kit changed. Reload the application and review your answers again.'
        : 'The application kit could not be prepared. Try again.');
    } finally {
      if (isCurrent()) setLoading(false);
    }
  }

  async function downloadArtifact(download:ApplicationKitArtifactDownload) {
    const binding = currentManifestBinding.current;
    if (!binding || downloadingKey) return;
    const sequence = ++downloadSequence.current;
    setDownloadError(null);
    setDownloadingKey(download.key);
    try {
      const blob = await fetchArtifact(download);
      if (downloadSequence.current !== sequence
          || currentManifestBinding.current !== binding) return;
      if (!(blob instanceof Blob) || blob.size === 0) {
        throw new Error('APPLICATION_KIT_ARTIFACT_EMPTY');
      }
      saveArtifact(blob, download.filename);
    } catch {
      if (downloadSequence.current === sequence
          && currentManifestBinding.current === binding) {
        setDownloadError(
          'The selected kit artifact could not be downloaded. No file was saved. Reload the kit and try again.',
        );
      }
    } finally {
      if (downloadSequence.current === sequence) setDownloadingKey(null);
    }
  }

  return <>
    <ApplicationKitReviewView manifest={manifest} error={error} loading={loading}
      onPrepare={prepare} profileId={profileId} applicationId={applicationId}
      answerCount={answers.length}
      readbackError={readbackError} onRetryReadback={() => setReadbackAttempt(attempt => attempt + 1)}
      onDownloadArtifact={download => void downloadArtifact(download)}
      downloadingKey={downloadingKey} downloadError={downloadError}/>
    {!useExternalAnswers && <KitReviewedAnswerEditor drafts={localDrafts} binding={binding}
      bindingError={bindingError} disabled={loading || !!downloadingKey || bindingLoading}
      onAdd={() => void addLocalDraft()}
      onUpdate={(index, patch) => setLocalDrafts(rows => rows.map(
        (row, position) => position === index ? {...row, ...patch} : row))}
      onRemove={index => setLocalDrafts(rows => rows.filter((_, position) => position !== index))}/>}
  </>;
}
