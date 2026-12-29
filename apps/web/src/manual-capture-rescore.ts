const PAUSED_RESCORE_CODES = new Set([
  'AUTOMATION_DISCOVERY_DISABLED',
  'COMPANY_PAUSED',
]);

export function manualCaptureRescorePayload(
  base: Record<string, unknown>,
  companyId?: string | null,
): Record<string, unknown> {
  return {
    ...base,
    automatic_after_capture: true,
    ...(typeof companyId === 'string' && companyId ? { company_id: companyId } : {}),
  };
}

export function isPausedRescoreRefusal(error: unknown): boolean {
  if (!(error instanceof Error) || !('code' in error)) return false;
  const code = (error as { code?: unknown }).code;
  return typeof code === 'string' && PAUSED_RESCORE_CODES.has(code);
}

export async function startManualCaptureRescore(
  request: (path: string, init: RequestInit) => Promise<unknown>,
  base: Record<string, unknown>,
  companyId?: string | null,
): Promise<boolean> {
  try {
    await request('/matches', {
      method: 'POST',
      body: JSON.stringify(manualCaptureRescorePayload(base, companyId)),
    });
    return false;
  } catch (error) {
    return !isPausedRescoreRefusal(error);
  }
}
