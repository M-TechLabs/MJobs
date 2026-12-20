import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { CareerStoryBankConnected, groupCareerStories, toCareerStoryBankRows } from './career-story-bank-connected';

const row = {
  story_id: 'revision-1', story_key: 'story-1', revision: 1,
  kind: 'STAR_STORY', title: 'Reduced report latency',
  text: 'MJobs-Career-Story/1\n{"type":"mjobs.career-story","version":1,"situation":"Reports were slow.","task":"Improve them.","action":"Optimized queries.","result":"Reports ran faster."}',
  fact_ids: ['python'], fact_fingerprints: [{fact_id: 'python', fingerprint: 'fact-v1'}],
  tags: ['performance'], allowed_uses: ['RESUME'], review_status: 'PENDING',
  review_note: null, reviewed_at: null, created_at: '2026-10-08T12:00:00Z',
  is_latest: true, reusable: false, stale_fact_ids: [],
};

describe('connected career story bank mapping', () => {
  it('preserves stable story and revision identities, authored STAR text, provenance, and review state', () => {
    const stories = groupCareerStories([row]);
    expect(stories).toHaveLength(1);
    expect(stories[0].storyId).toBe('story-1');
    expect(stories[0].revisions[0]).toMatchObject({
      revisionId: 'revision-1', revision: 1, title: 'Reduced report latency',
      situation: 'Reports were slow.', task: 'Improve them.',
      action: 'Optimized queries.', result: 'Reports ran faster.',
      factIds: ['python'], factFingerprints: [{factId: 'python', fingerprint: 'fact-v1'}],
      allowedUses: ['RESUME'], reviewStatus: 'PENDING', reviewedAt: null,
      isLatest: true, staleFactIds: [],
    });
  });

  it('maps profile facts to only explicit evidence and approval fields', () => {
    expect(toCareerStoryBankRows([{id:'python',kind:'skill',text:'Python 3.12',source:'Verified work record',verified:true,user_approved:true}])).toEqual([
      {factId:'python',kind:'skill',text:'Python 3.12',source:'Verified work record',verified:true,userApproved:true},
    ]);
  });

  it('renders a single heading with shared SkeletonRows while loading and uses only semantic tokens in career-stories.css', () => {
    const html = renderToStaticMarkup(<CareerStoryBankConnected
      profileId="profile-1"
      facts={[]}
      api={async () => ({ profile_id: 'profile-1', stories: [] }) as never}
    />);
    expect((html.match(/<h2[^>]*>Career story bank<\/h2>/g) || []).length).toBe(1);
    expect(html).toContain('class="skeleton-rows"');
    expect(html).toContain('role="status"');

    const css = readFileSync(fileURLToPath(new URL('./career-stories.css', import.meta.url)), 'utf8');
    const cssWithoutComments = css.replace(/\/\*[\s\S]*?\*\//g, '');
    expect(cssWithoutComments).not.toMatch(/#[0-9a-fA-F]{3,8}\b/);
    expect(cssWithoutComments).not.toMatch(/[\s:]-(?:clamp|min|max|var)\(/);
    expect(cssWithoutComments).toContain('overflow-wrap: anywhere');
  });
});
