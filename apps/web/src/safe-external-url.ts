/**
 * Client-side defence in depth for backend-supplied URLs that become `href`
 * values (MJ-REQ-172). Only credential-free http(s) URLs with a host are
 * returned; anything else (javascript:, data:, vbscript:, file:, relative or
 * malformed values, non-strings) yields null so the caller renders no link.
 */
export function safeExternalHref(value: unknown): string | null {
  if (typeof value !== 'string' || !value || value.length > 2048) return null;
  try {
    const parsed = new URL(value);
    if ((parsed.protocol !== 'https:' && parsed.protocol !== 'http:') || !parsed.hostname ||
        parsed.username || parsed.password) return null;
    return parsed.href;
  } catch {
    return null;
  }
}
