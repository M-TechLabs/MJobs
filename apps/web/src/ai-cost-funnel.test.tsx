import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import {
  AICostFunnelView,
  AIEvaluationUsageSummary,
  DEFAULT_COST_POLICY,
  validateCostPolicy,
  type AICostPolicyConfig,
} from './ai-cost-funnel';

describe('validateCostPolicy', () => {
  it('accepts valid default policy', () => {
    expect(validateCostPolicy(DEFAULT_COST_POLICY)).toBeNull();
  });

  it('rejects minimum score out of 0-100 range', () => {
    expect(validateCostPolicy({ ...DEFAULT_COST_POLICY, minimumScore: -1 })).toBe(
      'Minimum score threshold must be an integer between 0 and 100.',
    );
    expect(validateCostPolicy({ ...DEFAULT_COST_POLICY, minimumScore: 101 })).toBe(
      'Minimum score threshold must be an integer between 0 and 100.',
    );
  });

  it('rejects input candidate ceiling less than 1 or over 100k', () => {
    expect(validateCostPolicy({ ...DEFAULT_COST_POLICY, maxInputCandidates: 0 })).toBe(
      'Maximum input candidates must be between 1 and 100,000.',
    );
    expect(validateCostPolicy({ ...DEFAULT_COST_POLICY, maxInputCandidates: 100001 })).toBe(
      'Maximum input candidates must be between 1 and 100,000.',
    );
  });

  it('rejects document candidates exceeding AI candidates ceiling', () => {
    expect(
      validateCostPolicy({
        ...DEFAULT_COST_POLICY,
        maxAiCandidates: 50,
        maxDocumentCandidates: 60,
      }),
    ).toBe('Maximum document candidates cannot exceed the maximum AI candidate ceiling.');
  });
});

describe('AICostFunnelView Component', () => {
  const sampleMetrics = {
    receivedCount: 5000,
    uniqueCount: 4200,
    plausibleCount: 800,
    eligibleCount: 200,
    aiCandidateCount: 75,
    documentCandidateCount: 20,
  };

  it('renders all funnel stages and titles', () => {
    const html = renderToStaticMarkup(
      <AICostFunnelView policy={DEFAULT_COST_POLICY} currentMetrics={sampleMetrics} />,
    );

    expect(html).toContain('AI Candidate Cost Funnel');
    expect(html).toContain('1. Inbound Discovery');
    expect(html).toContain('2. Deterministic Deduplication');
    expect(html).toContain('3. Plausible Pre-Filters');
    expect(html).toContain('4. Deterministic Score Gate');
    expect(html).toContain('5. AI Candidate Evaluation');
    expect(html).toContain('6. Review-Gated Documents');
  });

  it('displays candidate metrics numbers for each stage', () => {
    const html = renderToStaticMarkup(
      <AICostFunnelView policy={DEFAULT_COST_POLICY} currentMetrics={sampleMetrics} />,
    );

    expect(html).toContain('5,000');
    expect(html).toContain('4,200');
    expect(html).toContain('800');
    expect(html).toContain('200');
    expect(html).toContain('75');
    expect(html).toContain('20');
  });

  it('displays threshold and cap badges', () => {
    const customPolicy: AICostPolicyConfig = {
      minimumScore: 85,
      maxInputCandidates: 3000,
      maxAiCandidates: 50,
      maxDocumentCandidates: 10,
    };
    const html = renderToStaticMarkup(<AICostFunnelView policy={customPolicy} />);

    expect(html).toContain('Threshold:');
    expect(html).toContain('85');
    expect(html).toContain('Cap:');
    expect(html).toContain('3,000');
    expect(html).toContain('50');
    expect(html).toContain('10');
  });

  it('renders threshold input controls and buttons', () => {
    const html = renderToStaticMarkup(<AICostFunnelView policy={DEFAULT_COST_POLICY} />);

    expect(html).toContain('min-score-input');
    expect(html).toContain('max-input-candidates');
    expect(html).toContain('max-ai-candidates');
    expect(html).toContain('max-doc-candidates');
    expect(html).toContain('save-funnel-policy-btn');
    expect(html).toContain('reset-funnel-policy-btn');
  });
});

describe('AIEvaluationUsageSummary', () => {
  it('distinguishes provider-reported complete zero usage from unknown usage', () => {
    const zero = renderToStaticMarkup(<AIEvaluationUsageSummary usage={{
      coverage: 'COMPLETED_EVALUATION_ATTEMPTS_ONLY', attempt_count: 1, sent_attempt_count: 1,
      fallback_attempt_count: 0, prompt_tokens: 0, completion_tokens: 0,
      token_provenance: 'COMPLETE', estimated_cost_usd: 0, cost_provenance: 'COMPLETE',
    }} />);
    expect(zero).toContain('Prompt tokens: 0');
    expect(zero).toContain('Completion tokens: 0');
    expect(zero).toContain('Estimated cost: $0.00');

    const unknown = renderToStaticMarkup(<AIEvaluationUsageSummary usage={{
      coverage: 'COMPLETED_EVALUATION_ATTEMPTS_ONLY', attempt_count: 1, sent_attempt_count: 1,
      fallback_attempt_count: 0, prompt_tokens: null, completion_tokens: null,
      token_provenance: 'INCOMPLETE', estimated_cost_usd: null, cost_provenance: 'INCOMPLETE',
    }} />);
    expect(unknown).toContain('Prompt tokens: unavailable');
    expect(unknown).toContain('Completion tokens: unavailable');
    expect(unknown).toContain('Estimated cost: unavailable');
  });

  it('renders complete per-run usage and keeps its completed-attempt scope visible', () => {
    const html = renderToStaticMarkup(<AIEvaluationUsageSummary usage={{
      coverage: 'COMPLETED_EVALUATION_ATTEMPTS_ONLY', attempt_count: 3,
      sent_attempt_count: 2, fallback_attempt_count: 1,
      prompt_tokens: 1200, completion_tokens: 300, token_provenance: 'COMPLETE',
      estimated_cost_usd: 0.012345, cost_provenance: 'COMPLETE',
    }} />);
    expect(html).toContain('Per-run completed evaluation attempts: 3');
    expect(html).toContain('Fallback attempts: 1');
    expect(html).toContain('Prompt tokens: 1,200');
    expect(html).toContain('Completion tokens: 300');
    expect(html).toContain('$0.012345');
  });

  it('keeps incomplete measurements and legacy runs explicit', () => {
    const incomplete = renderToStaticMarkup(<AIEvaluationUsageSummary usage={{
      coverage: 'COMPLETED_EVALUATION_ATTEMPTS_ONLY', attempt_count: 2, sent_attempt_count: 1,
      fallback_attempt_count: 0, prompt_tokens: null, completion_tokens: null,
      token_provenance: 'INCOMPLETE', estimated_cost_usd: null, cost_provenance: 'INCOMPLETE',
    }} />);
    expect(incomplete).toContain('Per-run completed evaluation attempts: 2');
    expect(incomplete).toContain('Prompt tokens: unavailable');
    expect(incomplete).toContain('Completion tokens: unavailable');
    expect(incomplete).toContain('Estimated cost: unavailable');

    const legacy = renderToStaticMarkup(<AIEvaluationUsageSummary />);
    expect(legacy).toContain('Per-run completed evaluation attempts: unavailable');
    expect(legacy).toContain('Fallback attempts: unavailable');
    expect(legacy).toContain('Prompt tokens: unavailable');
  });

  it('does not display malformed or unbounded values as measurements', () => {
    const html = renderToStaticMarkup(<AIEvaluationUsageSummary usage={{
      coverage: 'COMPLETED_EVALUATION_ATTEMPTS_ONLY', attempt_count: -1, fallback_attempt_count: 'many',
      prompt_tokens: NaN, completion_tokens: 1.5, token_provenance: 'COMPLETE',
      estimated_cost_usd: Infinity, cost_provenance: 'COMPLETE',
    }} />);
    expect(html).toContain('Per-run completed evaluation attempts: unavailable');
    expect(html).toContain('Fallback attempts: unavailable');
    expect(html).toContain('Prompt tokens: unavailable');
    expect(html).toContain('Estimated cost: unavailable');
  });

  it('does not show zero attempts for unrecorded calls', () => {
    const html = renderToStaticMarkup(<AIEvaluationUsageSummary usage={{
      coverage: 'COMPLETED_EVALUATION_ATTEMPTS_ONLY', unrecorded_calls: true,
      attempt_count: 0, fallback_attempt_count: 0,
      token_provenance: 'INCOMPLETE', cost_provenance: 'INCOMPLETE',
    }} />);
    expect(html).toContain('attempts: unavailable');
    expect(html).toContain('Fallback attempts: unavailable');
  });

  it('keeps usage with out-of-scope coverage unavailable', () => {
    const html = renderToStaticMarkup(<AIEvaluationUsageSummary usage={{
      coverage: 'WORKER_GLOBAL', attempt_count: 3, fallback_attempt_count: 1,
      prompt_tokens: 100, completion_tokens: 50, token_provenance: 'COMPLETE',
      estimated_cost_usd: 0.01, cost_provenance: 'COMPLETE',
    }} />);
    expect(html).toContain('Per-run completed evaluation attempts: unavailable');
    expect(html).toContain('Estimated cost: unavailable');
  });
});
