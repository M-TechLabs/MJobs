import { describe, expect, it } from 'vitest';
import { hasValidMatchScore, matchScoreReason } from './match-score-reason';

describe('matchScoreReason', () => {
  it('returns no reason for numeric scores, including a measured zero', () => {
    expect(matchScoreReason(91, null)).toBeNull();
    expect(matchScoreReason(0, { skill_evidence_coverage: {
      covered_weight: 0, possible_weight: 1, percentage: 0,
    } })).toBeNull();
    expect(hasValidMatchScore(0)).toBe(true);
    expect(hasValidMatchScore(100)).toBe(true);
    expect(hasValidMatchScore(-1)).toBe(false);
    expect(hasValidMatchScore(101)).toBe(false);
    expect(hasValidMatchScore(Number.NaN)).toBe(false);
  });

  it('distinguishes no detected skills from a not-yet-matched job', () => {
    const noSkills = matchScoreReason(null, {
      skill_evidence_coverage: {covered_weight: 0, possible_weight: 0, percentage: null},
      detected: [],
    });
    const notMatched = matchScoreReason(null, null);
    expect(noSkills).toEqual({
      code: 'NO_DETECTED_SKILLS',
      card: 'No detected skills',
      detail: 'No detected skills are available to compare.',
    });
    expect(notMatched).toEqual({
      code: 'NOT_MATCHED',
      card: 'Not matched yet — Refresh matches',
      detail: 'Unscored — refresh matches to calculate a score.',
    });
  });

  it('explains a saved match with a null score and no coverage component honestly', () => {
    expect(matchScoreReason(null, {})).toEqual({
      code: 'MATCH_INCOMPLETE',
      card: 'Match data incomplete — Refresh matches',
      detail: 'Unscored — this saved match has no score or skill coverage yet; refresh matches to recalculate.',
    });
    expect(matchScoreReason(null, {
      skill_evidence_coverage: {covered_weight: 10, possible_weight: 10, percentage: 100},
    })).toEqual({
      code: 'MATCH_INCOMPLETE',
      card: 'Match data incomplete — Refresh matches',
      detail: 'Unscored — this saved match has no numeric score; refresh matches to recalculate.',
    });
  });

  it('asks for a profile when no profile is selected', () => {
    expect(matchScoreReason(null, null, false)).toEqual({
      code: 'NO_PROFILE',
      card: 'Select a profile to score',
      detail: 'Unscored — select a profile and refresh matches to calculate a score.',
    });
  });
});
