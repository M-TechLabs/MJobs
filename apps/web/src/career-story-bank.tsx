import React, { useRef, useState } from 'react';
import { Icon } from './icons';
import {
  Button,
  EmptyState,
  Field,
  LedgerSection,
  PageHeader,
  RecordCell,
  RecordHeader,
  RecordRow,
  RecordTable,
  SplitView,
  StatusChip,
} from './ui/components';
import './career-stories.css';

export type ApprovedCareerFact = {
  factId: string;
  kind: string;
  text: string;
  source: string;
  verified: boolean;
  userApproved: boolean;
};

export type CareerStoryRevision = {
  revisionId: string;
  revision: number;
  createdAt: string;
  title: string;
  situation: string;
  task: string;
  action: string;
  result: string;
  factIds: readonly string[];
  allowedUses: readonly string[];
  factFingerprints?: readonly { factId: string; fingerprint: string }[];
  provenance?: readonly string[];
  reviewStatus: 'PENDING' | 'APPROVED' | 'REJECTED';
  reviewedAt: string | null;
  unstructuredText?: string | null;
  staleFactIds?: readonly string[];
  isLatest?: boolean;
};

export type CareerStory = {
  storyId: string;
  revisions: readonly CareerStoryRevision[];
};

export type CareerStoryRevisionInput = {
  storyId: string | null;
  title: string;
  situation: string;
  task: string;
  action: string;
  result: string;
  factIds: string[];
  allowedUses: string[];
};

export type CareerStoryRevisionResult = {
  storyId: string;
  revision: CareerStoryRevision;
};

export type CareerStoryBankProps = {
  stories: readonly CareerStory[];
  approvedFacts: readonly ApprovedCareerFact[];
  onCreateRevision: (input: CareerStoryRevisionInput) => Promise<CareerStoryRevisionResult>;
  onReviewRevision: (storyId: string, revisionId: string) => Promise<CareerStoryRevision>;
};

type StoryDraft = Omit<CareerStoryRevisionInput, 'storyId'>;

const emptyDraft: StoryDraft = {
  title: '', situation: '', task: '', action: '', result: '', factIds: [], allowedUses: [],
};

export const CAREER_STORY_ALLOWED_USES = [
  { value: 'RESUME', label: 'Resume' },
  { value: 'COVER_LETTER', label: 'Cover letter' },
  { value: 'APPLICATION_ANSWER', label: 'Application answer' },
  { value: 'INTERVIEW_PREPARATION', label: 'Interview preparation' },
] as const;

const allowedUseValues = new Set<string>(CAREER_STORY_ALLOWED_USES.map(use => use.value));

export function isStoryRevisionReusable(
  revision: Pick<CareerStoryRevision, 'reviewedAt' | 'factIds' | 'allowedUses' | 'staleFactIds' | 'isLatest' | 'reviewStatus'>,
  approvedFacts: readonly ApprovedCareerFact[],
): boolean {
  if (revision.reviewStatus !== 'APPROVED' || !revision.reviewedAt || revision.factIds.length === 0 || revision.allowedUses.length === 0
    || revision.allowedUses.some(use => !allowedUseValues.has(use))
    || revision.isLatest !== true || !revision.staleFactIds || revision.staleFactIds.length > 0) return false;
  return revision.factIds.every(id => approvedFacts.some(fact => fact.factId === id && fact.verified && fact.userApproved));
}

export function isStoryDraftSaveReady(
  draft: Pick<CareerStoryRevisionInput, 'factIds' | 'allowedUses'>,
  approvedFacts: readonly ApprovedCareerFact[],
): boolean {
  const selectedApprovedIds = draft.factIds.filter(id => approvedFacts.some(fact => fact.factId === id && fact.verified && fact.userApproved));
  return selectedApprovedIds.length > 0
    && draft.allowedUses.length > 0
    && draft.allowedUses.every(use => allowedUseValues.has(use));
}

function latestRevision(story: CareerStory): CareerStoryRevision | null {
  return [...story.revisions].sort((a, b) => b.revision - a.revision)[0] || null;
}

function toDraft(revision: CareerStoryRevision): StoryDraft {
  return {
    title: revision.title,
    situation: revision.situation,
    task: revision.task,
    action: revision.action,
    result: revision.result,
    factIds: [...revision.factIds],
    allowedUses: [...revision.allowedUses],
  };
}

function sameStoryContent(left: CareerStoryRevision, right: CareerStoryRevision): boolean {
  return left.revisionId === right.revisionId
    && left.revision === right.revision
    && left.createdAt === right.createdAt
    && left.title === right.title
    && left.situation === right.situation
    && left.task === right.task
    && left.action === right.action
    && left.result === right.result
    && JSON.stringify(left.factIds) === JSON.stringify(right.factIds)
    && JSON.stringify(left.allowedUses) === JSON.stringify(right.allowedUses)
    && JSON.stringify(left.factFingerprints || []) === JSON.stringify(right.factFingerprints || [])
    && JSON.stringify(left.staleFactIds || []) === JSON.stringify(right.staleFactIds || [])
    && (left.unstructuredText || '') === (right.unstructuredText || '')
    && JSON.stringify(left.provenance || []) === JSON.stringify(right.provenance || []);
}

function reviewChipVariant(status: CareerStoryRevision['reviewStatus']): 'current' | 'stale' | 'degraded' {
  if (status === 'APPROVED') return 'current';
  if (status === 'REJECTED') return 'degraded';
  return 'stale';
}

function reviewChipIcon(status: CareerStoryRevision['reviewStatus']): 'check' | 'clock' | 'warning' {
  if (status === 'APPROVED') return 'check';
  if (status === 'REJECTED') return 'warning';
  return 'clock';
}

function reviewChipLabel(status: CareerStoryRevision['reviewStatus']): string {
  if (status === 'APPROVED') return 'Approved';
  if (status === 'REJECTED') return 'Rejected';
  return 'Pending';
}

export function CareerStoryBank({ stories: initialStories, approvedFacts, onCreateRevision, onReviewRevision }: CareerStoryBankProps) {
  const [stories, setStories] = useState<CareerStory[]>(() => initialStories.map(story => ({ ...story, revisions: [...story.revisions] })));
  const [selectedStoryId, setSelectedStoryId] = useState<string | null>(() => initialStories[0]?.storyId ?? null);
  const [draft, setDraft] = useState<StoryDraft>(() => {
    const revision = initialStories[0] ? latestRevision(initialStories[0]) : null;
    return revision ? toDraft(revision) : { ...emptyDraft, factIds: [] };
  });
  const [reviewConfirmations, setReviewConfirmations] = useState<Record<string, boolean>>({});
  const [saving, setSaving] = useState(false);
  const [reviewingRevisionId, setReviewingRevisionId] = useState<string | null>(null);
  const [error, setError] = useState('');
  const titleInputRef = useRef<HTMLInputElement>(null);
  const listRef = useRef<HTMLDivElement>(null);

  const selectedStory = stories.find(story => story.storyId === selectedStoryId) || null;
  const selectedLatest = selectedStory ? latestRevision(selectedStory) : null;
  const selectedLatestReusable = selectedLatest ? isStoryRevisionReusable(selectedLatest, approvedFacts) : false;
  const reusableFacts = approvedFacts.filter(fact => fact.verified && fact.userApproved);
  const canSaveDraft = isStoryDraftSaveReady(draft, approvedFacts);
  const currentStoryId = selectedStory?.storyId ?? null;
  const creatingNew = selectedStory === null;

  function startNewStory() {
    setSelectedStoryId(null);
    setDraft({ ...emptyDraft, factIds: [] });
    setError('');
    titleInputRef.current?.focus();
  }

  function startRevision(story: CareerStory, revision: CareerStoryRevision) {
    setSelectedStoryId(story.storyId);
    setDraft(toDraft(revision));
    setError('');
  }

  function handleListKeyDown(event: React.KeyboardEvent<HTMLDivElement>) {
    if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return;
    const buttons = Array.from(listRef.current?.querySelectorAll<HTMLButtonElement>('button.career-story-select-button') || []);
    if (!buttons.length) return;
    const currentIndex = buttons.findIndex(button => button === document.activeElement);
    if (currentIndex === -1) return;
    event.preventDefault();
    const nextIndex = event.key === 'Home'
      ? 0
      : event.key === 'End'
        ? buttons.length - 1
        : event.key === 'ArrowDown'
          ? Math.min(buttons.length - 1, currentIndex + 1)
          : Math.max(0, currentIndex - 1);
    buttons[nextIndex].focus();
  }

  async function saveRevision(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!draft.title.trim() || !draft.situation.trim() || !draft.task.trim() || !draft.action.trim() || !draft.result.trim()) {
      setError('Complete the title and all STAR fields before saving.');
      return;
    }
    if (!isStoryDraftSaveReady(draft, approvedFacts)) {
      setError('Select at least one allowed use and one currently verified, user-approved fact before saving.');
      return;
    }

    setSaving(true);
    setError('');
    try {
      const previousStory = selectedStory;
      const priorRevisions = previousStory?.revisions || [];
      const input: CareerStoryRevisionInput = {
        storyId: currentStoryId,
        title: draft.title.trim(),
        situation: draft.situation.trim(),
        task: draft.task.trim(),
        action: draft.action.trim(),
        result: draft.result.trim(),
        factIds: draft.factIds.filter(id => reusableFacts.some(fact => fact.factId === id)),
        allowedUses: [...draft.allowedUses],
      };
      const result = await onCreateRevision(input);
      const nextRevision = result.revision;
      const priorIds = new Set(priorRevisions.map(revision => revision.revisionId));
      const expectedNumber = Math.max(0, ...priorRevisions.map(revision => revision.revision)) + 1;
      const returnedFactIds = [...nextRevision.factIds].sort();
      const expectedFactIds = [...input.factIds].sort();
      if (!result.storyId || result.storyId !== (previousStory?.storyId || result.storyId)
        || !nextRevision.revisionId || priorIds.has(nextRevision.revisionId)
        || nextRevision.revision !== expectedNumber || nextRevision.reviewedAt !== null || nextRevision.reviewStatus !== 'PENDING'
        || nextRevision.title !== input.title || nextRevision.situation !== input.situation
        || nextRevision.task !== input.task || nextRevision.action !== input.action
        || nextRevision.result !== input.result || JSON.stringify(returnedFactIds) !== JSON.stringify(expectedFactIds)
        || JSON.stringify([...nextRevision.allowedUses].sort()) !== JSON.stringify([...input.allowedUses].sort())) {
        throw new Error('The save response did not confirm a new, unreviewed revision. Reload story history before trying again.');
      }

      const updatedStory: CareerStory = {
        storyId: result.storyId,
        revisions: [...priorRevisions, nextRevision],
      };
      setStories(previous => previousStory
        ? previous.map(story => story.storyId === previousStory.storyId ? updatedStory : story)
        : [...previous, updatedStory]);
      setSelectedStoryId(result.storyId);
      setReviewConfirmations(previous => ({ ...previous, [nextRevision.revisionId]: false }));
      setDraft(toDraft(nextRevision));
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : String(failure));
    } finally {
      setSaving(false);
    }
  }

  async function reviewRevision(story: CareerStory, revision: CareerStoryRevision) {
    setReviewingRevisionId(revision.revisionId);
    setError('');
    try {
      const reviewed = await onReviewRevision(story.storyId, revision.revisionId);
      if (!sameStoryContent(revision, reviewed) || !reviewed.reviewedAt || reviewed.reviewStatus !== 'APPROVED') {
        throw new Error('Review did not confirm this exact saved revision. It remains unavailable for reuse.');
      }
      setStories(previous => previous.map(item => item.storyId === story.storyId
        ? { ...item, revisions: item.revisions.map(itemRevision => itemRevision.revisionId === revision.revisionId ? reviewed : itemRevision) }
        : item));
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : String(failure));
    } finally {
      setReviewingRevisionId(null);
    }
  }

  function updateDraft(field: Exclude<keyof StoryDraft, 'factIds'>, value: string) {
    setDraft(previous => ({ ...previous, [field]: value }));
  }

  function updateFact(factId: string, checked: boolean) {
    setDraft(previous => ({
      ...previous,
      factIds: checked
        ? [...new Set([...previous.factIds, factId])]
        : previous.factIds.filter(id => id !== factId),
    }));
  }

  function updateAllowedUse(use: string, checked: boolean) {
    setDraft(previous => ({
      ...previous,
      allowedUses: checked
        ? [...new Set([...previous.allowedUses, use])]
        : previous.allowedUses.filter(value => value !== use),
    }));
  }

  const listPane = (
    <div className="career-stories-list-section" ref={listRef} onKeyDown={handleListKeyDown}>
      <div className="career-stories-list-head">
        <h3>Saved stories</h3>
        <span className="career-stories-count num">{stories.length} {stories.length === 1 ? 'story' : 'stories'}</span>
      </div>
      {stories.length ? (
        <div className="career-stories-table">
          <RecordTable label="Saved career stories">
            <RecordHeader columns={['Story', 'Revisions', 'Review']} />
            {stories.map(story => {
              const latest = latestRevision(story);
              if (!latest) return null;
              const selected = selectedStoryId === story.storyId;
              const reusable = isStoryRevisionReusable(latest, approvedFacts);
              const metaId = `career-story-reuse-${story.storyId}`;
              return (
                <RecordRow key={story.storyId} selected={selected}>
                  <RecordCell className="career-story-cell-title">
                    <button
                      type="button"
                      className="career-story-select-button"
                      aria-pressed={selected}
                      aria-describedby={metaId}
                      onClick={() => startRevision(story, latest)}
                    >
                      <strong>{latest.title}</strong>
                    </button>
                    <span id={metaId} className="career-story-select-meta">
                      {reusable ? 'Available for reuse' : 'Unavailable for reuse'}
                    </span>
                  </RecordCell>
                  <RecordCell className="career-story-cell-revisions">
                    <span className="num">{story.revisions.length} revision{story.revisions.length === 1 ? '' : 's'}</span>
                  </RecordCell>
                  <RecordCell className="career-story-cell-status">
                    <StatusChip variant={reviewChipVariant(latest.reviewStatus)} icon={reviewChipIcon(latest.reviewStatus)}>
                      {reviewChipLabel(latest.reviewStatus)}
                    </StatusChip>
                  </RecordCell>
                </RecordRow>
              );
            })}
          </RecordTable>
        </div>
      ) : (
        <EmptyState
          title="No career stories yet."
          reason="Write a user-authored STAR story and link it to verified, user-approved career facts."
          action={<Button type="button" variant="secondary" onClick={startNewStory}>Start a story</Button>}
        />
      )}
    </div>
  );

  const editorPane = (
    <form className="career-story-editor" onSubmit={event => void saveRevision(event)}>
      <div className="career-story-editor-head">
        <div className="career-story-editor-heading">
          <h3>{selectedStory ? `Edit ${draft.title || 'career story'} as a new revision` : 'New career story'}</h3>
          {selectedLatest && (
            <div className="career-story-editor-state" aria-label="Current saved revision state">
              <StatusChip variant={reviewChipVariant(selectedLatest.reviewStatus)} icon={reviewChipIcon(selectedLatest.reviewStatus)}>
                {reviewChipLabel(selectedLatest.reviewStatus)}
              </StatusChip>
              <StatusChip variant={selectedLatestReusable ? 'current' : 'attribute'} icon={selectedLatestReusable ? 'check' : undefined}>
                {selectedLatestReusable ? 'Available for reuse' : 'Unavailable for reuse'}
              </StatusChip>
            </div>
          )}
        </div>
        <p>A saved revision is unavailable for reuse until you review that exact revision.</p>
      </div>

      <Field id="career-story-title" label="Story title">
        <input
          ref={titleInputRef}
          aria-label="Story title"
          value={draft.title}
          maxLength={160}
          required
          onChange={event => updateDraft('title', event.target.value)}
        />
      </Field>

      <div className="career-story-star-grid">
        <Field id="career-story-situation" label="Situation">
          <textarea
            aria-label="Situation"
            value={draft.situation}
            maxLength={5000}
            required
            onChange={event => updateDraft('situation', event.target.value)}
          />
        </Field>
        <Field id="career-story-task" label="Task">
          <textarea
            aria-label="Task"
            value={draft.task}
            maxLength={5000}
            required
            onChange={event => updateDraft('task', event.target.value)}
          />
        </Field>
        <Field id="career-story-action" label="Action">
          <textarea
            aria-label="Action"
            value={draft.action}
            maxLength={10000}
            required
            onChange={event => updateDraft('action', event.target.value)}
          />
        </Field>
        <Field id="career-story-result" label="Result">
          <textarea
            aria-label="Result"
            value={draft.result}
            maxLength={5000}
            required
            onChange={event => updateDraft('result', event.target.value)}
          />
        </Field>
      </div>

      <fieldset className="career-story-fieldset">
        <legend>Link approved career facts</legend>
        <p className="career-story-fieldset-hint">Only verified, user-approved facts from your active profile can be linked.</p>
        <div className="career-story-check-list">
          {reusableFacts.length
            ? reusableFacts.map(fact => (
              <label key={fact.factId} className="career-story-check-item">
                <input
                  type="checkbox"
                  aria-label={`Link approved fact: ${fact.text}`}
                  checked={draft.factIds.includes(fact.factId)}
                  onChange={event => updateFact(fact.factId, event.target.checked)}
                />
                <span className="career-story-check-copy">
                  <span className="career-story-fact-tags">
                    <StatusChip variant="current" icon="check">FACT VERIFIED</StatusChip>
                    <StatusChip variant="current" icon="check">FACT USER-APPROVED</StatusChip>
                  </span>
                  <span className="career-story-fact-text"><strong>{fact.kind}:</strong> {fact.text}</span>
                  <small className="career-story-provenance-meta">Provenance: {fact.source}</small>
                </span>
              </label>
            ))
            : <p className="career-story-provenance-meta">No verified, user-approved career facts are available to link. Select a current approved fact before saving a story revision.</p>}
        </div>
      </fieldset>

      <fieldset className="career-story-fieldset">
        <legend>Allowed uses</legend>
        <p className="career-story-fieldset-hint">Choose at least one purpose. These permissions do not verify the story text.</p>
        <div className="career-story-check-grid">
          {CAREER_STORY_ALLOWED_USES.map(use => (
            <label key={use.value} className="career-story-check-item">
              <input
                type="checkbox"
                aria-label={`Allow use: ${use.label}`}
                checked={draft.allowedUses.includes(use.value)}
                onChange={event => updateAllowedUse(use.value, event.target.checked)}
              />
              <span>{use.label}</span>
            </label>
          ))}
        </div>
      </fieldset>

      {error && (
        <div className="career-story-inline-alert" role="alert">
          <Icon name="warning" size={16} />
          <p>{error}</p>
        </div>
      )}

      <div className="career-story-save-bar">
        {!canSaveDraft
          ? <p className="career-story-save-hint" role="status">Select at least one allowed use and one currently verified, user-approved fact before saving.</p>
          : <p className="career-story-save-hint">Saving creates a new pending revision for your review.</p>}
        <Button
          type="submit"
          variant={creatingNew ? 'secondary' : 'primary'}
          loading={saving}
          disabled={saving || !canSaveDraft}
        >
          {saving ? 'Saving revision…' : 'Save as new revision'}
        </Button>
      </div>
    </form>
  );

  return (
    <section className="career-stories-bank" aria-label="Career story bank">
      <PageHeader
        headingLevel={2}
        title="Career story bank"
        description="Save user-authored STAR stories linked to verified, user-approved facts. Each revision stays unavailable for reuse until you review that exact revision."
        action={
          <Button type="button" variant={creatingNew ? 'primary' : 'secondary'} onClick={startNewStory}>
            <Icon name="plus" size={16} />
            New career story
          </Button>
        }
      />

      <SplitView
        list={listPane}
        detail={editorPane}
        detailLabel={selectedStory ? `Edit ${draft.title || 'career story'}` : 'New career story'}
      />

      {selectedStory && (
        <LedgerSection
          title={`Revision history: ${latestRevision(selectedStory)?.title || ''}`}
          description="Immutable snapshots of this story. Confirm review on the exact revision before reusing it."
        >
          <section className="career-story-revisions-list" aria-label="Story revision history">
            {[...selectedStory.revisions].sort((a, b) => b.revision - a.revision).map(revision => {
              const linkedFacts = revision.factIds.map(id => approvedFacts.find(fact => fact.factId === id));
              const reusable = isStoryRevisionReusable(revision, approvedFacts);
              const isCurrentRevision = selectedLatest?.revisionId === revision.revisionId;
              return (
                <article
                  key={revision.revisionId}
                  className={`career-story-revision${isCurrentRevision ? ' is-current' : ''}`}
                  aria-label={`Revision ${revision.revision}`}
                >
                  <div className="career-story-revision-head">
                    <div>
                      <h3>Revision {revision.revision}: {revision.title}</h3>
                      <p className="career-story-revision-date">Saved <time>{revision.createdAt}</time></p>
                    </div>
                    <div className="career-story-revision-badges">
                      <StatusChip variant={reviewChipVariant(revision.reviewStatus)} icon={reviewChipIcon(revision.reviewStatus)}>
                        STORY REVIEW STATUS: {revision.reviewStatus}
                      </StatusChip>
                      <StatusChip variant={reusable ? 'current' : 'attribute'} icon={reusable ? 'check' : undefined}>
                        {reusable ? 'AVAILABLE FOR REUSE' : 'UNAVAILABLE FOR REUSE'}
                      </StatusChip>
                    </div>
                  </div>

                  {revision.reviewedAt && !reusable && (
                    <p className="career-story-revision-note" role="status">
                      This revision was reviewed, but it cannot be reused unless it is current, has an allowed use, and links only current verified, user-approved facts.
                    </p>
                  )}

                  <details className="career-story-revision-disclosure">
                    <summary>
                      <Icon name="chevron" size={16} className="career-story-disclosure-icon" />
                      <span className="career-story-disclosure-copy">
                        <span className="career-story-disclosure-title">Review story text, facts and sources</span>
                        <span className="career-story-disclosure-hint">
                          {revision.factIds.length} linked fact{revision.factIds.length === 1 ? '' : 's'} · {revision.allowedUses.length} allowed use{revision.allowedUses.length === 1 ? '' : 's'} · STAR fields, provenance and fingerprints
                        </span>
                      </span>
                    </summary>
                    <div className="career-story-revision-detail">
                      {(!revision.unstructuredText || revision.situation || revision.task || revision.action || revision.result) && (
                        <dl className="career-story-star-dl">
                          <div><dt>Situation</dt><dd>{revision.situation || '—'}</dd></div>
                          <div><dt>Task</dt><dd>{revision.task || '—'}</dd></div>
                          <div><dt>Action</dt><dd>{revision.action || '—'}</dd></div>
                          <div><dt>Result</dt><dd>{revision.result || '—'}</dd></div>
                        </dl>
                      )}

                      {revision.unstructuredText && (
                        <p className="career-story-legacy">
                          <strong>Legacy unstructured story text (not parsed as STAR fields):</strong> {revision.unstructuredText}
                        </p>
                      )}

                      <div className="career-story-facts-section">
                        <h4>Linked career facts and provenance</h4>
                        {linkedFacts.length ? (
                          <ul className="career-story-facts-list">
                            {linkedFacts.map((fact, index) => {
                              const factId = revision.factIds[index];
                              const isStale = revision.staleFactIds?.includes(factId);
                              const fingerprintEntry = revision.factFingerprints?.find(entry => entry.factId === factId);
                              return (
                                <li key={factId} className="career-story-fact-row">
                                  {fact ? (
                                    <>
                                      <div className="career-story-fact-tags">
                                        <StatusChip variant={fact.verified ? 'current' : 'degraded'} icon={fact.verified ? 'check' : 'warning'}>
                                          {fact.verified ? 'FACT VERIFIED' : 'FACT NOT VERIFIED'}
                                        </StatusChip>
                                        <StatusChip variant={fact.userApproved ? 'current' : 'stale'} icon={fact.userApproved ? 'check' : 'clock'}>
                                          {fact.userApproved ? 'FACT USER-APPROVED' : 'FACT NOT USER-APPROVED'}
                                        </StatusChip>
                                        {isStale && <StatusChip variant="stale" icon="warning">Stale link</StatusChip>}
                                      </div>
                                      {!fact.verified && (
                                        <span className="career-story-provenance-meta">This fact is not verified; its linked story text is not established as true.</span>
                                      )}
                                      {fact.verified && !fact.userApproved && (
                                        <span className="career-story-provenance-meta">This fact has not been approved for reuse.</span>
                                      )}
                                      {isStale && (
                                        <span className="career-story-provenance-meta">This fact changed after the saved revision; its link is stale.</span>
                                      )}
                                      <span className="career-story-fact-text"><strong>{fact.kind}:</strong> {fact.text}</span>
                                      <small className="career-story-provenance-meta">Provenance: {fact.source}</small>
                                      {fingerprintEntry && (
                                        <details className="career-story-fingerprint-details">
                                          <summary>Fact fingerprint</summary>
                                          <small className="career-story-fingerprint">Linked fact fingerprint: {fingerprintEntry.fingerprint}</small>
                                        </details>
                                      )}
                                    </>
                                  ) : (
                                    <>
                                      <div className="career-story-fact-tags">
                                        <StatusChip variant="degraded" icon="warning">FACT NOT CURRENTLY AVAILABLE</StatusChip>
                                      </div>
                                      <span className="career-story-provenance-meta">
                                        {factId} is missing from approved career facts. Its story text is not established as true.
                                      </span>
                                    </>
                                  )}
                                </li>
                              );
                            })}
                          </ul>
                        ) : (
                          <p className="career-story-provenance-meta">No approved career facts are linked to this revision.</p>
                        )}
                      </div>

                      <p className="career-story-meta-row">
                        <strong>Allowed uses:</strong> {revision.allowedUses.length ? revision.allowedUses.map(use => CAREER_STORY_ALLOWED_USES.find(option => option.value === use)?.label || 'Unknown use').join(', ') : 'None selected'}
                      </p>
                      {revision.provenance?.length ? (
                        <p className="career-story-meta-row">
                          <strong>Story provenance references:</strong> {revision.provenance.join('; ')}
                        </p>
                      ) : null}
                    </div>
                  </details>

                  <div className="career-story-review-bar">
                    {!revision.reviewedAt ? (
                      isCurrentRevision ? (
                        <label className="career-story-review-confirm">
                          <input
                            type="checkbox"
                            aria-label={`I reviewed Revision ${revision.revision} and confirm it is accurate`}
                            checked={reviewConfirmations[revision.revisionId] || false}
                            onChange={event => setReviewConfirmations(previous => ({ ...previous, [revision.revisionId]: event.target.checked }))}
                          />
                          <span>I reviewed this exact revision and confirm it is accurate.</span>
                        </label>
                      ) : (
                        <p className="career-story-provenance-meta" role="status">
                          Only the latest pending revision can be reviewed. Edit this revision to create a new pending version.
                        </p>
                      )
                    ) : (
                      <span className="career-story-provenance-meta">Reviewed <time>{revision.reviewedAt}</time></span>
                    )}
                    <div className="career-story-review-actions">
                      {!revision.reviewedAt && (
                        isCurrentRevision ? (
                          <Button
                            type="button"
                            variant="secondary"
                            loading={reviewingRevisionId === revision.revisionId}
                            disabled={!reviewConfirmations[revision.revisionId] || reviewingRevisionId === revision.revisionId}
                            onClick={() => void reviewRevision(selectedStory, revision)}
                          >
                            {reviewingRevisionId === revision.revisionId ? 'Reviewing revision…' : 'Review this revision'}
                          </Button>
                        ) : (
                          <Button
                            type="button"
                            variant="secondary"
                            disabled
                            title="Only the latest pending revision can be reviewed."
                          >
                            Review this revision
                          </Button>
                        )
                      )}
                      <Button type="button" variant="quiet" onClick={() => startRevision(selectedStory, revision)}>
                        Edit Revision {revision.revision} as new revision
                      </Button>
                    </div>
                  </div>
                </article>
              );
            })}
          </section>
        </LedgerSection>
      )}
    </section>
  );
}
