// @vitest-environment jsdom
import React from 'react';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { renderToStaticMarkup } from 'react-dom/server';
import { fireEvent, getByTestId } from '@testing-library/dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  AIStructuredOutputInspector,
  CANONICAL_SCHEMA_DEFINITIONS,
  SAMPLE_PAYLOADS,
} from './ai-structured-output-inspector';

const BACKEND_COMPANY_SUMMARY_SCHEMA_FIXTURE = {
  title: 'CompanySummaryResult',
  type: 'object',
  properties: {
    company_name: { type: 'string' },
    industry: { type: 'string' },
    summary: { type: 'string' },
    key_signals: { type: 'array', items: { type: 'string' } },
  },
  required: ['company_name', 'industry', 'summary', 'key_signals'],
  additionalProperties: false,
};

describe('AIStructuredOutputInspector Component', () => {
  it('renders section title and strict validation indicator', () => {
    const html = renderToStaticMarkup(<AIStructuredOutputInspector />);

    expect(html).toContain('Strict AI Output Schemas');
    expect(html).toContain('Strict Validation (Forbid Extra)');
    expect(html).toContain('additionalProperties: false');
  });

  it('renders schema selector tabs for all canonical schemas', () => {
    const html = renderToStaticMarkup(<AIStructuredOutputInspector />);

    expect(html).toContain('JobScoreResult');
    expect(html).toContain('RequirementClassificationResult');
    expect(html).toContain('CompanySummaryResult');
  });

  it('renders declared properties and required labels', () => {
    const html = renderToStaticMarkup(<AIStructuredOutputInspector />);

    expect(html).toContain('score');
    expect(html).toContain('category');
    expect(html).toContain('rationale');
    expect(html).toContain('REQUIRED');
  });

  it('renders sample loader buttons and validation action', () => {
    const html = renderToStaticMarkup(<AIStructuredOutputInspector />);

    expect(html).toContain('Load Valid');
    expect(html).toContain('Load Invalid');
    expect(html).toContain('Validate Untrusted Payload');
  });

  it('supports custom schema definitions', () => {
    const customSchemas = {
      custom_task: {
        title: 'CustomTaskResult',
        type: 'object',
        properties: {
          custom_id: { type: 'string', title: 'Custom ID' },
        },
        required: ['custom_id'],
        additionalProperties: false,
      },
    };
    const html = renderToStaticMarkup(<AIStructuredOutputInspector schemas={customSchemas} />);

    expect(html).toContain('CustomTaskResult');
    expect(html).toContain('custom_id');
  });

  it('mirrors the backend company_summary fixture schema including key_signals', () => {
    const schema = CANONICAL_SCHEMA_DEFINITIONS.company_summary;

    expect(schema.title).toBe(BACKEND_COMPANY_SUMMARY_SCHEMA_FIXTURE.title);
    expect(schema.type).toBe(BACKEND_COMPANY_SUMMARY_SCHEMA_FIXTURE.type);
    expect(schema.additionalProperties).toBe(
      BACKEND_COMPANY_SUMMARY_SCHEMA_FIXTURE.additionalProperties,
    );
    expect(Object.keys(schema.properties ?? {}).sort()).toEqual(
      Object.keys(BACKEND_COMPANY_SUMMARY_SCHEMA_FIXTURE.properties).sort(),
    );
    expect(schema.required).toEqual(BACKEND_COMPANY_SUMMARY_SCHEMA_FIXTURE.required);
    expect(schema.properties?.company_name?.type).toBe('string');
    expect(schema.properties?.industry?.type).toBe('string');
    expect(schema.properties?.summary?.type).toBe('string');
    expect(schema.properties?.key_signals?.type).toBe('array');
    expect(schema.properties?.key_signals?.items?.type).toBe('string');
  });

  it('provides a company_summary valid sample compatible with the fixture schema', () => {
    const schema = CANONICAL_SCHEMA_DEFINITIONS.company_summary;
    const sample = JSON.parse(SAMPLE_PAYLOADS.company_summary.valid);

    expect(Array.isArray(sample.key_signals)).toBe(true);
    expect(sample.key_signals.every((signal: unknown) => typeof signal === 'string')).toBe(true);
    expect(Object.keys(sample).sort()).toEqual(
      Object.keys(BACKEND_COMPANY_SUMMARY_SCHEMA_FIXTURE.properties).sort(),
    );
    expect(
      BACKEND_COMPANY_SUMMARY_SCHEMA_FIXTURE.required.filter(field => !(field in sample)),
    ).toEqual([]);
    expect(
      Object.keys(sample).filter(field => !Object.hasOwn(schema.properties ?? {}, field)),
    ).toEqual([]);
  });

  it('renders company_summary key_signals as required', () => {
    const html = renderToStaticMarkup(
      <AIStructuredOutputInspector
        schemas={{ company_summary: CANONICAL_SCHEMA_DEFINITIONS.company_summary }}
      />,
    );

    expect(html).toContain('key_signals');
    expect(html).toContain('(array)');
    expect(html).toContain('Required Fields: company_name, industry, summary, key_signals');
  });
});

describe('AIStructuredOutputInspector local company_summary validation', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
    container = document.createElement('div');
    document.body.append(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    vi.unstubAllGlobals();
  });

  async function renderCompanySummaryInspector() {
    await act(async () =>
      root.render(
        <AIStructuredOutputInspector
          schemas={{ company_summary: CANONICAL_SCHEMA_DEFINITIONS.company_summary }}
        />,
      ),
    );
    return {
      payloadInput: getByTestId(container, 'payload-input'),
      validateButton: getByTestId(container, 'validate-payload-btn'),
    };
  }

  async function validatePayload(
    payloadInput: HTMLElement,
    validateButton: HTMLElement,
    payloadText: string,
  ) {
    await act(async () => {
      fireEvent.change(payloadInput, { target: { value: payloadText } });
    });
    await act(async () => {
      fireEvent.click(validateButton);
    });
  }

  it('accepts fixture-compatible samples and rejects a payload missing key_signals', async () => {
    const { payloadInput, validateButton } = await renderCompanySummaryInspector();

    await act(async () => {
      fireEvent.click(validateButton);
    });
    expect(container.textContent).toContain('Schema Validation Passed');

    const { company_name, industry, summary } = JSON.parse(SAMPLE_PAYLOADS.company_summary.valid);
    await validatePayload(
      payloadInput,
      validateButton,
      JSON.stringify({ company_name, industry, summary }),
    );
    expect(container.textContent).toContain('Schema Validation Failed');

    await validatePayload(payloadInput, validateButton, SAMPLE_PAYLOADS.company_summary.valid);
    expect(container.textContent).toContain('Schema Validation Passed');
  });

  it('accepts valid string arrays for key_signals', async () => {
    const { payloadInput, validateButton } = await renderCompanySummaryInspector();
    const payload = JSON.parse(SAMPLE_PAYLOADS.company_summary.valid);

    await validatePayload(
      payloadInput,
      validateButton,
      JSON.stringify({ ...payload, key_signals: [] }),
    );
    expect(container.textContent).toContain('Schema Validation Passed');

    await validatePayload(
      payloadInput,
      validateButton,
      JSON.stringify({ ...payload, key_signals: ['Public careers page', 'Technology'] }),
    );
    expect(container.textContent).toContain('Schema Validation Passed');
  });

  it.each([
    ['a number', 7],
    ['a plain string', 'Public careers page'],
    ['an array with non-string elements', ['Public careers page', 7, null]],
  ])('rejects company_summary key_signals as %s', async (_label, keySignals) => {
    const { payloadInput, validateButton } = await renderCompanySummaryInspector();
    const { company_name, industry, summary } = JSON.parse(SAMPLE_PAYLOADS.company_summary.valid);

    await validatePayload(
      payloadInput,
      validateButton,
      JSON.stringify({ company_name, industry, summary, key_signals: keySignals }),
    );
    expect(container.textContent).toContain(
      'Schema Validation Failed [AI_STRUCTURED_OUTPUT_INVALID]: key_signals must be an array of strings.',
    );
    expect(container.textContent).not.toContain('Schema Validation Passed');
  });
});
