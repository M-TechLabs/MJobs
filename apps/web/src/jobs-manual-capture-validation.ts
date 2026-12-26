/** Client-side validation for the manual capture source-details JSON field. */
export function manualCaptureSourceDetailsError(value: string): string | null {
  let sourceDetails: unknown;
  try {
    sourceDetails = JSON.parse(value);
  } catch {
    return 'Other source fields must be valid JSON.';
  }
  if (!sourceDetails || typeof sourceDetails !== 'object' || Array.isArray(sourceDetails)) {
    return 'Other source fields must be a JSON object.';
  }
  return null;
}
