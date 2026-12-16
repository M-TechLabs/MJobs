import { useEffect, useRef, useState } from 'react';
import { api } from './api';

type AdvisorReportCompany = {
  company_id: string;
  company: string;
  applications_created: number;
  milestone_application_count: number;
  milestones: Record<string, number>;
};

type AdvisorCompanyReport = {
  window: {start_date: string; end_date: string};
  evidence_basis: {
    applications_created: string;
    milestones: string;
  };
  companies: AdvisorReportCompany[];
};

const DATE_RE = /^\d{4}-\d{2}-\d{2}$/;
const MILESTONE_ORDER = [
  'APPLIED', 'RECRUITER_CONTACT', 'INTERVIEW', 'TECHNICAL_INTERVIEW',
  'FINAL_INTERVIEW', 'OFFER', 'REJECTED', 'WITHDRAWN',
];
const EVIDENCE_APPLICATIONS = 'PERSISTED_APPLICATION_RECORDS';
const EVIDENCE_MILESTONES = 'USER_REPORTED_APPLICATION_PIPELINE_STATUS';

function utcDate(value: Date): string {
  return value.toISOString().slice(0, 10);
}

function defaultWindow(now = new Date()): {start: string; end: string} {
  const end = new Date(Date.UTC(
    now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate(),
  ));
  const start = new Date(Date.UTC(
    end.getUTCFullYear(), end.getUTCMonth(), end.getUTCDate() - 29,
  ));
  return {start: utcDate(start), end: utcDate(end)};
}

function validDate(value: string): boolean {
  if (!DATE_RE.test(value)) return false;
  const [year, month, day] = value.split('-').map(Number);
  const parsed = new Date(Date.UTC(year, month - 1, day));
  return parsed.getUTCFullYear() === year
    && parsed.getUTCMonth() === month - 1
    && parsed.getUTCDate() === day;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === 'object' && !Array.isArray(value);
}

function isNonNegativeInteger(value: unknown): value is number {
  return Number.isSafeInteger(value) && (value as number) >= 0;
}

function parseReport(
  value: unknown,
  expectedStart: string,
  expectedEnd: string,
): AdvisorCompanyReport {
  if (!isRecord(value)
      || !isRecord(value.window)
      || value.window.start_date !== expectedStart
      || value.window.end_date !== expectedEnd
      || !isRecord(value.evidence_basis)
      || value.evidence_basis.applications_created !== EVIDENCE_APPLICATIONS
      || value.evidence_basis.milestones !== EVIDENCE_MILESTONES
      || !Array.isArray(value.companies)) {
    throw new Error('Company advisor report readback did not match the requested profile and window.');
  }
  const seen = new Set<string>();
  const companies = value.companies.map(raw => {
    if (!isRecord(raw)
        || typeof raw.company_id !== 'string' || !raw.company_id
        || typeof raw.company !== 'string' || !raw.company.trim()
        || !isNonNegativeInteger(raw.applications_created)
        || !isNonNegativeInteger(raw.milestone_application_count)
        || !isRecord(raw.milestones)
        || seen.has(raw.company_id)) {
      throw new Error('Company advisor report readback was invalid.');
    }
    seen.add(raw.company_id);
    const milestones: Record<string, number> = {};
    for (const [status, count] of Object.entries(raw.milestones)) {
      if (!/^[A-Z][A-Z0-9_]{0,63}$/.test(status)
          || !isNonNegativeInteger(count)) {
        throw new Error('Company advisor report readback was invalid.');
      }
      milestones[status] = count;
    }
    return {
      company_id: raw.company_id,
      company: raw.company,
      applications_created: raw.applications_created,
      milestone_application_count: raw.milestone_application_count,
      milestones,
    };
  });
  return {
    window: {start_date: expectedStart, end_date: expectedEnd},
    evidence_basis: {
      applications_created: EVIDENCE_APPLICATIONS,
      milestones: EVIDENCE_MILESTONES,
    },
    companies,
  };
}

function milestoneEntries(milestones: Record<string, number>): [string, number][] {
  const rank = (status: string) => {
    const index = MILESTONE_ORDER.indexOf(status);
    return index === -1 ? MILESTONE_ORDER.length : index;
  };
  return Object.entries(milestones).sort(([left], [right]) => {
    const difference = rank(left) - rank(right);
    return difference || left.localeCompare(right);
  });
}

export function CompanyAdvisorReport({
  profileId, busy = false,
}: {
  profileId: string;
  busy?: boolean;
}) {
  const [range, setRange] = useState(() => defaultWindow());
  const [report, setReport] = useState<AdvisorCompanyReport | null>(null);
  const [loadedProfile, setLoadedProfile] = useState('');
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [errorProfile, setErrorProfile] = useState('');
  const sequence = useRef(0);
  const profileRef = useRef(profileId);
  profileRef.current = profileId;
  const abortRef = useRef<AbortController | null>(null);

  function beginLoad(profile: string, nextRange: {start: string; end: string}) {
    const expected = ++sequence.current;
    abortRef.current?.abort();
    const controller = typeof AbortController === 'undefined'
      ? null : new AbortController();
    abortRef.current = controller;
    setLoading(true);
    setError('');
    setErrorProfile('');
    setReport(null);
    setLoadedProfile('');
    if (!validDate(nextRange.start) || !validDate(nextRange.end)) {
      setLoading(false);
      setError('Choose valid UTC start and end dates.');
      setErrorProfile(profile);
      return;
    }
    if (nextRange.start > nextRange.end) {
      setLoading(false);
      setError('Start date must be on or before end date.');
      setErrorProfile(profile);
      return;
    }
    void (async () => {
      try {
        const value = await api<unknown>(
          `/profiles/${encodeURIComponent(profile)}/advisor/company-report`
          + `?start_date=${encodeURIComponent(nextRange.start)}`
          + `&end_date=${encodeURIComponent(nextRange.end)}`,
          controller ? {signal: controller.signal} : undefined,
        );
        if (sequence.current !== expected || profileRef.current !== profile) return;
        const parsed = parseReport(value, nextRange.start, nextRange.end);
        if (sequence.current !== expected || profileRef.current !== profile) return;
        setReport(parsed);
        setLoadedProfile(profile);
        setError('');
        setErrorProfile('');
      } catch (reason) {
        if (sequence.current !== expected || profileRef.current !== profile) return;
        setReport(null);
        setLoadedProfile('');
        setError(reason instanceof Error && reason.message.trim()
          ? reason.message : 'Company advisor report could not be loaded.');
        setErrorProfile(profile);
      } finally {
        if (sequence.current === expected && profileRef.current === profile) {
          setLoading(false);
        }
      }
    })();
  }

  useEffect(() => {
    const initial = defaultWindow();
    setRange(initial);
    beginLoad(profileId, initial);
    return () => {
      sequence.current += 1;
      abortRef.current?.abort();
    };
  }, [profileId]);

  const visibleReport = loadedProfile === profileId ? report : null;
  const visibleError = errorProfile === profileId ? error : '';

  return <section className="company-advisor-report" aria-label="Company advisor report">
    <h3>Company advisor report</h3>
    <p className="muted">
      Read-only summary of persisted applications and your reported pipeline milestones
      for this active profile. Dates use inclusive UTC calendar days. Each application
      appears at most once per status; counts are shown exactly as returned by the server.
    </p>
    <div className="toolbar">
      <label>Start date (UTC, inclusive)
        <input aria-label="Advisor report start date" type="date"
          value={range.start} disabled={busy || loading}
          onChange={event => setRange(current => ({
            ...current, start: event.target.value,
          }))}/>
      </label>
      <label>End date (UTC, inclusive)
        <input aria-label="Advisor report end date" type="date"
          value={range.end} disabled={busy || loading}
          onChange={event => setRange(current => ({
            ...current, end: event.target.value,
          }))}/>
      </label>
      <button type="button" disabled={busy || loading}
        onClick={() => beginLoad(profileId, range)}>
        Load advisor report
      </button>
    </div>
    {loading && <p role="status" aria-live="polite">Loading company advisor report…</p>}
    {visibleError && <p role="alert">{visibleError}</p>}
    {visibleReport && <>
      <p className="muted">
        Window: {visibleReport.window.start_date} to {visibleReport.window.end_date} (UTC, inclusive).
        Evidence basis: applications created from {visibleReport.evidence_basis.applications_created};
        milestones from {visibleReport.evidence_basis.milestones}.
      </p>
      {visibleReport.companies.length === 0
        ? <p className="muted">No company applications or reported milestones in this UTC window.</p>
        : <ol>{visibleReport.companies.map(company => {
          const milestones = milestoneEntries(company.milestones);
          return <li key={company.company_id} data-advisor-company-id={company.company_id}>
            <h4>{company.company}</h4>
            <p>Applications created: <strong>{company.applications_created}</strong></p>
            <p>Applications with reported milestones: <strong>{company.milestone_application_count}</strong></p>
            {milestones.length === 0
              ? <p className="muted">No reported milestones in this window.</p>
              : <ul aria-label={`Reported milestones for ${company.company}`}>
                {milestones.map(([status, count]) =>
                  <li key={status}><strong>{status}</strong>: {count}</li>)}
              </ul>}
          </li>;
        })}</ol>}
    </>}
  </section>;
}
