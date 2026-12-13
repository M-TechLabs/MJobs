import React, { useEffect, useRef, useState } from 'react';
import { api } from './api';

type DiceJob = { title: string; company: string; url: string };
type PreviewState = {
  profileId: string;
  status: 'idle' | 'loading' | 'empty' | 'success' | 'error';
  jobs: DiceJob[];
};
type SearchQuery = { profileId: string; keyword: string; location: string };

function diceJobDetailUrl(value: unknown): string | null {
  if (typeof value !== 'string') return null;
  const candidate = value.trim();
  if (!candidate || [...candidate].some(character => {
    const code = character.charCodeAt(0);
    return code <= 32 || code === 127;
  })) return null;
  const match = candidate.match(/^https:\/\/([^/?#]*)(\/[^?#]*)?/i);
  if (!match) return null;

  try {
    const url = new URL(candidate);
    const authority = match[1];
    if (url.protocol !== 'https:' || url.username || url.password ||
      !['dice.com', 'www.dice.com'].includes(url.hostname) ||
      (url.port && url.port !== '443') || authority.endsWith(':')) return null;

    const path = match[2] || '';
    if (!path.startsWith('/job-detail/')) return null;
    let slug = path.slice('/job-detail/'.length);
    if (slug.endsWith('/')) slug = slug.slice(0, -1);
    if (!slug || slug === '.' || slug === '..' || !/^[A-Za-z0-9._~-]+$/.test(slug)) return null;

    return `https://www.dice.com${path}`;
  } catch {
    return null;
  }
}

function readDiceJobs(value: unknown): DiceJob[] {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    throw new Error('Invalid Dice preview response.');
  }
  const response = value as { provider?: unknown; jobs?: unknown };
  if (response.provider !== 'dice' || !Array.isArray(response.jobs)) {
    throw new Error('Invalid Dice preview response.');
  }
  return response.jobs.map((item): DiceJob => {
    if (!item || typeof item !== 'object' || Array.isArray(item)) {
      throw new Error('Invalid Dice preview response.');
    }
    const job = item as { title?: unknown; company?: unknown; url?: unknown };
    const url = diceJobDetailUrl(job.url);
    if (typeof job.title !== 'string' || !job.title.trim() ||
      typeof job.company !== 'string' || !job.company.trim() || !url) {
      throw new Error('Invalid Dice preview response.');
    }
    return { title: job.title.trim(), company: job.company.trim(), url };
  });
}

export function DiceSearchPreview({ profileId }: { profileId: string }) {
  const [query, setQuery] = useState<SearchQuery>({ profileId, keyword: '', location: '' });
  const [preview, setPreview] = useState<PreviewState>({
    profileId, status: 'idle', jobs: [],
  });
  const requestSequence = useRef(0);
  const requestController = useRef<AbortController | null>(null);
  const currentProfileId = useRef(profileId);
  currentProfileId.current = profileId;

  useEffect(() => {
    setQuery({ profileId, keyword: '', location: '' });
    setPreview({ profileId, status: 'idle', jobs: [] });
    return () => {
      requestSequence.current += 1;
      requestController.current?.abort();
      requestController.current = null;
    };
  }, [profileId]);

  const visibleQuery = query.profileId === profileId
    ? query : { profileId, keyword: '', location: '' };
  const visiblePreview = preview.profileId === profileId
    ? preview : { profileId, status: 'idle' as const, jobs: [] };
  const loading = visiblePreview.status === 'loading';

  async function submit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const keyword = visibleQuery.keyword.trim();
    if (!profileId || !keyword || requestController.current) return;

    const selectedProfile = profileId;
    const sequence = ++requestSequence.current;
    const controller = new AbortController();
    requestController.current = controller;
    setPreview({ profileId: selectedProfile, status: 'loading', jobs: [] });
    const body: { keyword: string; location?: string } = { keyword };
    if (visibleQuery.location.trim()) body.location = visibleQuery.location.trim();

    try {
      const response = await api<unknown>(
        `/profiles/${encodeURIComponent(selectedProfile)}/source-previews/dice`,
        { method: 'POST', body: JSON.stringify(body), cache: 'no-store', signal: controller.signal },
      );
      if (sequence !== requestSequence.current || currentProfileId.current !== selectedProfile ||
        controller.signal.aborted) return;
      const jobs = readDiceJobs(response);
      setPreview({ profileId: selectedProfile, status: jobs.length ? 'success' : 'empty', jobs });
    } catch {
      if (sequence === requestSequence.current && currentProfileId.current === selectedProfile &&
        !controller.signal.aborted) {
        setPreview({ profileId: selectedProfile, status: 'error', jobs: [] });
      }
    } finally {
      if (requestController.current === controller) requestController.current = null;
    }
  }

  return <section className="panel" aria-label="Dice job preview">
    <h2>Preview Dice jobs</h2>
    <p className="muted">Dice receives only the search text entered here. Returned results are temporary and are not saved to your profile.</p>
    <form aria-label="Dice job preview search" onSubmit={event => void submit(event)}>
      <div className="two-col">
        <label>Keyword<input required maxLength={200} disabled={loading}
          value={visibleQuery.keyword}
          onChange={event => setQuery({ ...visibleQuery, keyword: event.currentTarget.value })}/></label>
        <label>Location (optional)<input maxLength={200} disabled={loading}
          value={visibleQuery.location}
          onChange={event => setQuery({ ...visibleQuery, location: event.currentTarget.value })}/></label>
      </div>
      <button className="primary" type="submit" disabled={!profileId || loading || !visibleQuery.keyword.trim()}>
        {loading ? 'Searching Dice…' : 'Preview Dice jobs'}
      </button>
    </form>
    {loading && <p role="status">Searching Dice…</p>}
    {visiblePreview.status === 'empty' && <p role="status">No Dice jobs matched this search.</p>}
    {visiblePreview.status === 'error' && <p role="alert">Dice preview is unavailable. Try again later.</p>}
    {visiblePreview.status === 'success' && <div role="status" aria-label="Dice preview results">
      <ul aria-label="Temporary Dice job results">
        {visiblePreview.jobs.map((job, index) => <li key={`${job.url}:${index}`}>
          <a href={job.url} target="_blank" rel="noreferrer">{job.title}</a>
          {' · '}{job.company}
        </li>)}
      </ul>
    </div>}
  </section>;
}
