export type MatchCategory = 'Exceptional' | 'Excellent' | 'Strong' | 'Possible' | 'Weak' | 'Poor';

export function matchCategory(score: number | null): MatchCategory | null {
  if (score === null || !Number.isFinite(score) || score < 0 || score > 100) return null;
  if (score >= 95) return 'Exceptional';
  if (score >= 85) return 'Excellent';
  if (score >= 75) return 'Strong';
  if (score >= 60) return 'Possible';
  if (score >= 40) return 'Weak';
  return 'Poor';
}

/** MJ-REQ-112 display form, e.g. `91/100 — Excellent Match`; mirrors services/matching/engine.py. */
export function formatMatchScore(score: number | null | undefined): string | null {
  if (typeof score !== 'number') return null;
  const category = matchCategory(score);
  if (!category) return null;
  let shown = Math.abs(score - Math.round(score)) < 0.05 ? String(Math.round(score)) : score.toFixed(1);
  // Rounding must not print a number that belongs to a higher band than the label.
  if (matchCategory(Number(shown)) !== category) shown = (Math.floor(score * 10) / 10).toFixed(1);
  return `${shown}/100 — ${category} Match`;
}
