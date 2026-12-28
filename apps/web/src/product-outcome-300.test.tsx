import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import { OperationProgress, type OperationProgressRecord } from './operation-progress';

describe('saved product outcome readback', () => {
  it('explains a failed operation using only its safe category', () => {
    const failed = { operation_id: 'fixture', operation_type: 'PREPARE', entity_id: 'fixture',
      state: 'FAILED', error_category: 'NETWORK_ERROR', error: 'PRIVATE_SENTINEL' } as OperationProgressRecord;
    const html = renderToStaticMarkup(<OperationProgress operations={[failed]} recovered />);
    expect(html).toContain('The network connection failed.');
    expect(html).not.toContain('PRIVATE_SENTINEL');
    const unknown = renderToStaticMarkup(<OperationProgress operations={[
      { ...failed, error_category: 'PRIVATE_SENTINEL' } as OperationProgressRecord,
    ]} />);
    expect(unknown).not.toContain('PRIVATE_SENTINEL');
  });
});
