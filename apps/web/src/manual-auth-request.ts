const MANUAL_AUTH_OPEN_PATH = /^\/profiles\/[^/]+\/applications\/[^/]+\/manual-auth$/;

export const MANUAL_AUTH_STOPPED_ATTEMPT_MISSING =
  'The stopped attempt is unavailable. Reload the application before opening MOCK sign-in.';
export const MANUAL_AUTH_WINDOW_CHANGED =
  'The saved application changed before the manual window completed.';

export type ManualAuthApplicationReadback = {
  attempts?: { id?: string }[];
};

export function manualAuthApplicationPath(path: string): string | null {
  return MANUAL_AUTH_OPEN_PATH.test(path) ? path.slice(0, -'/manual-auth'.length) : null;
}

export function bindManualAuthOpenRequest(
  init: RequestInit | undefined,
  application: ManualAuthApplicationReadback,
): { init: RequestInit; expectedAttemptId: string } {
  const attemptId = application.attempts?.at(-1)?.id;
  if (typeof attemptId !== 'string' || !attemptId) {
    throw new Error(MANUAL_AUTH_STOPPED_ATTEMPT_MISSING);
  }
  return {
    init: {
      ...init,
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...init?.headers },
      body: JSON.stringify({ expected_attempt_id: attemptId }),
    },
    expectedAttemptId: attemptId,
  };
}

export function assertManualAuthWindowAttempt(result: unknown, expectedAttemptId: string): void {
  const record = result && typeof result === 'object' ? result as Record<string, unknown> : null;
  if (!record || record.attempt_id !== expectedAttemptId) {
    throw new Error(MANUAL_AUTH_WINDOW_CHANGED);
  }
}
