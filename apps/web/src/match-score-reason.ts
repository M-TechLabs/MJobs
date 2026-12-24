export type MatchEvidenceCoverage = {
  covered_weight: number;
  possible_weight: number;
  percentage: number | null;
};

export type MatchComponents = {
  method?: string;
  matched?: string[];
  detected?: string[];
  limitation?: string;
  skill_evidence_coverage?: MatchEvidenceCoverage;
};

export type MatchScoreReasonCode =
  | 'NO_PROFILE'
  | 'NOT_MATCHED'
  | 'NO_DETECTED_SKILLS'
  | 'MATCH_INCOMPLETE';

export type MatchScoreReason = {
  code: MatchScoreReasonCode;
  card: string;
  detail: string;
};

export type MatchComponentsInput =
  | MatchComponents
  | Record<string, unknown>
  | null
  | undefined;

export function hasValidMatchScore(score: number | null | undefined): score is number {
  return typeof score === 'number' && Number.isFinite(score) && score >= 0 && score <= 100;
}

/**
 * Explain an unscored job without inventing a number. A missing saved match is
 * distinct from a saved match with no detected skills, and from a saved match
 * that lacks scoring components (for example legacy or partial match data).
 */
export function matchScoreReason(
  score: number | null | undefined,
  components: MatchComponentsInput,
  profileSelected = true,
): MatchScoreReason | null {
  if (hasValidMatchScore(score)) return null;
  const saved = components && typeof components === 'object'
    ? components as MatchComponents : null;
  if (!saved) {
    if (!profileSelected) {
      return {
        code: 'NO_PROFILE',
        card: 'Select a profile to score',
        detail: 'Unscored — select a profile and refresh matches to calculate a score.',
      };
    }
    return {
      code: 'NOT_MATCHED',
      card: 'Not matched yet — Refresh matches',
      detail: 'Unscored — refresh matches to calculate a score.',
    };
  }
  const coverage = saved.skill_evidence_coverage;
  if (coverage && typeof coverage.possible_weight === 'number' && coverage.possible_weight <= 0) {
    return {
      code: 'NO_DETECTED_SKILLS',
      card: 'No detected skills',
      detail: 'No detected skills are available to compare.',
    };
  }
  return {
    code: 'MATCH_INCOMPLETE',
    card: 'Match data incomplete — Refresh matches',
    detail: coverage
      ? 'Unscored — this saved match has no numeric score; refresh matches to recalculate.'
      : 'Unscored — this saved match has no score or skill coverage yet; refresh matches to recalculate.',
  };
}
