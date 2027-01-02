import React from 'react';
import { isSensitiveSavedAnswerQuestion } from './saved-answer-question-policy';
import {
  answerConfidenceAllowed,
  savedAnswerConfidence,
  type AnswerConfidenceTier,
  type AnswerTierThresholds,
} from './answer-matching';
import {
  selectApplicationAnswerSuggestion,
  type ApplicationAnswerAiDraft,
  type ApplicationAnswerMatchCandidate,
  type ApplicationAnswerMatchResponse,
  type ApplicationAnswerMatchScope,
  type ApplicationAnswerSelectionThresholds,
  type ApplicationAnswerSuggestionDraft,
} from './application-answer-matching-client';

export type ApplicationAnswerMatchingProps = {
  profileId: string;
  applicationId: string;
  question: string;
  response: ApplicationAnswerMatchResponse | null;
  minimumConfidence?: number;
  minimumMatchScore?: number;
  tierThresholds?: Partial<AnswerTierThresholds>;
  onFindMatches: () => void;
  onSelectDraft: (draft: ApplicationAnswerSuggestionDraft) => void;
  onUseGeneratedFactual?: (text: string) => void;
  loading?: boolean;
  error?: string | null;
  onRetry?: () => void;
  aiDraftStatus?: 'idle' | 'loading' | 'READY' | 'DISABLED' | 'UNAVAILABLE';
  aiDraft?: ApplicationAnswerAiDraft | null;
  aiDraftError?: string | null;
  onDraftWithAi?: () => void;
  onUseAiDraft?: (text: string) => void;
};

const methods: Record<ApplicationAnswerMatchCandidate['method'], string> = {
  EXACT_NORMALIZATION: 'Exact normalized match',
  FUZZY: 'Fuzzy match',
  CURATED_SEMANTIC: 'Curated semantic match',
};

const tierLabels: Record<AnswerConfidenceTier, string> = {
  EXACT_APPROVED: 'Exact approved',
  NORMALIZED_APPROVED: 'Normalized approved',
  STRONG_SEMANTIC: 'Strong semantic',
  FUZZY_APPROVED: 'Fuzzy approved',
  GENERATED_FACTUAL: 'Generated factual',
  UNKNOWN: 'Unknown',
};

const responseScopeMatches = (
  response: ApplicationAnswerMatchResponse,
  active: ApplicationAnswerMatchScope,
) => response.profile_id === active.profileId && response.application_id === active.applicationId &&
  response.question === active.question && response.scope.profileId === active.profileId &&
  response.scope.applicationId === active.applicationId && response.scope.question === active.question;

const isSelectableCandidate = (candidate: ApplicationAnswerMatchCandidate) =>
  candidate.verified && candidate.user_approved && candidate.confidence >= 80 && candidate.score >= 0.75 &&
  !isSensitiveSavedAnswerQuestion(candidate.question);

export function ApplicationAnswerMatching({
  profileId,
  applicationId,
  question,
  response,
  minimumConfidence,
  minimumMatchScore,
  tierThresholds,
  onFindMatches,
  onSelectDraft,
  onUseGeneratedFactual,
  loading = false,
  error = null,
  onRetry,
  aiDraftStatus,
  aiDraft = null,
  aiDraftError = null,
  onDraftWithAi,
  onUseAiDraft,
}: ApplicationAnswerMatchingProps) {
  const activeScope = { profileId, applicationId, question };
  const selectionThresholds: ApplicationAnswerSelectionThresholds = { minimumConfidence, minimumMatchScore, tierThresholds };
  const scopeMatches = response !== null && responseScopeMatches(response, activeScope);
  const candidates = scopeMatches
    ? response.candidates.filter(isSelectableCandidate)
    : [];

  const selectCandidate = (candidate: ApplicationAnswerMatchCandidate) => {
    if (!response || !scopeMatches) return;
    const selected = selectApplicationAnswerSuggestion(candidate, response.scope, activeScope, selectionThresholds);
    if (selected.ok) onSelectDraft(selected.draft);
  };

  const confidenceThreshold = Math.max(80, minimumConfidence ?? 80);
  const matchThreshold = Math.max(0.75, minimumMatchScore ?? 0.75);
  const selectionThresholdsValid = Number.isFinite(confidenceThreshold) && confidenceThreshold <= 100 &&
    Number.isFinite(matchThreshold) && matchThreshold <= 1;
  const candidateMeetsThresholds = (candidate: ApplicationAnswerMatchCandidate) =>
    selectionThresholdsValid && candidate.confidence >= confidenceThreshold && candidate.score >= matchThreshold &&
    answerConfidenceAllowed(savedAnswerConfidence({ method: candidate.method, score: candidate.score }), { tier_thresholds: tierThresholds });

  return <section aria-labelledby="application-answer-matching-heading">
    <h3 id="application-answer-matching-heading">Saved answer matches</h3>
    <p className="muted">
      Matches are suggestions based on saved questions. Review the source and answer for this application before using any text.
      Unreviewed draft: selecting one only adds draft text; it is not saved, approved, or sent.
    </p>
    <button type="button" aria-label="Find saved answer matches" disabled={loading || !profileId || !applicationId || !question.trim()} onClick={onFindMatches}>
      Find saved answer matches
    </button>
    {onDraftWithAi && <button type="button" aria-label="Draft answer with AI"
      disabled={loading || aiDraftStatus === 'loading' || !profileId || !applicationId || !question.trim()}
      onClick={onDraftWithAi}>
      Draft answer with AI
    </button>}

    {(aiDraftStatus || aiDraft || aiDraftError) && <section aria-label="AI answer draft">
      <h4>AI answer draft</h4>
      {aiDraftStatus === 'loading'
        ? <p role="status">Drafting an unreviewed answer from approved profile facts…</p>
        : aiDraftError
          ? <div role="alert"><p>{aiDraftError}</p></div>
          : aiDraftStatus === 'DISABLED'
            ? <p role="status">AI answer drafting is disabled for this profile. Reuse only approved saved answers.</p>
            : aiDraftStatus === 'UNAVAILABLE'
              ? <p role="status">No AI draft was generated. Review approved saved answers or write your own answer.</p>
              : aiDraftStatus === 'READY' && aiDraft
                ? <div>
                  <p className="muted">AI-generated draft based only on supplied approved facts. Not saved, approved, or submitted. Edit and review before use.</p>
                  <p><strong>Draft answer:</strong> {aiDraft.answer}</p>
                  <p><strong>Cited approved facts:</strong> {aiDraft.cited_fact_ids.join(', ')}</p>
                  <p><strong>Task:</strong> {aiDraft.task} · Provider: {aiDraft.provider} · Model: {aiDraft.model}</p>
                  <button type="button" aria-label="Use AI draft (review required)"
                    disabled={!onUseAiDraft}
                    onClick={() => aiDraft && onUseAiDraft?.(aiDraft.answer)}>
                    Use AI draft (review required)
                  </button>
                </div>
                : <p role="status">No AI draft is available.</p>}
    </section>}

    {loading
      ? <p role="status" aria-live="polite">Loading saved answer matches…</p>
      : error
        ? <div role="alert">
          <p>{error}</p>
          {onRetry && <button type="button" aria-label="Retry saved answer matches" onClick={onRetry}>
            Retry saved answer matches
          </button>}
        </div>
        : response !== null && !scopeMatches
          ? <div role="alert"><p>These matches could not be safely matched to this profile, application, and question. Run the lookup again.</p></div>
          : response !== null && candidates.length === 0
            ? <p className="muted">No eligible saved answer matches were found.</p>
            : response !== null
              ? <ol aria-label="Saved answer match candidates">
                {candidates.map((candidate, index) => {
                  const meetsThresholds = candidateMeetsThresholds(candidate);
                  const tier = savedAnswerConfidence({ method: candidate.method, score: candidate.score });
                  const thresholdNoteId = `answer-match-threshold-note-${index + 1}`;
                  return <li key={`${candidate.answer_id}-${index}`} aria-label={`Answer match ${index + 1}`}>
                  <h4>Rank {index + 1}</h4>
                  <p><strong>{methods[candidate.method]}</strong> · match score {Math.round(candidate.score * 100)}%</p>
                  <p><strong>Confidence tier:</strong> {tierLabels[candidate.confidence_tier ?? tier.tier]} · {Math.round((candidate.confidence_tier_score ?? tier.score) * 100)}% · {candidate.confidence_reason ?? tier.reason}</p>
                  <h5>Why it matched</h5>
                  <p>{candidate.explanation}</p>
                  <p>Matched against saved question: <q>{candidate.question}</q></p>
                  <p><strong>Suggested answer:</strong> {candidate.text}</p>
                  <p><strong>Source:</strong> {candidate.source}</p>
                  <p><strong>Confidence:</strong> {candidate.confidence}% (saved Answer Bank confidence)</p>
                  <p><strong>Approval status:</strong> Verified and approved for reuse</p>
                  {!meetsThresholds && <p id={thresholdNoteId}>This candidate does not meet the active saved-answer thresholds and cannot be selected.</p>}
                  <button
                    type="button"
                    aria-label={`Select answer as draft: ${candidate.text}`}
                    aria-describedby={!meetsThresholds ? thresholdNoteId : undefined}
                    disabled={!meetsThresholds}
                    onClick={() => selectCandidate(candidate)}
                  >
                    Select answer as draft
                  </button>
                </li>;
                })}
              </ol>
              : <p className="muted">Run a lookup to review matching saved answers for this question.</p>}
    {scopeMatches && response?.generated_factual?.generated && response.generated_factual.text &&
      <section aria-label="Generated factual suggestion">
        <h4>Generated factual suggestion</h4>
        <p className="muted">
          Built only from cited approved profile facts. This is a suggestion: it is not saved, approved, or filled until you review it for this application.
        </p>
        <p><strong>Suggested answer:</strong> {response.generated_factual.text}</p>
        <p><strong>Cited approved facts:</strong> {response.generated_factual.fact_ids.join(', ')}</p>
        <p><strong>Confidence tier:</strong> {tierLabels[response.generated_factual.answer_confidence.tier]} · {Math.round(response.generated_factual.answer_confidence.score * 100)}% · {response.generated_factual.answer_confidence.reason}</p>
        <button type="button" aria-label="Use generated factual suggestion (review required)"
          disabled={!onUseGeneratedFactual}
          onClick={() => response.generated_factual?.text && onUseGeneratedFactual?.(response.generated_factual.text)}>
          Use generated factual suggestion (review required)
        </button>
      </section>}
  </section>;
}
