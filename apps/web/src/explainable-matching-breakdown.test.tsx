// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import {
  ExplainableMatchingBreakdown,
  type MatchFactorItemView,
  type ScoreReconciliationView,
} from './explainable-matching-breakdown';

describe('ExplainableMatchingBreakdown', () => {
  // The canonical MJ-REQ-114 sample is a synthetic control: the ordinary
  // scoring producer persists nonnegative weighted contributions only.
  const syntheticPositiveFactors: MatchFactorItemView[] = [
    { points: 20, description: 'System Administrator title match', formatted_line: '+20 System Administrator title match' },
    { points: 12, description: 'Active Directory', formatted_line: '+12 Active Directory' },
    { points: 10, description: 'Windows Server', formatted_line: '+10 Windows Server' },
    { points: 8, description: 'PowerShell', formatted_line: '+8 PowerShell' },
    { points: 7, description: 'Microsoft 365', formatted_line: '+7 Microsoft 365' },
    { points: 6, description: 'VMware', formatted_line: '+6 VMware' },
    { points: 6, description: 'Remote US', formatted_line: '+6 Remote US' },
    { points: 5, description: 'salary range', formatted_line: '+5 salary range' },
    { points: 5, description: 'relevant infrastructure experience', formatted_line: '+5 relevant infrastructure experience' },
  ];

  const syntheticNegativeControlFactors: MatchFactorItemView[] = [
    { points: -5, description: "bachelor's preferred", formatted_line: "-5 bachelor's preferred" },
    { points: -3, description: 'Azure certification preferred', formatted_line: '-3 Azure certification preferred' },
  ];

  const syntheticReconciliation: ScoreReconciliationView = {
    saved_score: 91,
    signed_subtotal: 71,
    difference: 20,
    reason: 'signed contributions do not reproduce the saved score',
  };

  const syntheticFormattedText = `+20 System Administrator title match
+12 Active Directory
+10 Windows Server
+8 PowerShell
+7 Microsoft 365
+6 VMware
+6 Remote US
+5 salary range
+5 relevant infrastructure experience

-5 bachelor's preferred
-3 Azure certification preferred

Score: 91

Reconciliation: signed subtotal 71; saved score 91; difference 20 (signed contributions do not reproduce the saved score).`;

  // A live-shaped producer result: two nonnegative persisted contributions.
  const livePositiveFactors: MatchFactorItemView[] = [
    { points: 50, description: 'Skills', dimension: 'skills', formatted_line: '+50 Skills' },
    { points: 40, description: 'Ai Intensity', dimension: 'ai_intensity', formatted_line: '+40 Ai Intensity' },
  ];
  const liveFormattedText = '+50 Skills\n+40 Ai Intensity\n\nScore: 90';

  it('renders the synthetic canonical control with its signed rows and mismatch', () => {
    const html = renderToStaticMarkup(
      <ExplainableMatchingBreakdown
        positiveFactors={syntheticPositiveFactors}
        negativeFactors={syntheticNegativeControlFactors}
        totalScore={91}
        categoryLabel="Excellent Match"
        formattedText={syntheticFormattedText}
      />
    );

    expect(html).toContain('91/100');
    expect(html).toContain('Excellent Match');
    expect(html).toContain('+20');
    expect(html).toContain('System Administrator title match');
    expect(html).toContain('-5');
    expect(html).toContain("bachelor&#x27;s preferred");
    expect(html).toContain('-3');
    expect(html).toContain('Azure certification preferred');
    expect(html).toContain('Copy Summary');
    expect(html).toContain('View Canonical Text');
  });

  it('shows the signed subtotal and discloses the synthetic mismatch without inventing a factor', () => {
    const html = renderToStaticMarkup(
      <ExplainableMatchingBreakdown
        positiveFactors={syntheticPositiveFactors}
        negativeFactors={syntheticNegativeControlFactors}
        totalScore={91}
        categoryLabel="Excellent Match"
        formattedText={syntheticFormattedText}
      />
    );

    expect(html).toContain('Signed subtotal: 71');
    expect(html).toContain('Saved score: 91');
    expect(html).toContain('score-reconciliation');
    expect(html).toContain('Difference 20 is disclosed and is not attributed to any factor');
    expect(html).not.toContain('+91');
  });

  it('renders positive sum, negative sum, and signed subtotal summaries accurately', () => {
    const html = renderToStaticMarkup(
      <ExplainableMatchingBreakdown
        positiveFactors={syntheticPositiveFactors}
        negativeFactors={syntheticNegativeControlFactors}
        totalScore={91}
        categoryLabel="Excellent Match"
        formattedText={syntheticFormattedText}
      />
    );

    expect(html).toContain('+79 pts');
    expect(html).toContain('-8 pts');
    expect(html).toContain('Signed subtotal: 71');
  });

  it('uses neutral signed language and does not promise missing-preferred deductions for live output', () => {
    const html = renderToStaticMarkup(
      <ExplainableMatchingBreakdown
        positiveFactors={livePositiveFactors}
        negativeFactors={[]}
        totalScore={90}
        categoryLabel="Excellent Match"
        formattedText={liveFormattedText}
        signedSubtotal={90}
        state="READY"
      />
    );

    expect(html).toContain('signed persisted contributions');
    expect(html).toContain('POSITIVE SIGNED CONTRIBUTIONS (2)');
    expect(html).not.toMatch(/missing preferred/i);
    expect(html).not.toMatch(/deduction/i);
    expect(html).not.toMatch(/bonus/i);
    expect(html).not.toContain('NEGATIVE SIGNED CONTRIBUTIONS');
  });

  it('distinguishes an explicitly persisted negative value from live supported producer output', () => {
    const html = renderToStaticMarkup(
      <ExplainableMatchingBreakdown
        positiveFactors={livePositiveFactors}
        negativeFactors={syntheticNegativeControlFactors}
        totalScore={84}
        categoryLabel="Excellent Match"
        formattedText={liveFormattedText}
      />
    );

    expect(html).toContain('NEGATIVE SIGNED CONTRIBUTIONS (2)');
    expect(html).toContain('standard scoring producer emits nonnegative contributions');
    expect(html).not.toMatch(/missing preferred/i);
    expect(html).not.toMatch(/deduction/i);
  });

  it('surfaces unknown evidence without counting its points', () => {
    const unknown: MatchFactorItemView[] = [
      { points: 0, description: 'AI intensity', dimension: 'ai_intensity', unknown: true, formatted_line: 'UNKNOWN AI intensity' },
    ];
    const html = renderToStaticMarkup(
      <ExplainableMatchingBreakdown
        positiveFactors={[{ points: 40, description: 'Skills', formatted_line: '+40 Skills' }]}
        negativeFactors={[]}
        unknownFactors={unknown}
        totalScore={40}
        categoryLabel="Strong Match"
        formattedText={"+40 Skills\n\nUNKNOWN AI intensity\n\nScore: 40"}
        signedSubtotal={40}
        state="READY"
      />
    );

    expect(html).toContain('UNKNOWN EVIDENCE (1)');
    expect(html).toContain('not counted');
    expect(html).toContain('UNKNOWN');
    expect(html).toContain('AI intensity');
    expect(html).toContain('Signed subtotal: 40');
    expect(html).not.toContain('score-reconciliation');
  });

  it('renders an explicit unavailable state without inventing factors', () => {
    const html = renderToStaticMarkup(
      <ExplainableMatchingBreakdown
        positiveFactors={[]}
        negativeFactors={[]}
        totalScore={73}
        categoryLabel="Strong Match"
        formattedText={"Score: 73\n\nReconciliation: signed subtotal 0; saved score 73; difference 73 (the saved match snapshot has no scoring contributions)."}
        state="UNAVAILABLE"
        reconciliation={{
          saved_score: 73, signed_subtotal: 0, difference: 73,
          reason: 'the saved match snapshot has no scoring contributions',
        }}
      />
    );

    expect(html).toContain('breakdown-unavailable');
    expect(html).toContain('Signed match evidence is unavailable');
    expect(html).toContain('73/100');
    expect(html).not.toContain('POSITIVE SIGNED CONTRIBUTIONS');
    expect(html).not.toContain('NEGATIVE SIGNED CONTRIBUTIONS');
  });

  it('does not show a reconciliation notice when the signed subtotal matches the saved score', () => {
    const html = renderToStaticMarkup(
      <ExplainableMatchingBreakdown
        positiveFactors={livePositiveFactors}
        negativeFactors={[]}
        totalScore={90}
        categoryLabel="Excellent Match"
        formattedText={liveFormattedText}
        signedSubtotal={90}
        state="READY"
      />
    );

    expect(html).toContain('Signed subtotal: 90');
    expect(html).not.toContain('score-reconciliation');
  });

  it('copies only the actual nonnegative producer signs and never synthesizes a deduction', async () => {
    const writeText = vi.fn<(text: string) => Promise<void>>().mockResolvedValue(undefined);
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
    vi.stubGlobal('navigator', { clipboard: { writeText } });
    const container = document.createElement('div');
    const root = createRoot(container);
    try {
      await act(async () => {
        root.render(
          <ExplainableMatchingBreakdown
            positiveFactors={livePositiveFactors}
            negativeFactors={[]}
            totalScore={90}
            categoryLabel="Excellent Match"
            formattedText={liveFormattedText}
            signedSubtotal={90}
            state="READY"
          />,
        );
      });
      const copyBtn = Array.from(container.querySelectorAll('button')).find(
        element => element.textContent === 'Copy Summary',
      );
      expect(copyBtn).toBeDefined();
      await act(async () => {
        copyBtn?.click();
      });
      expect(writeText).toHaveBeenCalledTimes(1);
      expect(writeText).toHaveBeenCalledWith(liveFormattedText);
      expect(liveFormattedText.split('\n').some(line => /^-/.test(line))).toBe(false);
      expect(container.textContent).toContain('Copied!');
    } finally {
      await act(async () => {
        root.unmount();
      });
      vi.unstubAllGlobals();
    }
  });
});
