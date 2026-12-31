// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { createHash, webcrypto } from 'node:crypto';
import { fireEvent, getByRole, queryByRole, waitFor } from '@testing-library/dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import { api } from './api';
import {
  ApplicationKitReview,
  ApplicationKitReviewView,
  applicationKitArtifactDownloads,
  applicationKitLatestManifestPath,
  applicationKitManifestDownloadName,
  applicationKitManifestPath,
  fetchApplicationKitArtifact,
  serializeApplicationKitManifest,
  type ApplicationKitManifest,
} from './application-kit-review';

vi.mock('./api', async importOriginal => {
  const actual = await importOriginal<typeof import('./api')>();
  return { ...actual, api: vi.fn() };
});
const mockedApi = vi.mocked(api);
const sha = (value: string | Uint8Array) => createHash('sha256').update(value).digest('hex');
function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>(done => { resolve = done; });
  return { promise, resolve };
}

const manifest: ApplicationKitManifest = {
  manifest_id: 'abc', review_required: true, mode: 'PREPARATION_ONLY',
  submission_authorized: false, send_authorized: false,
  artifacts: {
    tailored_resume: { artifact_type: 'tailored_resume', state: 'review_required', review_required: true, states: ['unsupported'] },
    cover_letter: { artifact_type: 'cover_letter', state: 'missing', review_required: false },
    draft_answers: { artifact_type: 'draft_answers', state: 'review_required', review_required: true,
      answers: [{ answer_id: 'x#1', review_required: true }] },
  },
};

const PROFILE_ID = 'p 1';
const APPLICATION_ID = 'a/2';
const PROFILE_VERSION = 'b'.repeat(64);
const JOB_ID = 'job-1';
const JOB_FINGERPRINT = 'c'.repeat(64);
const ARTIFACT_BINDING = {
  profile_id: PROFILE_ID,
  profile_version: PROFILE_VERSION,
  job_id: JOB_ID,
  job_fingerprint: JOB_FINGERPRINT,
};

function completeDownloadManifest(): ApplicationKitManifest {
  return {
    manifest_id: 'd'.repeat(64),
    identity_sha256: 'd'.repeat(64),
    manifest_version: 3,
    created_at: '2026-12-26T00:00:00Z',
    application_id: APPLICATION_ID,
    profile: { id: PROFILE_ID, version: PROFILE_VERSION },
    job: { id: JOB_ID, fingerprint: JOB_FINGERPRINT },
    review_required: true,
    mode: 'PREPARATION_ONLY',
    submission_authorized: false,
    send_authorized: false,
    artifacts: {
      tailored_resume: {
        artifact_type: 'tailored_resume', state: 'ready', review_required: false,
        artifact_id: 'resume-id', version: 2, ...ARTIFACT_BINDING,
        sha256: { pdf: '1'.repeat(64), docx: '2'.repeat(64), txt: '3'.repeat(64) },
      },
      cover_letter: {
        artifact_type: 'cover_letter', state: 'ready', review_required: false,
        artifact_id: 'letter-id', version: 2, ...ARTIFACT_BINDING,
        sha256: { pdf: '4'.repeat(64), docx: '5'.repeat(64), txt: '6'.repeat(64) },
      },
      draft_answers: {
        artifact_type: 'draft_answers', state: 'review_required', review_required: true,
        states: ['sensitive_review', 'unsupported'],
        artifact_id: 'answers-id', version: 1, ...ARTIFACT_BINDING,
        sha256: { txt: '7'.repeat(64) },
        answers: [{ answer_id: 'x#1', version: 1, review_required: true }],
      },
      follow_up: {
        artifact_type: 'follow_up', state: 'review_required', review_required: true,
        states: ['pending_fact'], artifact_id: 'f'.repeat(64), version: 1,
        ...ARTIFACT_BINDING, sha256: { txt: '8'.repeat(64) },
      },
    },
  };
}

describe('application kit review', () => {
  it('builds a profile- and application-scoped manifest path', () => {
    expect(applicationKitManifestPath('p 1', 'a/2'))
      .toBe('/profiles/p%201/applications/a%2F2/application-kit-manifest');
    expect(applicationKitLatestManifestPath('p 1', 'a/2'))
      .toBe('/profiles/p%201/applications/a%2F2/application-kit-manifests/latest');
  });

  it('states that preparing is review-only and shows real item statuses', () => {
    const html = renderToStaticMarkup(
      <ApplicationKitReviewView manifest={manifest} error={null} loading={false} onPrepare={() => {}} />);
    expect(html).toContain('saves a versioned review manifest');
    expect(html).toContain('never generates documents, sends anything or submits an application');
    expect(html).toContain('Submission and sending are not authorized from this review.');
    expect(html).toContain('Tailored resume');
    expect(html).toContain('Not prepared yet');
    expect(html).toContain('sensitive answers flagged for review');
  });

  it('shows the prepare button before a manifest exists and reports errors', () => {
    const html = renderToStaticMarkup(
      <ApplicationKitReviewView manifest={null} error="The application kit could not be prepared. Try again." loading={false} onPrepare={() => {}} />);
    expect(html).toContain('Prepare kit for review');
    expect(html).toContain('role="alert"');
  });

  it('shows persisted version, unsupported/pending states and sensitive answer flags for review', () => {
    const saved: ApplicationKitManifest = {
      ...manifest,
      manifest_id: 'a'.repeat(64),
      manifest_version: 2,
      created_at: '2026-12-23T00:00:00Z',
      artifacts: {
        tailored_resume: {
          artifact_type: 'tailored_resume', state: 'review_required', review_required: true,
          states: ['unsupported', 'stale'],
        },
        cover_letter: { artifact_type: 'cover_letter', state: 'missing', review_required: false },
        draft_answers: {
          artifact_type: 'draft_answers', state: 'review_required', review_required: true,
          states: ['unsupported', 'sensitive_review'],
          answers: [{ answer_id: 'x#1', review_required: true }],
        },
        follow_up: {
          artifact_type: 'follow_up', state: 'review_required', review_required: true,
          states: ['pending_fact'],
        },
      },
    };
    const onDownload = vi.fn();
    const html = renderToStaticMarkup(
      <ApplicationKitReviewView manifest={saved} error={null} loading={false}
        onPrepare={() => {}} onDownload={onDownload} />);
    expect(html).toContain('Saved kit version 2');
    expect(html).toContain('Unsupported artifact');
    expect(html).toContain('Stale profile or job input');
    expect(html).toContain('Pending fact approval');
    expect(html).toContain('Sensitive answer review required');
    expect(html).toContain('Sensitive answer — review required (x#1)');
    expect(html).toContain('Download kit manifest');
    expect((html.match(/<button/g) ?? []).length).toBe(2);
  });

  it('serializes a stable manifest download name and content without answer values', () => {
    const saved: ApplicationKitManifest = { ...manifest, manifest_id: 'a'.repeat(64), manifest_version: 3 };
    expect(applicationKitManifestDownloadName(saved)).toBe('application-kit-manifest-v3.json');
    expect(applicationKitManifestDownloadName({ ...saved, manifest_version: undefined }))
      .toBe('application-kit-manifest.json');
    expect(JSON.parse(serializeApplicationKitManifest(saved))).toEqual(saved);
    expect(serializeApplicationKitManifest(saved)).not.toContain('secret');
  });
});

describe('application kit artifact downloads', () => {
  it('builds exact bound paths, MIME types and filenames for supported artifacts', () => {
    const downloads = applicationKitArtifactDownloads(
      completeDownloadManifest(), PROFILE_ID, APPLICATION_ID,
    );
    expect(downloads.map(({ key, artifact_name, format, mime, path, sha256, filename }) => (
      { key, artifact_name, format, mime, path, sha256, filename }
    ))).toEqual([
      {
        key: 'tailored_resume:pdf', artifact_name: 'tailored_resume', format: 'pdf',
        mime: 'application/pdf', path: '/profiles/p%201/documents/resume-id/pdf',
        sha256: '1'.repeat(64), filename: 'resume-v2.pdf',
      },
      {
        key: 'tailored_resume:docx', artifact_name: 'tailored_resume', format: 'docx',
        mime: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
        path: '/profiles/p%201/documents/resume-id/docx',
        sha256: '2'.repeat(64), filename: 'resume-v2.docx',
      },
      {
        key: 'tailored_resume:txt', artifact_name: 'tailored_resume', format: 'txt',
        mime: 'text/plain', path: '/profiles/p%201/documents/resume-id/txt',
        sha256: '3'.repeat(64), filename: 'resume-v2.txt',
      },
      {
        key: 'cover_letter:pdf', artifact_name: 'cover_letter', format: 'pdf',
        mime: 'application/pdf', path: '/profiles/p%201/documents/letter-id/pdf',
        sha256: '4'.repeat(64), filename: 'cover-letter-v2.pdf',
      },
      {
        key: 'cover_letter:docx', artifact_name: 'cover_letter', format: 'docx',
        mime: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
        path: '/profiles/p%201/documents/letter-id/docx',
        sha256: '5'.repeat(64), filename: 'cover-letter-v2.docx',
      },
      {
        key: 'cover_letter:txt', artifact_name: 'cover_letter', format: 'txt',
        mime: 'text/plain', path: '/profiles/p%201/documents/letter-id/txt',
        sha256: '6'.repeat(64), filename: 'cover-letter-v2.txt',
      },
      {
        key: 'draft_answers:txt', artifact_name: 'draft_answers', format: 'txt',
        mime: 'text/plain', path: '/profiles/p%201/documents/answers-id/txt',
        sha256: '7'.repeat(64), filename: 'application-answer-export-v1.txt',
      },
      {
        key: 'follow_up:txt', artifact_name: 'follow_up', format: 'txt',
        mime: 'text/plain',
        path: '/profiles/p%201/applications/a%2F2/application-kit-manifests/3/follow-up',
        sha256: '8'.repeat(64), filename: 'follow-up-kit-v3.txt',
      },
    ]);
  });

  it('never exposes missing, malformed, stale, foreign or unsupported downloads', () => {
    const missing = completeDownloadManifest();
    missing.artifacts.tailored_resume = {
      artifact_type: 'tailored_resume', state: 'missing', review_required: false,
    };
    missing.artifacts.follow_up = {
      artifact_type: 'follow_up', state: 'missing', review_required: false,
    };
    expect(applicationKitArtifactDownloads(missing, PROFILE_ID, APPLICATION_ID)
      .map(download => download.key)).toEqual([
        'cover_letter:pdf', 'cover_letter:docx', 'cover_letter:txt',
        'draft_answers:txt',
      ]);

    const allKeys = applicationKitArtifactDownloads(
      completeDownloadManifest(), PROFILE_ID, APPLICATION_ID,
    ).map(download => download.key);
    const coverKeys = allKeys.filter(key => key.startsWith('cover_letter:'));
    const without = (...keys: string[]) => allKeys.filter(key => !keys.includes(key));
    const cases: Array<[string, (value: ApplicationKitManifest) => void, string[]]> = [
      ['wrong manifest application', value => { value.application_id = 'other'; }, []],
      ['missing manifest version', value => { delete value.manifest_version; }, []],
      ['submission authorized', value => {
        (value as { submission_authorized: boolean }).submission_authorized = true;
      }, []],
      ['sending authorized', value => {
        (value as { send_authorized: boolean }).send_authorized = true;
      }, []],
      ['wrong mode', value => { value.mode = 'LIVE'; }, []],
      ['wrong profile', value => { value.profile = { id: 'other', version: PROFILE_VERSION }; }, []],
      ['wrong profile version', value => {
        value.artifacts.cover_letter.profile_version = 'old';
      }, without(...coverKeys)],
      ['foreign artifact profile', value => {
        value.artifacts.cover_letter.profile_id = 'other';
      }, without(...coverKeys)],
      ['foreign artifact job', value => {
        value.artifacts.cover_letter.job_id = 'other';
      }, without(...coverKeys)],
      ['stale draft fingerprint', value => {
        value.artifacts.draft_answers.job_fingerprint = 'old';
      }, without('draft_answers:txt')],
      ['legacy failed generation with previous TXT', value => {
        value.artifacts.draft_answers.states = ['generation_failed', 'unsupported'];
      }, without('draft_answers:txt')],
      ['missing follow-up fingerprint', value => {
        delete value.artifacts.follow_up.job_fingerprint;
      }, without('follow_up:txt')],
      ['unsupported state', value => {
        value.artifacts.cover_letter.state = 'unsupported';
      }, without(...coverKeys)],
      ['stale review state', value => {
        value.artifacts.cover_letter.states = ['stale'];
      }, without(...coverKeys)],
      ['foreign review state', value => {
        value.artifacts.cover_letter.states = ['foreign'];
      }, without(...coverKeys)],
      ['mismatched artifact type', value => {
        value.artifacts.cover_letter.artifact_type = 'resume';
      }, without(...coverKeys)],
      ['invalid version', value => {
        value.artifacts.cover_letter.version = 0;
      }, without(...coverKeys)],
      ['missing artifact id', value => {
        value.artifacts.cover_letter.artifact_id = '';
      }, without(...coverKeys)],
      ['malformed digest', value => {
        value.artifacts.cover_letter.sha256 = { txt: 'bad' };
      }, without(...coverKeys)],
      ['unsupported format', value => {
        value.artifacts.cover_letter.sha256 = { exe: '9'.repeat(64) };
      }, without(...coverKeys)],
    ];
    for (const [name, mutate, expected] of cases) {
      const value = completeDownloadManifest();
      mutate(value);
      expect(applicationKitArtifactDownloads(value, PROFILE_ID, APPLICATION_ID)
        .map(download => download.key), name).toEqual(expected);
    }
  });

  it('renders download controls only for available bound artifacts and keeps warnings', () => {
    const onDownloadArtifact = vi.fn();
    const complete = renderToStaticMarkup(
      <ApplicationKitReviewView manifest={completeDownloadManifest()} error={null} loading={false}
        onPrepare={() => {}} profileId={PROFILE_ID} applicationId={APPLICATION_ID}
        onDownloadArtifact={onDownloadArtifact} />);
    for (const label of ['Download Tailored resume PDF', 'Download Tailored resume DOCX',
      'Download Tailored resume TXT', 'Download Cover letter PDF', 'Download Cover letter DOCX',
      'Download Cover letter TXT', 'Download Draft answers TXT',
      'Download Follow-up draft TXT']) {
      expect(complete).toContain(label);
    }
    expect((complete.match(/<button/g) ?? []).length).toBe(10);
    expect(complete).toContain('Pending fact approval');
    expect(complete).toContain('Sensitive answer review required');
    expect(complete).toContain('Unsupported artifact');
    expect(complete).toContain('Submission and sending are not authorized from this review.');
    expect(complete).not.toMatch(/<button[^>]*>[^<]*(?:submit|send|apply)/i);

    const missing = completeDownloadManifest();
    missing.artifacts.tailored_resume = {
      artifact_type: 'tailored_resume', state: 'missing', review_required: false,
    };
    missing.artifacts.cover_letter = {
      artifact_type: 'cover_letter', state: 'missing', review_required: false,
    };
    missing.artifacts.draft_answers = {
      artifact_type: 'draft_answers', state: 'missing', review_required: false,
    };
    missing.artifacts.follow_up = {
      artifact_type: 'follow_up', state: 'missing', review_required: false,
    };
    const noDownloads = renderToStaticMarkup(
      <ApplicationKitReviewView manifest={missing} error={null} loading={false}
        onPrepare={() => {}} profileId={PROFILE_ID} applicationId={APPLICATION_ID}
        onDownloadArtifact={onDownloadArtifact} />);
    expect(noDownloads).toContain('Not prepared yet (missing)');
    expect(noDownloads).not.toContain('Download Tailored resume');
    expect(noDownloads).not.toContain('Download Follow-up draft');
    expect((noDownloads.match(/<button/g) ?? []).length).toBe(2);
  });

  describe('fetchApplicationKitArtifact', () => {
    beforeEach(() => { vi.stubGlobal('crypto', webcrypto); });
    afterEach(() => { vi.unstubAllGlobals(); });

    function download(overrides: Record<string, unknown> = {}) {
      const bytes = new TextEncoder().encode('SYNTHETIC_KIT_ARTIFACT_BYTES');
      return {
        download: {
          key: 'draft_answers:txt', artifact_name: 'draft_answers', label: 'Draft answers',
          format: 'txt' as const, mime: 'text/plain',
          path: '/profiles/p%201/documents/answers-id/txt', sha256: sha(bytes),
          filename: 'application-answer-export-v1.txt',
          ...overrides,
        },
        bytes,
      };
    }

    it('verifies GET path, Accept, MIME and exact SHA-256 before returning bytes', async () => {
      const { download: item, bytes } = download();
      const fetcher = vi.fn<typeof fetch>(async () => new Response(bytes, {
        status: 200, headers: { 'Content-Type': 'text/plain; charset=utf-8' },
      }));
      const blob = await fetchApplicationKitArtifact(item, fetcher);
      expect(blob.size).toBe(bytes.length);
      expect(fetcher).toHaveBeenCalledTimes(1);
      const [input, init] = fetcher.mock.calls[0];
      expect(input).toBe(item.path);
      expect(init?.method).toBe('GET');
      expect((init?.headers as Record<string, string>).Accept).toBe('text/plain');
      expect(init?.signal).toBeInstanceOf(AbortSignal);
    });

    it.each([
      ['wrong MIME', () => new Response('SYNTHETIC_KIT_ARTIFACT_BYTES', {
        status: 200, headers: { 'Content-Type': 'application/json' },
      }), /APPLICATION_KIT_ARTIFACT_MIME_MISMATCH/],
      ['changed bytes', () => new Response('CHANGED_KIT_ARTIFACT_BYTES', {
        status: 200, headers: { 'Content-Type': 'text/plain' },
      }), /APPLICATION_KIT_ARTIFACT_HASH_MISMATCH/],
      ['empty bytes', () => new Response('', {
        status: 200, headers: { 'Content-Type': 'text/plain' },
      }), /APPLICATION_KIT_ARTIFACT_EMPTY/],
      ['http error', () => new Response('{"detail":"private"}', {
        status: 409, headers: { 'Content-Type': 'application/json' },
      }), /APPLICATION_KIT_ARTIFACT_DOWNLOAD_FAILED/],
    ])('rejects %s without returning bytes', async (_name, response, message) => {
      const { download: item } = download();
      const fetcher = vi.fn<typeof fetch>(async () => response());
      await expect(fetchApplicationKitArtifact(item, fetcher)).rejects.toThrow(message);
      expect(fetcher).toHaveBeenCalledTimes(1);
    });
  });
});

describe('ApplicationKitReview connected', () => {
  let container: HTMLDivElement;
  let root: Root;
  beforeEach(() => {
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
    container = document.createElement('div');
    document.body.append(container);
    root = createRoot(container);
    mockedApi.mockReset();
  });
  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    vi.unstubAllGlobals();
  });

  it('loads the latest persisted version and one-click Prepare persists via POST', async () => {
    const saved: ApplicationKitManifest = {
      ...manifest, manifest_id: 'b'.repeat(64), manifest_version: 2,
    };
    mockedApi.mockResolvedValue(saved);
    await act(async () => {
      root.render(<ApplicationKitReview profileId="p 1" applicationId="a/2" />);
    });
    expect(mockedApi).toHaveBeenCalledWith(
      '/profiles/p%201/applications/a%2F2/application-kit-manifests/latest');
    expect(container.textContent).toContain('Saved kit version 2');

    await act(async () => {
      fireEvent.click(getByRole(container, 'button', { name: 'Prepare kit for review' }));
    });
    expect(mockedApi).toHaveBeenCalledWith(
      '/profiles/p%201/applications/a%2F2/application-kit-manifest', { method: 'POST' });
    expect(container.textContent).toContain('Saved kit version 2');
  });

  it('prepares only explicitly reviewed answers for this application, job and profile revision', async () => {
    const selection = { profileId: PROFILE_ID, applicationId: APPLICATION_ID, jobId: 'job', profileVersion: 'v1' };
    const draft = { question: 'Preferred language?', text: 'English fixture', reviewed: true,
      reviewedFor: selection, bankConsent: true, matchRequestId: 'private' };
    mockedApi.mockResolvedValue(manifest);
    await act(async () => {
      root.render(<ApplicationKitReview {...selection} answerDrafts={[
        draft, { ...draft, question: 'Working hours?', text: 'Part time', answer_id: 'approved-id' },
        { ...draft, text: 'unreviewed', reviewed: false },
        { ...draft, text: 'other job', reviewedFor: { ...selection, jobId: 'other' } },
        { ...draft, text: 'other profile', reviewedFor: { ...selection, profileId: 'other' } },
        { ...draft, text: 'other application', reviewedFor: { ...selection, applicationId: 'other' } },
        { ...draft, text: 'old revision', reviewedFor: { ...selection, profileVersion: 'old' } },
        { ...draft, text: '   ' },
      ]}/>);
    });
    expect(container.textContent).toContain('2 reviewed answers');
    await act(async () => {
      fireEvent.click(getByRole(container, 'button', { name: 'Prepare kit for review' }));
    });
    expect(mockedApi).toHaveBeenLastCalledWith(applicationKitManifestPath(PROFILE_ID, APPLICATION_ID), {
      method: 'POST', body: JSON.stringify({
        generate: true, expected_profile_version: selection.profileVersion, answers: [
          { question: draft.question, text: draft.text, reviewed: true },
          { question: 'Working hours?', text: 'Part time', answer_id: 'approved-id', reviewed: true },
        ],
      }),
    });
    expect(container.textContent).not.toContain(draft.text);
    expect(container.textContent).toContain('Not prepared yet (missing)');
  });

  it('returns to a bodyless Prepare when the reviewed answer is edited', async () => {
    const selection = { profileId: PROFILE_ID, applicationId: APPLICATION_ID, jobId: 'job', profileVersion: 'v1' };
    const draft = { question: 'Preferred language?', text: 'English fixture', reviewed: true, reviewedFor: selection };
    mockedApi.mockResolvedValue(manifest);
    await act(async () => root.render(<ApplicationKitReview {...selection} answerDrafts={[draft]}/>));
    expect(container.textContent).toContain('1 reviewed answer');
    await act(async () => root.render(<ApplicationKitReview {...selection}
      answerDrafts={[{ ...draft, text: 'Changed', reviewed: false }]}/>));
    expect(container.textContent).toContain('never generates documents');
    await act(async () => {
      fireEvent.click(getByRole(container, 'button', { name: 'Prepare kit for review' }));
    });
    expect(mockedApi).toHaveBeenLastCalledWith(applicationKitManifestPath(PROFILE_ID, APPLICATION_ID), { method: 'POST' });
  });

  it('hides the previous TXT and requests a fresh review after a stale generation conflict', async () => {
    const selection = { profileId: PROFILE_ID, applicationId: APPLICATION_ID, jobId: JOB_ID, profileVersion: PROFILE_VERSION };
    const draft = { question: 'Language?', text: 'Second fixture', reviewed: true, reviewedFor: selection };
    mockedApi.mockResolvedValueOnce(completeDownloadManifest())
      .mockRejectedValueOnce({ status: 409, code: 'APPLICATION_KIT_INPUTS_CHANGED' });
    await act(async () => root.render(<ApplicationKitReview {...selection} answerDrafts={[draft]}/>));
    expect(container.textContent).toContain('Download Draft answers TXT');
    await act(async () => {
      fireEvent.click(getByRole(container, 'button', { name: 'Prepare kit for review' }));
    });
    expect(container.textContent).not.toContain('Download Draft answers TXT');
    expect(getByRole(container, 'alert').textContent).toContain('review your answers again');
  });

  it('links kit-local reviewed answers to one-click generation for the current application revision', async () => {
    const saved = completeDownloadManifest();
    mockedApi.mockImplementation(async (path) => {
      if (String(path) === `/profiles/${encodeURIComponent(PROFILE_ID)}/applications/${encodeURIComponent(APPLICATION_ID)}`) {
        return { id: APPLICATION_ID, job_id: JOB_ID, profile_version: PROFILE_VERSION } as never;
      }
      if (String(path).endsWith('/application-kit-manifests/latest')) return saved as never;
      return saved as never;
    });
    await act(async () => {
      root.render(<ApplicationKitReview profileId={PROFILE_ID} applicationId={APPLICATION_ID} />);
    });
    const add = getByRole(container, 'button', { name: 'Add kit answer' }) as HTMLButtonElement;
    expect(add.disabled).toBe(false);
    await act(async () => { fireEvent.click(add); });
    const question = getByRole(container, 'textbox', { name: 'Kit question' });
    const text = getByRole(container, 'textbox', { name: 'Kit answer' });
    await act(async () => {
      fireEvent.change(question, { target: { value: 'Preferred language?' } });
      fireEvent.change(text, { target: { value: 'English fixture' } });
    });
    const reviewed = getByRole(container, 'checkbox', { name: 'I reviewed this exact answer for this kit' });
    await act(async () => { fireEvent.click(reviewed); });
    expect(container.textContent).toContain('1 reviewed answer');
    await act(async () => {
      fireEvent.click(getByRole(container, 'button', { name: 'Prepare kit for review' }));
    });
    expect(mockedApi).toHaveBeenLastCalledWith(applicationKitManifestPath(PROFILE_ID, APPLICATION_ID), {
      method: 'POST', body: JSON.stringify({
        generate: true, expected_profile_version: PROFILE_VERSION,
        expected_manifest_version: 3, answers: [
          { question: 'Preferred language?', text: 'English fixture', reviewed: true },
        ],
      }),
    });
  });

  it('requires a fresh kit answer review when the application profile revision changes', async () => {
    let revision = PROFILE_VERSION;
    mockedApi.mockImplementation(async (path) => {
      if (String(path) === `/profiles/${encodeURIComponent(PROFILE_ID)}/applications/${encodeURIComponent(APPLICATION_ID)}`) {
        return { id: APPLICATION_ID, job_id: JOB_ID, profile_version: revision } as never;
      }
      return completeDownloadManifest() as never;
    });
    await act(async () => {
      root.render(<ApplicationKitReview profileId={PROFILE_ID} applicationId={APPLICATION_ID} />);
    });
    await act(async () => { fireEvent.click(getByRole(container, 'button', { name: 'Add kit answer' })); });
    await act(async () => {
      fireEvent.change(getByRole(container, 'textbox', { name: 'Kit question' }), { target: { value: 'Language?' } });
      fireEvent.change(getByRole(container, 'textbox', { name: 'Kit answer' }), { target: { value: 'English' } });
      fireEvent.click(getByRole(container, 'checkbox', { name: 'I reviewed this exact answer for this kit' }));
    });
    revision = 'e'.repeat(64);
    await act(async () => {
      fireEvent.click(getByRole(container, 'button', { name: 'Prepare kit for review' }));
    });
    expect(getByRole(container, 'alert').textContent).toContain('review your answers again');
    expect(mockedApi.mock.calls.some(([path, init]) => (
      String(path).endsWith('/application-kit-manifest') && init?.method === 'POST'
    ))).toBe(false);
  });

  it('downloads only an available bound artifact and never calls for missing ones', async () => {
    const saved = completeDownloadManifest();
    saved.artifacts.tailored_resume = {
      artifact_type: 'tailored_resume', state: 'missing', review_required: false,
    };
    saved.artifacts.cover_letter = {
      artifact_type: 'cover_letter', state: 'missing', review_required: false,
    };
    mockedApi.mockResolvedValue(saved);
    const fetchArtifact = vi.fn(async (download: { mime: string }) => (
      new Blob(['SYNTHETIC_ARTIFACT'], { type: download.mime })
    ));
    const saveArtifact = vi.fn();
    await act(async () => {
      root.render(<ApplicationKitReview profileId={PROFILE_ID} applicationId={APPLICATION_ID}
        fetchArtifact={fetchArtifact} saveArtifact={saveArtifact} />);
    });
    await waitFor(() => {
      expect(container.textContent).toContain('Saved kit version 3');
    });
    expect(() => getByRole(container, 'button', { name: 'Download Tailored resume PDF' })).toThrow();
    expect(() => getByRole(container, 'button', { name: 'Download Cover letter TXT' })).toThrow();
    const draft = getByRole(container, 'button', {
      name: 'Download Draft answers TXT',
    }) as HTMLButtonElement;
    await act(async () => { fireEvent.click(draft); });
    await waitFor(() => { expect(saveArtifact).toHaveBeenCalledTimes(1); });
    expect(fetchArtifact).toHaveBeenCalledTimes(1);
    expect(fetchArtifact.mock.calls[0][0]).toMatchObject({
      key: 'draft_answers:txt',
      path: '/profiles/p%201/documents/answers-id/txt',
      mime: 'text/plain',
      filename: 'application-answer-export-v1.txt',
    });
    expect(saveArtifact).toHaveBeenCalledWith(expect.any(Blob), 'application-answer-export-v1.txt');
    expect(mockedApi.mock.calls.some(([path, init]) => (
      String(path).endsWith('/application-kit-manifest') && init?.method === 'POST'
    ))).toBe(false);
  });

  it('shows a fixed download error without saving bytes or leaking the failure', async () => {
    mockedApi.mockResolvedValue(completeDownloadManifest());
    const fetchArtifact = vi.fn(async () => {
      throw new Error('PRIVATE_SERVER_FAILURE_DETAIL');
    });
    const saveArtifact = vi.fn();
    await act(async () => {
      root.render(<ApplicationKitReview profileId={PROFILE_ID} applicationId={APPLICATION_ID}
        fetchArtifact={fetchArtifact} saveArtifact={saveArtifact} />);
    });
    await waitFor(() => {
      expect(container.textContent).toContain('Saved kit version 3');
    });
    const button = getByRole(container, 'button', {
      name: 'Download Follow-up draft TXT',
    }) as HTMLButtonElement;
    await act(async () => { fireEvent.click(button); });
    await waitFor(() => {
      expect(getByRole(container, 'alert').textContent).toContain(
        'No file was saved. Reload the kit and try again.',
      );
    });
    expect(container.textContent).not.toContain('PRIVATE_SERVER_FAILURE_DETAIL');
    expect(saveArtifact).not.toHaveBeenCalled();
    expect(fetchArtifact).toHaveBeenCalledTimes(1);
    expect(button.hasAttribute('disabled')).toBe(false);
  });

  it('suppresses a late downloaded blob after the component unmounts', async () => {
    mockedApi.mockResolvedValue(completeDownloadManifest());
    let resolveDownload!: (blob: Blob) => void;
    const fetchArtifact = vi.fn(() => new Promise<Blob>(resolve => {
      resolveDownload = resolve;
    }));
    const saveArtifact = vi.fn();
    await act(async () => {
      root.render(<ApplicationKitReview profileId={PROFILE_ID} applicationId={APPLICATION_ID}
        fetchArtifact={fetchArtifact} saveArtifact={saveArtifact} />);
    });
    await waitFor(() => {
      expect(container.textContent).toContain('Saved kit version 3');
    });
    const button = getByRole(container, 'button', {
      name: 'Download Draft answers TXT',
    }) as HTMLButtonElement;
    await act(async () => { fireEvent.click(button); });
    expect(fetchArtifact).toHaveBeenCalledTimes(1);
    await act(async () => { root.render(<p>Another screen</p>); });
    resolveDownload(new Blob(['LATE_ARTIFACT'], { type: 'text/plain' }));
    await act(async () => { await Promise.resolve(); });
    expect(saveArtifact).not.toHaveBeenCalled();
  });

  it('ignores a late kit answer binding readback after the selected application changes', async () => {
    const missing = Object.assign(new Error('missing'), {
      status: 404, code: 'APPLICATION_KIT_MANIFEST_NOT_FOUND',
    });
    const firstBinding = deferred<{id: string; job_id: string; profile_version: string}>();
    const secondBinding = deferred<{id: string; job_id: string; profile_version: string}>();
    mockedApi.mockImplementation((path, init) => {
      const value = String(path);
      if (value.endsWith('/application-kit-manifests/latest')) return Promise.reject(missing) as never;
      if (value === '/profiles/fixture/applications/first') return firstBinding.promise as never;
      if (value === '/profiles/fixture/applications/second') return secondBinding.promise as never;
      if (init?.method === 'POST') return Promise.resolve(completeDownloadManifest()) as never;
      return Promise.resolve(completeDownloadManifest()) as never;
    });
    await act(async () => {
      root.render(<ApplicationKitReview profileId="fixture" applicationId="first" />);
    });
    await act(async () => {
      fireEvent.click(getByRole(container, 'button', { name: 'Add kit answer' }));
    });
    expect(mockedApi).toHaveBeenCalledWith('/profiles/fixture/applications/first');
    await act(async () => {
      root.render(<ApplicationKitReview profileId="fixture" applicationId="second" />);
    });
    await act(async () => {
      firstBinding.resolve({ id: 'first', job_id: 'job-first', profile_version: 'v-first' });
      await Promise.resolve();
    });
    expect(queryByRole(container, 'textbox', { name: 'Kit question' })).toBeNull();
    await act(async () => {
      fireEvent.click(getByRole(container, 'button', { name: 'Add kit answer' }));
    });
    await act(async () => {
      secondBinding.resolve({ id: 'second', job_id: 'job-second', profile_version: 'v-second' });
      await Promise.resolve();
    });
    await waitFor(() => {
      expect(getByRole(container, 'textbox', { name: 'Kit question' })).toBeTruthy();
    });
    await act(async () => {
      fireEvent.change(getByRole(container, 'textbox', { name: 'Kit question' }), {
        target: { value: 'Preferred language?' },
      });
      fireEvent.change(getByRole(container, 'textbox', { name: 'Kit answer' }), {
        target: { value: 'English fixture' },
      });
      fireEvent.click(getByRole(container, 'checkbox', {
        name: 'I reviewed this exact answer for this kit',
      }));
    });
    expect(container.textContent).toContain('1 reviewed answer');
    await act(async () => {
      fireEvent.click(getByRole(container, 'button', { name: 'Prepare kit for review' }));
    });
    expect(mockedApi).toHaveBeenLastCalledWith(
      '/profiles/fixture/applications/second/application-kit-manifest',
      {
        method: 'POST',
        body: JSON.stringify({
          generate: true,
          expected_profile_version: 'v-second',
          answers: [{
            question: 'Preferred language?', text: 'English fixture', reviewed: true,
          }],
        }),
      },
    );
  });

  it('does not prepare the previous application after selection changes during revision readback', async () => {
    const missing = Object.assign(new Error('missing'), {
      status: 404, code: 'APPLICATION_KIT_MANIFEST_NOT_FOUND',
    });
    const fresh = deferred<{id: string; job_id: string; profile_version: string}>();
    let firstReads = 0;
    mockedApi.mockImplementation((path) => {
      const value = String(path);
      if (value.endsWith('/application-kit-manifests/latest')) return Promise.reject(missing) as never;
      if (value === '/profiles/fixture/applications/first') {
        firstReads += 1;
        if (firstReads === 1) {
          return Promise.resolve({
            id: 'first', job_id: 'job-first', profile_version: 'v-first',
          }) as never;
        }
        return fresh.promise as never;
      }
      if (value === '/profiles/fixture/applications/second') {
        return Promise.resolve({
          id: 'second', job_id: 'job-second', profile_version: 'v-second',
        }) as never;
      }
      return Promise.resolve(completeDownloadManifest()) as never;
    });
    await act(async () => {
      root.render(<ApplicationKitReview profileId="fixture" applicationId="first" />);
    });
    await act(async () => {
      fireEvent.click(getByRole(container, 'button', { name: 'Add kit answer' }));
    });
    await waitFor(() => {
      expect(getByRole(container, 'textbox', { name: 'Kit question' })).toBeTruthy();
    });
    await act(async () => {
      fireEvent.change(getByRole(container, 'textbox', { name: 'Kit question' }), {
        target: { value: 'Preferred language?' },
      });
      fireEvent.change(getByRole(container, 'textbox', { name: 'Kit answer' }), {
        target: { value: 'English fixture' },
      });
      fireEvent.click(getByRole(container, 'checkbox', {
        name: 'I reviewed this exact answer for this kit',
      }));
    });
    await act(async () => {
      fireEvent.click(getByRole(container, 'button', { name: 'Prepare kit for review' }));
    });
    expect(firstReads).toBe(2);
    await act(async () => {
      root.render(<ApplicationKitReview profileId="fixture" applicationId="second" />);
    });
    await act(async () => {
      fresh.resolve({ id: 'first', job_id: 'job-first', profile_version: 'v-first' });
      await Promise.resolve();
    });
    expect(mockedApi.mock.calls.some(([path, init]) => (
      init?.method === 'POST'
      && String(path) === '/profiles/fixture/applications/first/application-kit-manifest'
    ))).toBe(false);
    expect(mockedApi.mock.calls.some(([path, init]) => (
      init?.method === 'POST'
      && String(path) === '/profiles/fixture/applications/second/application-kit-manifest'
    ))).toBe(false);
  });

  it('requires a fresh answer review when the server rejects changed kit inputs', async () => {
    const missing = Object.assign(new Error('missing'), {
      status: 404, code: 'APPLICATION_KIT_MANIFEST_NOT_FOUND',
    });
    mockedApi.mockImplementation((path, init) => {
      const value = String(path);
      if (value.endsWith('/application-kit-manifests/latest')) return Promise.reject(missing) as never;
      if (value === `/profiles/${encodeURIComponent(PROFILE_ID)}/applications/${encodeURIComponent(APPLICATION_ID)}`) {
        return Promise.resolve({
          id: APPLICATION_ID, job_id: JOB_ID, profile_version: PROFILE_VERSION,
        }) as never;
      }
      if (init?.method === 'POST') {
        return Promise.reject(Object.assign(new Error('changed'), {
          status: 409, code: 'APPLICATION_KIT_INPUTS_CHANGED',
        })) as never;
      }
      return Promise.resolve(completeDownloadManifest()) as never;
    });
    await act(async () => {
      root.render(<ApplicationKitReview profileId={PROFILE_ID} applicationId={APPLICATION_ID} />);
    });
    await act(async () => {
      fireEvent.click(getByRole(container, 'button', { name: 'Add kit answer' }));
    });
    await waitFor(() => {
      expect(getByRole(container, 'textbox', { name: 'Kit question' })).toBeTruthy();
    });
    await act(async () => {
      fireEvent.change(getByRole(container, 'textbox', { name: 'Kit question' }), {
        target: { value: 'Preferred language?' },
      });
      fireEvent.change(getByRole(container, 'textbox', { name: 'Kit answer' }), {
        target: { value: 'English fixture' },
      });
      fireEvent.click(getByRole(container, 'checkbox', {
        name: 'I reviewed this exact answer for this kit',
      }));
    });
    expect(container.textContent).toContain('1 reviewed answer');
    await act(async () => {
      fireEvent.click(getByRole(container, 'button', { name: 'Prepare kit for review' }));
    });
    await waitFor(() => {
      expect(getByRole(container, 'alert').textContent).toContain(
        'review your answers again',
      );
    });
    expect(container.textContent).not.toContain('1 reviewed answer');
    const reviewed = getByRole(container, 'checkbox', {
      name: 'I reviewed this exact answer for this kit',
    }) as HTMLInputElement;
    expect(reviewed.checked).toBe(false);
    expect((getByRole(container, 'textbox', { name: 'Kit question' }) as HTMLTextAreaElement).value)
      .toBe('Preferred language?');
    expect((getByRole(container, 'textbox', { name: 'Kit answer' }) as HTMLTextAreaElement).value)
      .toBe('English fixture');
  });

  it('refreshes the winning repaired manifest and retains operator text after a stale reviewed-answer edit', async () => {
    const partial = {
      ...completeDownloadManifest(),
      manifest_id: '1'.repeat(64),
      identity_sha256: '1'.repeat(64),
      manifest_version: 1,
      invalid_artifacts: ['draft_answers'],
    };
    const winning = {
      ...completeDownloadManifest(),
      manifest_id: '2'.repeat(64),
      identity_sha256: '2'.repeat(64),
      manifest_version: 2,
    };
    let latestReads = 0;
    let postAttempts = 0;
    mockedApi.mockImplementation((path, init) => {
      const value = String(path);
      if (value.endsWith('/application-kit-manifests/latest')) {
        latestReads += 1;
        return Promise.resolve(latestReads === 1 ? partial : winning) as never;
      }
      if (value === `/profiles/${encodeURIComponent(PROFILE_ID)}/applications/${encodeURIComponent(APPLICATION_ID)}`) {
        return Promise.resolve({
          id: APPLICATION_ID, job_id: JOB_ID, profile_version: PROFILE_VERSION,
        }) as never;
      }
      if (init?.method === 'POST') {
        postAttempts += 1;
        if (postAttempts > 1) {
          return Promise.resolve(winning) as never;
        }
        return Promise.reject(Object.assign(new Error('changed'), {
          status: 409, code: 'APPLICATION_KIT_MANIFEST_CHANGED',
        })) as never;
      }
      return Promise.resolve(partial) as never;
    });
    await act(async () => {
      root.render(<ApplicationKitReview profileId={PROFILE_ID} applicationId={APPLICATION_ID} />);
    });
    await waitFor(() => {
      expect(container.textContent).toContain('Saved kit version 1');
    });
    expect(container.textContent).toContain(
      'Draft answers: Selected artifact failed integrity check');
    expect(() => getByRole(container, 'button', {
      name: 'Download Draft answers TXT',
    })).toThrow();
    await act(async () => {
      fireEvent.click(getByRole(container, 'button', { name: 'Add kit answer' }));
    });
    await waitFor(() => {
      expect(getByRole(container, 'textbox', { name: 'Kit question' })).toBeTruthy();
    });
    await act(async () => {
      fireEvent.change(getByRole(container, 'textbox', { name: 'Kit question' }), {
        target: { value: 'Operator question?' },
      });
      fireEvent.change(getByRole(container, 'textbox', { name: 'Kit answer' }), {
        target: { value: 'Operator text retained' },
      });
      fireEvent.click(getByRole(container, 'checkbox', {
        name: 'I reviewed this exact answer for this kit',
      }));
    });
    expect(container.textContent).toContain('1 reviewed answer');
    await act(async () => {
      fireEvent.click(getByRole(container, 'button', { name: 'Prepare kit for review' }));
    });
    await waitFor(() => {
      expect(container.textContent).toContain('Saved kit version 2');
    });
    expect(mockedApi).toHaveBeenCalledWith(
      '/profiles/p%201/applications/a%2F2/application-kit-manifest',
      {
        method: 'POST',
        body: JSON.stringify({
          generate: true,
          expected_profile_version: PROFILE_VERSION,
          expected_manifest_version: 1,
          answers: [{
            question: 'Operator question?', text: 'Operator text retained', reviewed: true,
          }],
        }),
      },
    );
    expect(mockedApi.mock.calls.filter(([path]) => (
      String(path).endsWith('/application-kit-manifests/latest')
    )).length).toBe(2);
    expect(getByRole(container, 'alert').textContent).toContain(
      'review your answers again',
    );
    expect(container.textContent).not.toContain(
      'Selected artifact failed integrity check');
    expect(getByRole(container, 'button', {
      name: 'Download Draft answers TXT',
    })).toBeTruthy();
    expect(container.textContent).not.toContain('1 reviewed answer');
    expect((getByRole(container, 'checkbox', {
      name: 'I reviewed this exact answer for this kit',
    }) as HTMLInputElement).checked).toBe(false);
    expect((getByRole(container, 'textbox', { name: 'Kit question' }) as HTMLTextAreaElement).value)
      .toBe('Operator question?');
    expect((getByRole(container, 'textbox', { name: 'Kit answer' }) as HTMLTextAreaElement).value)
      .toBe('Operator text retained');

    await act(async () => {
      fireEvent.click(getByRole(container, 'checkbox', {
        name: 'I reviewed this exact answer for this kit',
      }));
    });
    await act(async () => {
      fireEvent.click(getByRole(container, 'button', { name: 'Prepare kit for review' }));
    });
    await waitFor(() => {
      expect(queryByRole(container, 'alert')).toBeNull();
    });
    expect(postAttempts).toBe(2);
    expect(latestReads).toBe(2);
    expect(mockedApi).toHaveBeenLastCalledWith(
      '/profiles/p%201/applications/a%2F2/application-kit-manifest',
      {
        method: 'POST',
        body: JSON.stringify({
          generate: true,
          expected_profile_version: PROFILE_VERSION,
          expected_manifest_version: 2,
          answers: [{
            question: 'Operator question?', text: 'Operator text retained', reviewed: true,
          }],
        }),
      },
    );
    expect(container.textContent).toContain('Saved kit version 2');
    expect(container.textContent).not.toContain(
      'Selected artifact failed integrity check');
    expect(container.textContent).toContain('1 reviewed answer');
    expect((getByRole(container, 'checkbox', {
      name: 'I reviewed this exact answer for this kit',
    }) as HTMLInputElement).checked).toBe(true);
    expect((getByRole(container, 'textbox', { name: 'Kit question' }) as HTMLTextAreaElement).value)
      .toBe('Operator question?');
    expect((getByRole(container, 'textbox', { name: 'Kit answer' }) as HTMLTextAreaElement).value)
      .toBe('Operator text retained');
  });

  it('retains valid selected artifacts, reviewed text and lineage when one selected artifact is invalid', async () => {
    const saved = {
      ...completeDownloadManifest(),
      manifest_id: '2'.repeat(64),
      identity_sha256: '2'.repeat(64),
      manifest_version: 2,
      invalid_artifacts: ['tailored_resume'],
    };
    mockedApi.mockImplementation((path, init) => {
      const value = String(path);
      if (value.endsWith('/application-kit-manifests/latest')) {
        return Promise.resolve(saved) as never;
      }
      if (value === `/profiles/${encodeURIComponent(PROFILE_ID)}/applications/${encodeURIComponent(APPLICATION_ID)}`) {
        return Promise.resolve({
          id: APPLICATION_ID, job_id: JOB_ID, profile_version: PROFILE_VERSION,
        }) as never;
      }
      if (init?.method === 'POST') {
        return Promise.reject(Object.assign(new Error('invalid artifact'), {
          status: 409, code: 'APPLICATION_KIT_MANIFEST_CHANGED',
        })) as never;
      }
      return Promise.resolve(saved) as never;
    });
    await act(async () => {
      root.render(<ApplicationKitReview profileId={PROFILE_ID} applicationId={APPLICATION_ID} />);
    });
    await waitFor(() => {
      expect(container.textContent).toContain('Saved kit version 2');
    });
    expect(container.textContent).toContain(
      'Tailored resume: Selected artifact failed integrity check');
    expect(container.textContent).toContain('Some items need your review before use.');
    expect(() => getByRole(container, 'button', { name: 'Download Tailored resume PDF' })).toThrow();
    expect(getByRole(container, 'button', { name: 'Download Cover letter TXT' })).toBeTruthy();
    expect(getByRole(container, 'button', { name: 'Download Draft answers TXT' })).toBeTruthy();
    expect(getByRole(container, 'button', { name: 'Download Follow-up draft TXT' })).toBeTruthy();
    await act(async () => {
      fireEvent.click(getByRole(container, 'button', { name: 'Add kit answer' }));
    });
    await waitFor(() => {
      expect(getByRole(container, 'textbox', { name: 'Kit question' })).toBeTruthy();
    });
    await act(async () => {
      fireEvent.change(getByRole(container, 'textbox', { name: 'Kit question' }), {
        target: { value: 'Owner question?' },
      });
      fireEvent.change(getByRole(container, 'textbox', { name: 'Kit answer' }), {
        target: { value: 'Owner edit text retained' },
      });
      fireEvent.click(getByRole(container, 'checkbox', {
        name: 'I reviewed this exact answer for this kit',
      }));
    });
    expect(container.textContent).toContain('1 reviewed answer');
    await act(async () => {
      fireEvent.click(getByRole(container, 'button', { name: 'Prepare kit for review' }));
    });
    await waitFor(() => {
      expect(getByRole(container, 'alert').textContent).toContain(
        'review your answers again',
      );
    });
    expect(mockedApi).toHaveBeenCalledWith(
      '/profiles/p%201/applications/a%2F2/application-kit-manifest',
      {
        method: 'POST',
        body: JSON.stringify({
          generate: true,
          expected_profile_version: PROFILE_VERSION,
          expected_manifest_version: 2,
          answers: [{
            question: 'Owner question?', text: 'Owner edit text retained', reviewed: true,
          }],
        }),
      },
    );
    expect(mockedApi.mock.calls.filter(([path]) => (
      String(path).endsWith('/application-kit-manifests/latest')
    )).length).toBe(2);
    expect(container.textContent).toContain('Saved kit version 2');
    expect(container.textContent).toContain(
      'Tailored resume: Selected artifact failed integrity check');
    expect(getByRole(container, 'button', { name: 'Download Cover letter TXT' })).toBeTruthy();
    expect(getByRole(container, 'button', { name: 'Download Draft answers TXT' })).toBeTruthy();
    expect(getByRole(container, 'button', { name: 'Download Follow-up draft TXT' })).toBeTruthy();
    expect(() => getByRole(container, 'button', { name: 'Download Tailored resume PDF' })).toThrow();
    expect(container.textContent).not.toContain('1 reviewed answer');
    expect((getByRole(container, 'checkbox', {
      name: 'I reviewed this exact answer for this kit',
    }) as HTMLInputElement).checked).toBe(false);
    expect((getByRole(container, 'textbox', { name: 'Kit question' }) as HTMLTextAreaElement).value)
      .toBe('Owner question?');
    expect((getByRole(container, 'textbox', { name: 'Kit answer' }) as HTMLTextAreaElement).value)
      .toBe('Owner edit text retained');
  });

  it('replaces a partial invalid readback with the regenerated version and keeps reviewed text', async () => {
    const partialManifest = {
      ...completeDownloadManifest(),
      manifest_id: '2'.repeat(64),
      identity_sha256: '2'.repeat(64),
      manifest_version: 1,
      invalid_artifacts: ['draft_answers'],
    };
    const regeneratedManifest = {
      ...completeDownloadManifest(),
      manifest_id: '3'.repeat(64),
      identity_sha256: '3'.repeat(64),
      manifest_version: 2,
    };
    mockedApi.mockImplementation((path, init) => {
      const value = String(path);
      if (value.endsWith('/application-kit-manifests/latest')) {
        return Promise.resolve(partialManifest) as never;
      }
      if (value === `/profiles/${encodeURIComponent(PROFILE_ID)}/applications/${encodeURIComponent(APPLICATION_ID)}`) {
        return Promise.resolve({
          id: APPLICATION_ID, job_id: JOB_ID, profile_version: PROFILE_VERSION,
        }) as never;
      }
      if (init?.method === 'POST') {
        return Promise.resolve(regeneratedManifest) as never;
      }
      return Promise.resolve(partialManifest) as never;
    });
    await act(async () => {
      root.render(<ApplicationKitReview profileId={PROFILE_ID} applicationId={APPLICATION_ID} />);
    });
    await waitFor(() => {
      expect(container.textContent).toContain('Saved kit version 1');
    });
    expect(container.textContent).toContain(
      'Draft answers: Selected artifact failed integrity check');
    expect(() => getByRole(container, 'button', {
      name: 'Download Draft answers TXT',
    })).toThrow();
    expect(getByRole(container, 'button', {
      name: 'Download Tailored resume PDF',
    })).toBeTruthy();
    await act(async () => {
      fireEvent.click(getByRole(container, 'button', { name: 'Add kit answer' }));
    });
    await waitFor(() => {
      expect(getByRole(container, 'textbox', { name: 'Kit question' })).toBeTruthy();
    });
    await act(async () => {
      fireEvent.change(getByRole(container, 'textbox', { name: 'Kit question' }), {
        target: { value: 'Regenerated question?' },
      });
      fireEvent.change(getByRole(container, 'textbox', { name: 'Kit answer' }), {
        target: { value: 'Edited reviewed text retained' },
      });
      fireEvent.click(getByRole(container, 'checkbox', {
        name: 'I reviewed this exact answer for this kit',
      }));
    });
    await act(async () => {
      fireEvent.click(getByRole(container, 'button', { name: 'Prepare kit for review' }));
    });
    await waitFor(() => {
      expect(container.textContent).toContain('Saved kit version 2');
    });
    expect(mockedApi).toHaveBeenLastCalledWith(
      '/profiles/p%201/applications/a%2F2/application-kit-manifest',
      {
        method: 'POST',
        body: JSON.stringify({
          generate: true,
          expected_profile_version: PROFILE_VERSION,
          expected_manifest_version: 1,
          answers: [{
            question: 'Regenerated question?',
            text: 'Edited reviewed text retained',
            reviewed: true,
          }],
        }),
      },
    );
    expect(container.textContent).not.toContain(
      'Selected artifact failed integrity check');
    expect(getByRole(container, 'button', {
      name: 'Download Draft answers TXT',
    })).toBeTruthy();
    expect((getByRole(container, 'textbox', {
      name: 'Kit question',
    }) as HTMLTextAreaElement).value).toBe('Regenerated question?');
    expect((getByRole(container, 'textbox', {
      name: 'Kit answer',
    }) as HTMLTextAreaElement).value).toBe('Edited reviewed text retained');
    expect((getByRole(container, 'checkbox', {
      name: 'I reviewed this exact answer for this kit',
    }) as HTMLInputElement).checked).toBe(true);
    expect(container.textContent).toContain('1 reviewed answer');
  });

  it('presents a partially repaired version with unresolved missing artifact and preserved downloads', () => {
    const repaired = completeDownloadManifest();
    repaired.manifest_version = 2;
    repaired.artifacts.cover_letter = {
      artifact_type: 'cover_letter',
      state: 'missing',
      review_required: true,
      states: ['generation_failed'],
      generation_error: 'DOCUMENT_DIGEST_INVALID',
    };
    const html = renderToStaticMarkup(<ApplicationKitReviewView manifest={repaired}
      error={null} loading={false} onPrepare={() => {}}
      profileId={PROFILE_ID} applicationId={APPLICATION_ID} />);
    expect(html).toContain('Saved kit version 2');
    expect(html).toContain(
      '<strong>Cover letter</strong>: Not prepared yet (missing)');
    expect(html).toContain('Generation failed. Check your inputs and try again.');
    expect(html).not.toContain('Selected artifact failed integrity check');
    const downloads = applicationKitArtifactDownloads(
      repaired, PROFILE_ID, APPLICATION_ID);
    expect(downloads.some(download => download.artifact_name === 'cover_letter'))
      .toBe(false);
    expect(downloads.some(download => download.artifact_name === 'draft_answers'))
      .toBe(true);
    expect(downloads.some(download => download.artifact_name === 'tailored_resume'))
      .toBe(true);
  });

  it('reuses the latest prepared manifest on an identical retry and retains typed text for review', async () => {
    const base = completeDownloadManifest();
    const partial = {
      ...base,
      manifest_id: '2'.repeat(64),
      identity_sha256: '2'.repeat(64),
      manifest_version: 2,
      artifacts: {
        ...base.artifacts,
        draft_answers: {
          ...base.artifacts.draft_answers,
          version: 2,
          state: 'review_required',
          review_required: true,
          states: ['unsupported'],
        },
        follow_up: {
          artifact_type: 'follow_up',
          state: 'missing',
          review_required: false,
        },
      },
    };
    const latest = {
      ...base,
      manifest_id: '3'.repeat(64),
      identity_sha256: '3'.repeat(64),
      manifest_version: 3,
      job: { ...base.job, fingerprint: 'e'.repeat(64) },
      artifacts: {
        ...base.artifacts,
        tailored_resume: {
          ...base.artifacts.tailored_resume,
          state: 'review_required',
          review_required: true,
          states: ['stale'],
        },
        cover_letter: {
          ...base.artifacts.cover_letter,
          state: 'review_required',
          review_required: true,
          states: ['stale'],
        },
        draft_answers: {
          ...base.artifacts.draft_answers,
          version: 2,
          state: 'review_required',
          review_required: true,
          states: ['stale', 'unsupported'],
        },
        follow_up: {
          artifact_type: 'follow_up',
          state: 'missing',
          review_required: false,
        },
      },
    };
    let latestReads = 0;
    mockedApi.mockImplementation((path, init) => {
      const value = String(path);
      if (value.endsWith('/application-kit-manifests/latest')) {
        latestReads += 1;
        return Promise.resolve(partial) as never;
      }
      if (value === `/profiles/${encodeURIComponent(PROFILE_ID)}/applications/${encodeURIComponent(APPLICATION_ID)}`) {
        return Promise.resolve({
          id: APPLICATION_ID, job_id: JOB_ID, profile_version: PROFILE_VERSION,
        }) as never;
      }
      if (init?.method === 'POST') {
        return Promise.resolve(latest) as never;
      }
      return Promise.resolve(partial) as never;
    });
    await act(async () => {
      root.render(<ApplicationKitReview profileId={PROFILE_ID} applicationId={APPLICATION_ID} />);
    });
    await waitFor(() => {
      expect(container.textContent).toContain('Saved kit version 2');
    });
    await act(async () => {
      fireEvent.click(getByRole(container, 'button', { name: 'Add kit answer' }));
    });
    await waitFor(() => {
      expect(getByRole(container, 'textbox', { name: 'Kit question' })).toBeTruthy();
    });
    await act(async () => {
      fireEvent.change(getByRole(container, 'textbox', { name: 'Kit question' }), {
        target: { value: 'Retried question?' },
      });
      fireEvent.change(getByRole(container, 'textbox', { name: 'Kit answer' }), {
        target: { value: 'Typed text kept separate from manifest' },
      });
      fireEvent.click(getByRole(container, 'checkbox', {
        name: 'I reviewed this exact answer for this kit',
      }));
    });
    expect(container.textContent).toContain('1 reviewed answer');
    await act(async () => {
      fireEvent.click(getByRole(container, 'button', { name: 'Prepare kit for review' }));
    });
    await waitFor(() => {
      expect(container.textContent).toContain('Saved kit version 3');
    });
    expect(mockedApi).toHaveBeenCalledWith(
      '/profiles/p%201/applications/a%2F2/application-kit-manifest',
      {
        method: 'POST',
        body: JSON.stringify({
          generate: true,
          expected_profile_version: PROFILE_VERSION,
          expected_manifest_version: 2,
          answers: [{
            question: 'Retried question?',
            text: 'Typed text kept separate from manifest',
            reviewed: true,
          }],
        }),
      },
    );
    expect(latestReads).toBe(1);
    expect(queryByRole(container, 'alert')).toBeNull();
    expect(container.textContent).toContain('Stale profile or job input');
    expect(container.textContent).toContain(
      'Follow-up draft: Not prepared yet (missing)');
    expect(() => getByRole(container, 'button', {
      name: 'Download Draft answers TXT',
    })).toThrow();
    expect(() => getByRole(container, 'button', {
      name: 'Download Follow-up draft TXT',
    })).toThrow();
    expect((getByRole(container, 'textbox', {
      name: 'Kit question',
    }) as HTMLTextAreaElement).value).toBe('Retried question?');
    expect((getByRole(container, 'textbox', {
      name: 'Kit answer',
    }) as HTMLTextAreaElement).value).toBe('Typed text kept separate from manifest');
    expect((getByRole(container, 'checkbox', {
      name: 'I reviewed this exact answer for this kit',
    }) as HTMLInputElement).checked).toBe(true);
    expect(container.textContent).toContain('1 reviewed answer');
  });
});
