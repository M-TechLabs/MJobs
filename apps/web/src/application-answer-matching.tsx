import React from 'react';
import { isSensitiveSavedAnswerQuestion } from './saved-answer-question-policy';
import { isAutoReuseQuestion, isSafeAutoReuseAnswer } from './answer-matching';
import {
  selectApplicationAnswerSuggestion,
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
  onFindMatches: () => void;
  onSelectDraft: (draft: ApplicationAnswerSuggestionDraft) => void;
  /** Records the user's approval of this exact text for the current question. */
  onApprove?: (candidate: ApplicationAnswerMatchCandidate) => void;
  loading?: boolean;
  error?: string | null;
  onRetry?: () => void;
};

const methods: Record<ApplicationAnswerMatchCandidate['method'], string> = {
  EXACT_NORMALIZATION: 'Exact normalized match',
  FUZZY: 'Fuzzy match',
  CURATED_SEMANTIC: 'Curated semantic match',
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
  onFindMatches,
  onSelectDraft,
  onApprove,
  loading = false,
  error = null,
  onRetry,
}: ApplicationAnswerMatchingProps) {
  const activeScope = { profileId, applicationId, question };
  const selectionThresholds: ApplicationAnswerSelectionThresholds = { minimumConfidence, minimumMatchScore };
  const scopeMatches = response !== null && responseScopeMatches(response, activeScope);
  const candidates = scopeMatches
    ? response.candidates.filter(candidate=>isSelectableCandidate(candidate)&&
        isAutoReuseQuestion(question)&&isAutoReuseQuestion(candidate.question)&&
        isSafeAutoReuseAnswer(question,candidate.text)&&isSafeAutoReuseAnswer(candidate.question,candidate.text))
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
    selectionThresholdsValid && candidate.confidence >= confidenceThreshold && candidate.score >= matchThreshold;

  return <section aria-labelledby="application-answer-matching-heading">
    <h3 id="application-answer-matching-heading">Saved answer matches</h3>
    <p className="muted">
      Matches are suggestions based on saved questions. Review the source and answer for this application before using any text.
      Unreviewed draft: selecting one only adds draft text; it is not saved, approved, or sent.
    </p>
    <button type="button" aria-label="Find saved answer matches" disabled={loading || !profileId || !applicationId || !question.trim()} onClick={onFindMatches}>
      Find saved answer matches
    </button>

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
            ? <><p className="muted">No eligible saved answer matches were found.</p>{response.answer_confidence&&<p className="muted">Confidence: {response.answer_confidence.tier} · {Math.round(response.answer_confidence.score*100)}% · {response.answer_confidence.reason}</p>}</>
            : response !== null
              ? <ol aria-label="Saved answer match candidates">
                {candidates.map((candidate, index) => {
                  const meetsThresholds = candidateMeetsThresholds(candidate);
                  const thresholdNoteId = `answer-match-threshold-note-${index + 1}`;
                  return <li key={`${candidate.answer_id}-${index}`} aria-label={`Answer match ${index + 1}`}>
                  <h4>Rank {index + 1}</h4>
                  <p><strong>{methods[candidate.method]}</strong> · match score {Math.round(candidate.score * 100)}%</p>
                  {candidate.confidence_tier&&<p><strong>Confidence tier:</strong> {candidate.confidence_tier}{candidate.confidence_reason?` · ${candidate.confidence_reason}`:''}</p>}
                  <h5>Why it matched</h5>
                  <p>{candidate.explanation}</p>
                  <p>Matched against saved question: <q>{candidate.question}</q></p>
                  <p><strong>Suggested answer:</strong> {candidate.text}</p>
                  <p><strong>Source:</strong> {candidate.source}</p>
                  <p><strong>Confidence:</strong> {candidate.confidence}% (saved Answer Bank confidence)</p>
                  <p><strong>Approval status:</strong> {candidate.approved
                    ? 'You approved this exact answer for this question'
                    : 'Not yet approved for this question'}</p>
                  {!candidate.approved && onApprove && <button
                    type="button"
                    aria-label={`Approve this exact answer: ${candidate.text}`}
                    onClick={() => onApprove(candidate)}
                  >
                    Approve this exact answer for this question
                  </button>}
                  {!meetsThresholds && <p id={thresholdNoteId}>This candidate does not meet the active saved-answer thresholds and cannot be selected.</p>}
                  <button
                    type="button"
                    aria-label={`Select answer as draft: ${candidate.text}`}
                    aria-describedby={!meetsThresholds ? thresholdNoteId : undefined}
                    disabled={!meetsThresholds || candidate.approved !== true}
                    onClick={() => selectCandidate(candidate)}
                  >
                    Select answer as draft
                  </button>
                </li>;
                })}
              </ol>
              : <p className="muted">Run a lookup to review matching saved answers for this question.</p>}
  </section>;
}
