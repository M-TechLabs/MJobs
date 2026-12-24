import { describe, expect, it } from 'vitest';
import { formatMatchScore, matchCategory } from './match-category';

describe('matchCategory', () => {
  it.each([
    [0, 'Poor'],
    [38, 'Poor'],
    [39, 'Poor'],
    [40, 'Weak'],
    [41, 'Weak'],
    [59, 'Weak'],
    [60, 'Possible'],
    [61, 'Possible'],
    [74, 'Possible'],
    [75, 'Strong'],
    [76, 'Strong'],
    [84, 'Strong'],
    [85, 'Excellent'],
    [86, 'Excellent'],
    [94, 'Excellent'],
    [95, 'Exceptional'],
    [96, 'Exceptional'],
    [100, 'Exceptional'],
  ] as const)('categorizes score %i as %s', (score, category) => {
    expect(matchCategory(score)).toBe(category);
  });

  it('leaves an unscored job unclassified', () => {
    expect(matchCategory(null)).toBeNull();
  });

  it.each([-1, 101, Number.NaN, Number.POSITIVE_INFINITY])(
    'leaves invalid score %s unclassified', score => {
      expect(matchCategory(score)).toBeNull();
    },
  );
});

describe('formatMatchScore', () => {
  it.each([
    [91, '91/100 — Excellent Match'],
    [90.91, '90.9/100 — Excellent Match'],
    [84.62, '84.6/100 — Strong Match'],
    [84.25, '84.3/100 — Strong Match'],
    [84.99, '84.9/100 — Strong Match'],
    [94.96, '94.9/100 — Excellent Match'],
    [39.96, '39.9/100 — Poor Match'],
    [90.99, '91/100 — Excellent Match'],
    [0, '0/100 — Poor Match'],
    [100, '100/100 — Exceptional Match'],
  ] as const)('prints %s in the required form', (score, expected) => {
    expect(formatMatchScore(score)).toBe(expected);
  });

  it.each([null, undefined, -1, 101, Number.NaN])('prints nothing for %s', score => {
    expect(formatMatchScore(score)).toBeNull();
  });
});
