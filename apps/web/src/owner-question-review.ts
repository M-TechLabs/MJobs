export type OwnerOrdinaryQuestionResult = {
  profile_id: string;
  profile_version: string;
  question_fingerprint: string;
  classification: 'ORDINARY' | 'REVIEWED_ORDINARY';
  changed: boolean;
};

/** Explicit owner-screen action: marks one exact question wording ordinary. */
export async function markQuestionOrdinaryFromOwnerScreen(
  request: typeof fetch,
  profileId: string,
  question: string,
  expectedProfileVersion: string,
): Promise<OwnerOrdinaryQuestionResult> {
  if (!profileId || !question.trim() || !expectedProfileVersion) {
    throw new Error('Reload the active profile before reviewing question wording.');
  }
  const response = await request(
    `/profiles/${encodeURIComponent(profileId)}/answer-question-reviews/ordinary`,
    {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-MJobs-Owner-Screen-Action': 'mark-question-ordinary',
      },
      body: JSON.stringify({
        question,
        expected_profile_version: expectedProfileVersion,
      }),
    },
  );
  let body: unknown = null;
  try { body = await response.json(); } catch { /* rejected below */ }
  if (!response.ok) {
    const detail = body && typeof body === 'object' && 'detail' in body
      ? (body as { detail: unknown }).detail : null;
    const code = detail && typeof detail === 'object' && 'code' in detail
      ? String((detail as { code: unknown }).code)
      : `HTTP_${response.status}`;
    throw Object.assign(new Error(code), { code, status: response.status });
  }
  if (!body || typeof body !== 'object' || Array.isArray(body)) {
    throw new Error('Question review returned an invalid response.');
  }
  const value = body as Record<string, unknown>;
  if (value.profile_id !== profileId
      || typeof value.profile_version !== 'string' || !value.profile_version
      || typeof value.question_fingerprint !== 'string' || !/^[a-f0-9]{64}$/.test(value.question_fingerprint)
      || !['ORDINARY', 'REVIEWED_ORDINARY'].includes(String(value.classification))
      || typeof value.changed !== 'boolean') {
    throw new Error('Question review did not match this exact profile wording.');
  }
  return value as OwnerOrdinaryQuestionResult;
}
