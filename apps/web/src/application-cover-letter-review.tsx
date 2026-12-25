import React, {useEffect, useRef, useState} from 'react';
import {
  CoverLetterPreviewError, CoverLetterReviewPreviewCard, type CoverLetterPreviewApi,
  type CoverLetterPreviewLength, type CoverLetterPreviewStyle,
} from './cover-letter-review-preview';
import {CompanyClaimSources} from './company-claim-sources';
import {CompanyNameConfirmationPrompt} from './company-name-confirmation-prompt';
import {
  ApplicationCoverLetterError, createApplicationCoverLetterClient, readReviewedCoverLetter,
  type CoverLetterApplicationContext, type CoverLetterApplicationTarget,
  type CoverLetterApprovalDraft, type ReviewedCoverLetter,
} from './application-cover-letter-client';

type View = {
  context: CoverLetterApplicationContext; draft?: CoverLetterApprovalDraft;
  saved?: ReviewedCoverLetter; prepared?: boolean;
};
export type ApplicationCoverLetterReviewProps = CoverLetterApplicationTarget & {
  api: CoverLetterPreviewApi; disabled?: boolean;
  isCurrentSelection?: () => boolean; selectionVersion?: () => number;
  onDocumentChange?: (outcome: 'APPROVED'|'PREPARED', applicationId: string, version: number, selectionVersion: number) => void;
};

/** The selected application must already exist. Loading and previewing never approve
 * a document; approval and promotion each require their own deliberate action. */
export function ApplicationCoverLetterReview({profileId, applicationId, jobId, api,
  disabled = false, isCurrentSelection = () => true, selectionVersion = () => 0, onDocumentChange}: ApplicationCoverLetterReviewProps) {
  const scope = JSON.stringify([profileId, applicationId, jobId]);
  const activeScope = useRef(scope); activeScope.current = scope;
  const disabledRef = useRef(disabled); disabledRef.current = disabled;
  const sequence = useRef(0), inFlight = useRef(false);
  const [view, setView] = useState<View|null>(null);
  const [busy, setBusy] = useState(false), [error, setError] = useState('');
  const [errorCode, setErrorCode] = useState('');
  const [companyNameConfirmed, setCompanyNameConfirmed] = useState(false);
  const [reviewed, setReviewed] = useState(false);
  const [style, setStyle] = useState<CoverLetterPreviewStyle>('professional');
  const [length, setLength] = useState<CoverLetterPreviewLength>('NORMAL');
  const [viewScope, setViewScope] = useState(scope);
  const current = viewScope === scope ? view : null;
  useEffect(() => {
    sequence.current += 1; inFlight.current = false; setBusy(false); setView(null);
    setViewScope(scope); setReviewed(false); setError(''); setErrorCode('');
    setCompanyNameConfirmed(false);
    return () => {sequence.current += 1; inFlight.current = false;};
  }, [scope]);

  type Client = ReturnType<typeof createApplicationCoverLetterClient>;
  async function perform(operation: (client: Client) => Promise<{view: View; outcome?: 'APPROVED'|'PREPARED'}>) {
    if (inFlight.current || disabledRef.current || !isCurrentSelection()) return;
    const selectionReady = isCurrentSelection, readSelectionVersion = selectionVersion;
    const expectedSelectionVersion = readSelectionVersion();
    const rootSelectionIsCurrent = () => selectionReady() && readSelectionVersion() === expectedSelectionVersion;
    const call = ++sequence.current, selectedScope = scope;
    const selected = () => call === sequence.current && activeScope.current === selectedScope;
    inFlight.current = true; setBusy(true); setError(''); setReviewed(false);
    try {
      const client = createApplicationCoverLetterClient(api, {profileId, applicationId, jobId},
        () => selected() && !disabledRef.current && rootSelectionIsCurrent());
      const result = await operation(client);
      if (!selected() || disabledRef.current || !rootSelectionIsCurrent()) return;
      setViewScope(selectedScope); setView(result.view);
      if (result.outcome && result.view.saved) {
        onDocumentChange?.(result.outcome, applicationId, result.view.saved.version, expectedSelectionVersion);
      }
    } catch (failure) {
      if (selected()) {
        const code = typeof (failure as {code?:unknown})?.code === 'string'
          ? (failure as {code:string}).code : '';
        setErrorCode(code === 'COMPANY_UNVERIFIED' ? code : '');
        if (code === 'COMPANY_UNVERIFIED') setCompanyNameConfirmed(false);
        setError(failure instanceof ApplicationCoverLetterError || failure instanceof CoverLetterPreviewError
          ? failure.message
          : 'The cover letter status could not be confirmed. Reload saved status before continuing.');
      }
    } finally {
      if (selected()) {inFlight.current = false; setBusy(false);}
    }
  }
  function reload() {
    void perform(async client => {
      if (current?.saved && !current.prepared) {
        const result = await client.check(current.context, current.saved);
        return {view: {...current, prepared: result.status === 'PREPARED'},
          ...(result.status === 'PREPARED' ? {outcome: 'PREPARED' as const} : {})};
      }
      const context = await client.load();
      const saved = await readReviewedCoverLetter(context);
      return {view: {context, ...(saved ? {saved} : {})}};
    });
  }
  function generate() {
    if (!current || current.saved || error) return;
    void perform(async client => ({view: {context: current.context,
      draft: await client.preview(current.context, style, length)}}));
  }
  function approve() {
    if (!current?.draft || current.saved || !reviewed || error) return;
    const consent = reviewed;
    void perform(async client => ({view: {context: current.context,
      saved: await client.approve(current.context, current.draft!, consent)}, outcome: 'APPROVED'}));
  }
  function prepare() {
    if (!current?.saved || current.prepared || error) return;
    void perform(async client => {
      const result = await client.prepare(current.context, current.saved!, true);
      return {view: {...current, prepared: result.status === 'PREPARED'}, outcome: 'PREPARED'};
    });
  }
  const locked = busy || disabled || !isCurrentSelection();
  const omitCompanyUnverified = current?.context.omittedCoverLetter?.code === 'COVER_LETTER_COMPANY_UNVERIFIED';
  const showCompanyNamePrompt = !!current && !companyNameConfirmed
    && (omitCompanyUnverified || errorCode === 'COMPANY_UNVERIFIED');
  return <section className="panel" aria-label="Review cover letter for existing application">
    <h3>Review a cover letter for this application</h3>
    <p>Use the saved profile and job for this existing application. Approval saves a future document revision;
      Prepare is a separate step that makes the approved letter current.</p>
    <button type="button" disabled={locked} onClick={reload}>
      {current ? 'Check saved cover letter status' : 'Load cover letter review'}
    </button>
    {busy && <p role="status">Checking the selected application and its cover letter…</p>}
    {error && <p role="alert">{error}</p>}
    {showCompanyNamePrompt && current && <CompanyNameConfirmationPrompt profileId={profileId}
      jobId={jobId} company={current.context.company} api={api} disabled={locked}
      onConfirmed={() => {setCompanyNameConfirmed(true); setErrorCode(''); setError('');}}/>}
    {current && <>
      <p>Selected job: <strong>{current.context.jobTitle} at {current.context.company}</strong></p>
      {current.context.omittedCoverLetter && !companyNameConfirmed && <p role="alert" data-testid="cover-letter-omitted">
        No cover letter was prepared for this application. {current.context.omittedCoverLetter.reason}</p>}
      {companyNameConfirmed && current.context.omittedCoverLetter && <p role="status">
        Company name confirmed. Preview and approve the cover letter, then prepare it for this application.</p>}
      <p>Current application document revision: {current.prepared ? current.saved?.version : current.context.application.document_version}</p>
      {!current.saved && (!current.context.omittedCoverLetter || companyNameConfirmed) && <>
        <div className="toolbar">
          <label>Application cover letter style<select aria-label="Application cover letter style" value={style}
            disabled={locked || !!error} onChange={event => {
              setStyle(event.currentTarget.value as CoverLetterPreviewStyle); setReviewed(false);
              setView({context: current.context});
            }}>
            <option value="professional">Professional</option><option value="warm">Warm</option>
            <option value="technical">Technical</option><option value="direct">Direct</option>
            <option value="conversational">Conversational</option><option value="formal">Formal</option>
          </select></label>
          <label>Application cover letter length<select aria-label="Application cover letter length" value={length}
            disabled={locked || !!error} onChange={event => {
              setLength(event.currentTarget.value as CoverLetterPreviewLength); setReviewed(false);
              setView({context: current.context});
            }}>
            <option value="VERY_SHORT">Very short</option><option value="CONCISE">Concise</option>
            <option value="NORMAL">Normal</option><option value="DETAILED">Detailed</option>
          </select></label>
          <button type="button" disabled={locked || !!error} onClick={generate}>Preview letter for this application</button>
        </div>
        {current.draft && <>
          <CoverLetterReviewPreviewCard profileId={profileId} jobId={jobId}
            jobTitle={current.context.jobTitle} company={current.context.company}
            approvedFacts={current.context.facts} preview={current.draft.preview} approvalAvailable/>
          <label><input type="checkbox" checked={reviewed} disabled={locked || !!error}
            onChange={event => setReviewed(event.currentTarget.checked)}/>
            I reviewed this exact cover letter and its sources</label>
          <button type="button" disabled={locked || !!error || !reviewed} onClick={approve}>
            Approve this letter for a future revision
          </button>
        </>}
      </>}
      {current.saved && <section aria-label="Approved cover letter revision">
        <h4>Approved cover letter · revision {current.saved.version}</h4>
        <p>{current.prepared ? 'This exact approved letter is now in the current prepared revision.' :
          'The saved letter was verified from document history. It is not the current prepared revision yet.'}</p>
        <pre className="document-preview">{current.saved.text}</pre>
        {current.saved.companyClaims.length > 0 && <CompanyClaimSources claims={current.saved.companyClaims}
          sourceUrl={current.saved.companySourceUrl}/>}
        <details><summary>Saved revision identity</summary>
          <p>Document: {current.saved.documentId}</p><p>Reviewed preview checksum: {current.saved.previewSha256}</p>
        </details>
        {!current.prepared && <button type="button" disabled={locked || !!error} onClick={prepare}>
          Prepare application with this approved letter
        </button>}
      </section>}
    </>}
    <p className="safety">These actions preserve prior document revisions. They do not create an application, contact an employer, or submit anything.</p>
  </section>;
}
