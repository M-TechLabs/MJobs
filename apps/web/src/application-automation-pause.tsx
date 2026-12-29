import { useEffect, useRef, useState } from 'react';
import { api } from './api';

type ControlState = {
  profile_id: string;
  application_id: string;
  paused: boolean;
  daily_limit: number;
  submission_enabled: false;
};
type Request = (path: string, init?: RequestInit) => Promise<unknown>;
type ScopedState = {
  scope: string;
  control: ControlState | null;
  loading: boolean;
  saving: boolean;
  error: string | null;
  notice: string | null;
};

const defaultRequest: Request = (path, init) => api<unknown>(path, init);

function endpoint(profileId: string, applicationId: string): string {
  return `/profiles/${encodeURIComponent(profileId)}/applications/${encodeURIComponent(applicationId)}/controlled-dry-run/controls`;
}

function parseControl(value: unknown, profileId: string, applicationId: string): ControlState {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    throw new Error('Invalid application automation control.');
  }
  const row = value as Record<string, unknown>;
  if (row.profile_id !== profileId || row.application_id !== applicationId ||
      typeof row.paused !== 'boolean' || !Number.isSafeInteger(row.daily_limit) ||
      (row.daily_limit as number) < 0 || (row.daily_limit as number) > 100 ||
      row.submission_enabled !== false) {
    throw new Error('Invalid application automation control.');
  }
  return row as ControlState;
}

export function ApplicationAutomationPauseControl({
  profileId, applicationId, disabled = false, request = defaultRequest,
}: {
  profileId: string;
  applicationId: string;
  disabled?: boolean;
  /** Optional request seam for deterministic UI tests; production uses the shared API client. */
  request?: Request;
}) {
  const scope = JSON.stringify([profileId, applicationId]);
  const currentScope = useRef(scope);
  currentScope.current = scope;
  const [state, setState] = useState<ScopedState | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    let active = true;
    setState({ scope, control: null, loading: true, saving: false, error: null, notice: null });
    void request(endpoint(profileId, applicationId), {
      method: 'GET', cache: 'no-store', signal: controller.signal,
    }).then(value => parseControl(value, profileId, applicationId)).then(control => {
      if (active && currentScope.current === scope) {
        setState({ scope, control, loading: false, saving: false, error: null, notice: null });
      }
    }).catch(() => {
      if (active && currentScope.current === scope) {
        setState({ scope, control: null, loading: false, saving: false,
          error: 'Application automation state could not be checked. Reload before changing it.', notice: null });
      }
    });
    return () => { active = false; controller.abort(); };
  }, [applicationId, profileId, request, scope]);

  const visible = state?.scope === scope ? state : null;

  async function toggle() {
    const current = visible;
    if (!current?.control || current.saving || disabled) return;
    setState({ ...current, saving: true, error: null, notice: null });
    try {
      const nextPaused = !current.control.paused;
      const path = endpoint(profileId, applicationId);
      const saved = parseControl(await request(path, {
        method: 'PUT',
        body: JSON.stringify({
          request_id: crypto.randomUUID(), paused: nextPaused,
          daily_limit: current.control.daily_limit,
        }),
      }), profileId, applicationId);
      if (saved.paused !== nextPaused || saved.daily_limit !== current.control.daily_limit) {
        throw new Error('Application automation state did not match the requested change.');
      }
      const readback = parseControl(await request(path, {
        method: 'GET', cache: 'no-store',
      }), profileId, applicationId);
      if (readback.paused !== saved.paused || readback.daily_limit !== saved.daily_limit) {
        throw new Error('Application automation state was not confirmed by readback.');
      }
      if (currentScope.current === scope) {
        setState({ scope, control: readback, loading: false, saving: false, error: null,
          notice: readback.paused ? 'Application automation paused.' : 'Application automation resumed.' });
      }
    } catch {
      if (currentScope.current === scope) {
        setState({ ...current, saving: false,
          error: 'Application automation change could not be confirmed. Check its saved state before retrying.',
          notice: null });
      }
    }
  }

  return <section className="panel" aria-label="Application automation pause">
    <h3>Application automation</h3>
    <p>Pause or resume automation for this application. Pausing keeps its saved work available to resume later.</p>
    {!visible && <p role="status">Checking application automation state…</p>}
    {visible?.loading && <p role="status">Checking application automation state…</p>}
    {visible?.control?.paused && <p role="status">This application is paused. Its saved work remains available.</p>}
    {visible?.control && <button type="button" disabled={disabled || visible.saving}
      onClick={() => void toggle()}>
      {visible.saving ? 'Saving application state…' : visible.control.paused ? 'Resume application' : 'Pause application'}
    </button>}
    {visible?.error && <p role="alert">{visible.error}</p>}
    {visible?.notice && <p role="status">{visible.notice}</p>}
  </section>;
}
