import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AutomationScreen, type AutomationScreenProps } from './automation-screen';
import {
  COMPANY_PAUSE_REVISION_CONFLICT,
  companyPauseErrorInfo,
  defaultCompanyPauseRequest,
  readCompanyPause,
  writeCompanyPause,
  type CompanyPauseRequest,
} from './company-pause-client';

type PendingCompanyPauseWrite = {
  done: Promise<void>;
  settle: () => void;
};

// A shared company write stays pending across route remounts within the same
// browser client/session. The WeakMap keys the lifetime by the injected request
// identity, and each entry is keyed by authoritative company_id only, so no
// profile, applicant, or cross-client state is retained.
const pendingWritesByClient = new WeakMap<
  CompanyPauseRequest,
  Map<string, PendingCompanyPauseWrite>
>();

function pendingMapFor(request: CompanyPauseRequest): Map<string, PendingCompanyPauseWrite> {
  let map = pendingWritesByClient.get(request);
  if (!map) {
    map = new Map();
    pendingWritesByClient.set(request, map);
  }
  return map;
}

function pendingCompanyPauseWrite(
  request: CompanyPauseRequest,
  companyId: string,
): PendingCompanyPauseWrite | undefined {
  return pendingWritesByClient.get(request)?.get(companyId);
}

function beginCompanyPauseWrite(
  request: CompanyPauseRequest,
  companyId: string,
): PendingCompanyPauseWrite | null {
  const map = pendingMapFor(request);
  if (map.has(companyId)) return null;
  let resolveDone!: () => void;
  const done = new Promise<void>(resolve => { resolveDone = resolve; });
  let settled = false;
  let entry: PendingCompanyPauseWrite;
  entry = {
    done,
    settle: () => {
      if (settled) return;
      settled = true;
      if (map.get(companyId) === entry) map.delete(companyId);
      resolveDone();
    },
  };
  map.set(companyId, entry);
  return entry;
}

type CompanyPauseRow = {
  phase: 'loading' | 'ready' | 'refused' | 'error';
  paused: boolean;
  revision: number;
  saving: boolean;
  message: { kind: 'alert' | 'status'; text: string } | null;
};

export type AutomationScreenConnectedProps = Omit<
  AutomationScreenProps,
  'pausedCompanyIds'
  | 'onToggleCompanyPause'
  | 'pausingCompanyId'
  | 'companyPauseLoadingIds'
  | 'companyPauseUnavailableIds'
  | 'companyPauseMessages'
> & {
  /** Optional request seam for deterministic UI tests; production uses the shared API client. */
  request?: CompanyPauseRequest;
};

function authoritativeCompanyId(value: unknown): string | null {
  if (typeof value !== 'string' || !value || value.length > 128 || value !== value.trim()) {
    return null;
  }
  return value;
}

export function AutomationScreenConnected({
  profileId,
  companySchedules,
  onRefresh,
  request,
  ...props
}: AutomationScreenConnectedProps) {
  const effectiveRequest = request ?? defaultCompanyPauseRequest;
  const companyIds = useMemo(() => {
    const ids: string[] = [];
    for (const schedule of companySchedules) {
      const id = authoritativeCompanyId(schedule.companyId);
      if (id && !ids.includes(id)) ids.push(id);
    }
    return ids;
  }, [companySchedules]);
  const companyIdsKey = JSON.stringify(companyIds);
  const scope = JSON.stringify([profileId, companyIdsKey]);
  const scopeRef = useRef(scope);
  scopeRef.current = scope;
  const activationRef = useRef(0);
  const mountedRef = useRef(true);
  const [reloadToken, setReloadToken] = useState(0);
  const [store, setStore] = useState<{ scope: string; rows: Record<string, CompanyPauseRow> }>({
    scope: '',
    rows: {},
  });
  const rows = store.scope === scope ? store.rows : {};
  const rowsRef = useRef(rows);
  rowsRef.current = rows;

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      activationRef.current += 1;
    };
  }, []);

  useEffect(() => {
    const activation = ++activationRef.current;
    const ids = JSON.parse(companyIdsKey) as string[];
    const capturedScope = JSON.stringify([profileId, companyIdsKey]);
    if (!profileId) {
      const unavailable: Record<string, CompanyPauseRow> = {};
      for (const companyId of ids) {
        unavailable[companyId] = {
          phase: 'refused', paused: false, revision: 0, saving: false,
          message: { kind: 'alert', text: 'Select a profile to manage company-wide pause.' },
        };
      }
      setStore({ scope: capturedScope, rows: unavailable });
      return;
    }
    if (ids.length === 0) {
      setStore({ scope: capturedScope, rows: {} });
      return;
    }
    const initial: Record<string, CompanyPauseRow> = {};
    for (const companyId of ids) {
      initial[companyId] = {
        phase: 'loading', paused: false, revision: 0, saving: false, message: null,
      };
    }
    setStore({ scope: capturedScope, rows: initial });
    let active = true;
    for (const companyId of ids) {
      const pending = pendingCompanyPauseWrite(effectiveRequest, companyId);
      if (pending) {
        void pending.done.then(() => {
          if (!active || !mountedRef.current || activationRef.current !== activation) return;
          setReloadToken(token => token + 1);
        });
      }
      void readCompanyPause(profileId, companyId, effectiveRequest).then(state => {
        if (!active || !mountedRef.current || activationRef.current !== activation) return;
        setStore(previous => previous.scope !== capturedScope ||
          !mountedRef.current || activationRef.current !== activation ? previous : {
          scope: capturedScope,
          rows: {
            ...previous.rows,
            [companyId]: {
              phase: 'ready', paused: state.paused, revision: state.revision,
              saving: false, message: null,
            },
          },
        });
      }).catch(error => {
        if (!active || !mountedRef.current || activationRef.current !== activation) return;
        const { code, status } = companyPauseErrorInfo(error);
        const refused = status === 404 || code === 'COMPANY_NOT_FOUND' || code === 'PROFILE_NOT_FOUND';
        setStore(previous => previous.scope !== capturedScope ||
          !mountedRef.current || activationRef.current !== activation ? previous : {
          scope: capturedScope,
          rows: {
            ...previous.rows,
            [companyId]: {
              phase: refused ? 'refused' : 'error',
              paused: false,
              revision: 0,
              saving: false,
              message: refused
                ? { kind: 'alert', text: 'Company-wide pause is unavailable for this profile.' }
                : { kind: 'alert', text: 'Company automation state could not be checked. Reload before changing it.' },
            },
          },
        });
      });
    }
    return () => { active = false; };
  }, [profileId, companyIdsKey, effectiveRequest, reloadToken]);

  const toggleCompanyPause = useCallback((companyId: string, paused: boolean) => {
    const capturedProfile = profileId;
    const capturedScope = scopeRef.current;
    const capturedActivation = activationRef.current;
    const current = rowsRef.current[companyId];
    if (!capturedProfile || !authoritativeCompanyId(companyId) || !current ||
        current.phase !== 'ready' || current.saving ||
        pendingCompanyPauseWrite(effectiveRequest, companyId)) {
      return;
    }
    const pendingWrite = beginCompanyPauseWrite(effectiveRequest, companyId);
    if (!pendingWrite) return;
    setStore(previous => previous.scope !== capturedScope ? previous : {
      scope: capturedScope,
      rows: {
        ...previous.rows,
        [companyId]: { ...current, saving: true, message: null },
      },
    });
    const isCurrentActivation = () =>
      mountedRef.current && activationRef.current === capturedActivation;
    const updateRow = (row: CompanyPauseRow) => {
      if (!isCurrentActivation()) return;
      setStore(previous => previous.scope !== capturedScope || !isCurrentActivation() ? previous : {
        scope: capturedScope,
        rows: { ...previous.rows, [companyId]: row },
      });
    };
    void (async () => {
      try {
        const saved = await writeCompanyPause(capturedProfile, companyId, {
          paused, expectedRevision: current.revision,
        }, effectiveRequest);
        if (!mountedRef.current) return;
        if (activationRef.current !== capturedActivation) return;
        const readback = await readCompanyPause(capturedProfile, companyId, effectiveRequest);
        if (!mountedRef.current) return;
        if (activationRef.current !== capturedActivation) return;
        if (readback.paused !== saved.paused || readback.revision !== saved.revision) {
          throw new Error('Company automation state was not confirmed by readback.');
        }
        updateRow({
          phase: 'ready', paused: readback.paused, revision: readback.revision,
          saving: false, message: null,
        });
      } catch (error) {
        if (!mountedRef.current) return;
        if (activationRef.current !== capturedActivation) return;
        const { code, status } = companyPauseErrorInfo(error);
        if (status === 409 || code === COMPANY_PAUSE_REVISION_CONFLICT) {
          try {
            const latest = await readCompanyPause(capturedProfile, companyId, effectiveRequest);
            if (!mountedRef.current) return;
            if (activationRef.current !== capturedActivation) return;
            updateRow({
              phase: 'ready', paused: latest.paused, revision: latest.revision, saving: false,
              message: {
                kind: 'status',
                text: 'Company automation changed elsewhere. Reloaded the latest state before retrying.',
              },
            });
          } catch (reloadError) {
            if (!mountedRef.current) return;
            if (activationRef.current !== capturedActivation) return;
            const reloadInfo = companyPauseErrorInfo(reloadError);
            const refused = reloadInfo.status === 404 ||
              reloadInfo.code === 'COMPANY_NOT_FOUND' || reloadInfo.code === 'PROFILE_NOT_FOUND';
            updateRow({
              phase: refused ? 'refused' : 'error', paused: false, revision: 0, saving: false,
              message: refused
                ? { kind: 'alert', text: 'Company-wide pause is unavailable for this profile.' }
                : { kind: 'alert', text: 'Company automation state could not be reloaded after a conflict. Reload before changing it.' },
            });
          }
          return;
        }
        if (status === 404 || code === 'COMPANY_NOT_FOUND' || code === 'PROFILE_NOT_FOUND') {
          updateRow({
            phase: 'refused', paused: false, revision: 0, saving: false,
            message: { kind: 'alert', text: 'Company-wide pause is unavailable for this profile.' },
          });
          return;
        }
        updateRow({
          phase: current.phase, paused: current.paused, revision: current.revision,
          saving: false,
          message: {
            kind: 'alert',
            text: 'Company automation change could not be confirmed. Check its saved state before retrying.',
          },
        });
      } finally {
        pendingWrite.settle();
      }
    })();
  }, [effectiveRequest, profileId]);

  const pausedCompanyIds = companyIds.filter(companyId => {
    const row = rows[companyId];
    return row?.phase === 'ready' && row.paused;
  });
  const pausingCompanyId = companyIds.find(companyId =>
    rows[companyId]?.saving ||
    pendingCompanyPauseWrite(effectiveRequest, companyId) !== undefined) ?? null;
  const companyPauseLoadingIds = companyIds.filter(companyId => {
    const row = rows[companyId];
    return !row || row.phase === 'loading';
  });
  const companyPauseUnavailableIds = companyIds.filter(companyId => {
    const row = rows[companyId];
    return row?.phase === 'refused' || row?.phase === 'error';
  });
  const companyPauseMessages: Record<string, { kind: 'alert' | 'status'; text: string }> = {};
  for (const companyId of companyIds) {
    const message = rows[companyId]?.message;
    if (message) companyPauseMessages[companyId] = message;
  }
  const refresh = useCallback(() => {
    setReloadToken(token => token + 1);
    onRefresh?.();
  }, [onRefresh]);

  return <AutomationScreen
    {...props}
    profileId={profileId}
    companySchedules={companySchedules}
    onRefresh={onRefresh ? refresh : undefined}
    pausedCompanyIds={pausedCompanyIds}
    onToggleCompanyPause={toggleCompanyPause}
    pausingCompanyId={pausingCompanyId}
    companyPauseLoadingIds={companyPauseLoadingIds}
    companyPauseUnavailableIds={companyPauseUnavailableIds}
    companyPauseMessages={companyPauseMessages}
  />;
}
