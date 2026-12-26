// @vitest-environment jsdom
import { existsSync, readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import React from 'react';
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { renderToStaticMarkup } from 'react-dom/server';
import { fireEvent } from '@testing-library/dom';
import { JSDOM } from 'jsdom';
import { describe, expect, it } from 'vitest';
import { CAREER_STORY_ALLOWED_USES, CareerStoryBank, isStoryDraftSaveReady, isStoryRevisionReusable, type CareerStory } from './career-story-bank';

const cssPath = existsSync(resolve(process.cwd(), 'src/career-stories.css'))
  ? resolve(process.cwd(), 'src/career-stories.css')
  : resolve(process.cwd(), 'apps/web/src/career-stories.css');
const css = readFileSync(cssPath, 'utf8');
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const stories: CareerStory[] = [{
  storyId: 'story-1',
  revisions: [
    {
      revisionId: 'rev-1', revision: 1, createdAt: '2026-10-08T12:00:00Z',
      title: 'Improved service reliability', situation: 'A service had recurring outages.',
      task: 'Improve reliability.', action: 'Added health checks and alerts.', result: 'Incidents became easier to detect.',
      factIds: ['fact-1'], allowedUses: ['RESUME', 'INTERVIEW_PREPARATION'], factFingerprints: [{factId: 'fact-1', fingerprint: 'fact-v1'}], provenance: ['fact-1'], staleFactIds: [], isLatest: false, reviewStatus: 'PENDING', reviewedAt: null,
    },
    {
      revisionId: 'rev-2', revision: 2, createdAt: '2026-10-08T13:00:00Z',
      title: 'Improved service reliability', situation: 'A service had recurring outages.',
      task: 'Improve reliability.', action: 'Added health checks and alerts.', result: 'Incidents became easier to detect.',
      factIds: ['fact-1'], allowedUses: ['RESUME', 'INTERVIEW_PREPARATION'], factFingerprints: [{factId: 'fact-1', fingerprint: 'fact-v1'}], provenance: ['fact-1'], staleFactIds: [], isLatest: true, reviewStatus: 'APPROVED', reviewedAt: '2026-10-08T14:00:00Z',
    },
  ],
}];

describe('career story bank', () => {
  it('makes reuse unavailable until the exact revision is explicitly reviewed', () => {
    const approvedFacts = [{factId: 'fact-1', kind: 'accomplishment', text: 'Added service health checks', source: 'Acme work history', verified: true, userApproved: true}];
    const draft = {factIds: ['fact-1'], allowedUses: ['RESUME']};
    expect(isStoryRevisionReusable(stories[0].revisions[0], approvedFacts)).toBe(false);
    expect(isStoryRevisionReusable(stories[0].revisions[1], approvedFacts)).toBe(true);
    expect(isStoryRevisionReusable(stories[0].revisions[1], [])).toBe(false);
    expect(isStoryRevisionReusable({...stories[0].revisions[1], allowedUses: []}, approvedFacts)).toBe(false);
    expect(isStoryRevisionReusable({...stories[0].revisions[1], reviewStatus: 'REJECTED'}, approvedFacts)).toBe(false);
    expect(isStoryRevisionReusable({...stories[0].revisions[1], staleFactIds: ['fact-1']}, approvedFacts)).toBe(false);
    expect(isStoryRevisionReusable({...stories[0].revisions[1], isLatest: false}, approvedFacts)).toBe(false);
    expect(isStoryDraftSaveReady(draft, approvedFacts)).toBe(true);
    expect(isStoryDraftSaveReady({...draft, allowedUses: []}, approvedFacts)).toBe(false);
    expect(isStoryDraftSaveReady({...draft, factIds: []}, approvedFacts)).toBe(false);
    expect(isStoryDraftSaveReady(draft, [{...approvedFacts[0], verified: false}])).toBe(false);
    expect(CAREER_STORY_ALLOWED_USES.map(use => use.value)).toEqual([
      'RESUME', 'COVER_LETTER', 'APPLICATION_ANSWER', 'INTERVIEW_PREPARATION',
    ]);
  });

  it('shows immutable revision history, approved fact links and provenance', () => {
    const html = renderToStaticMarkup(<CareerStoryBank
      stories={stories}
      approvedFacts={[{factId: 'fact-1', kind: 'accomplishment', text: 'Added service health checks', source: 'Acme work history', verified: true, userApproved: true}]}
      onCreateRevision={async () => ({storyId: stories[0].storyId, revision: stories[0].revisions[1]})}
      onReviewRevision={async () => stories[0].revisions[1]}
    />);

    expect(html).toContain('Revision 1');
    expect(html).toContain('Revision 2');
    expect(html).toContain('Added service health checks');
    expect(html).toContain('Acme work history');
    expect(html).toContain('Review this revision');
    expect(html).toContain('STORY REVIEW STATUS: APPROVED');
    expect(html).toContain('FACT VERIFIED');
    expect(html).toContain('FACT USER-APPROVED');
    expect(html).toContain('Allowed uses:</strong> Resume');
    expect(html).toContain('Linked fact fingerprint: fact-v1');
    expect(html).toMatch(/Revision 1[\s\S]*?STORY REVIEW STATUS: PENDING[\s\S]*?UNAVAILABLE FOR REUSE/i);
    expect(html).toMatch(/Revision 2[\s\S]*?STORY REVIEW STATUS: APPROVED[\s\S]*?AVAILABLE FOR REUSE/i);
  });

  it('offers a create action and states review is required before reuse', () => {
    const html = renderToStaticMarkup(<CareerStoryBank
      stories={stories.slice(0, 0)}
      approvedFacts={[]}
      onCreateRevision={async () => ({storyId: stories[0].storyId, revision: stories[0].revisions[1]})}
      onReviewRevision={async () => stories[0].revisions[1]}
    />);

    expect(html).toContain('New career story');
    expect(html).toContain('Save as new revision');
    expect(html).toContain('A saved revision is unavailable for reuse until you review that exact revision.');
    expect(html).toContain('Allowed uses');
    expect(html).toContain('Allow use: Resume');
    expect(html).toContain('Allow use: Cover letter');
    expect(html).toContain('Allow use: Application answer');
    expect(html).toContain('Allow use: Interview preparation');
    expect(html).toContain('Select at least one allowed use and one currently verified, user-approved fact before saving.');
    expect(html).toMatch(/<button type="submit"[^>]*disabled=""[^>]*>Save as new revision/i);
  });

  it('renders a single Career story bank heading, RecordTable rows, EmptyState, and wrapped fingerprints', () => {
    const populatedHtml = renderToStaticMarkup(<CareerStoryBank
      stories={stories}
      approvedFacts={[{factId: 'fact-1', kind: 'accomplishment', text: 'Added service health checks', source: 'Acme work history', verified: true, userApproved: true}]}
      onCreateRevision={async () => ({storyId: stories[0].storyId, revision: stories[0].revisions[1]})}
      onReviewRevision={async () => stories[0].revisions[1]}
    />);
    expect((populatedHtml.match(/<h2[^>]*>Career story bank<\/h2>/g) || []).length).toBe(1);
    expect(populatedHtml).toContain('role="table"');
    expect(populatedHtml).toContain('aria-label="Saved career stories"');
    expect(populatedHtml).toContain('class="career-story-fingerprint"');
    expect(populatedHtml).toMatch(/aria-describedby="career-story-reuse-story-1"[^>]*><strong>Improved service reliability<\/strong><\/button>/);

    const emptyHtml = renderToStaticMarkup(<CareerStoryBank
      stories={[]}
      approvedFacts={[]}
      onCreateRevision={async () => ({storyId: stories[0].storyId, revision: stories[0].revisions[1]})}
      onReviewRevision={async () => stories[0].revisions[1]}
    />);
    expect(emptyHtml).toContain('class="empty-state"');
    expect(emptyHtml).toContain('No career stories yet.');
    expect(emptyHtml).toContain('Start a story');
  });

  it('does not present an unverified linked claim as established fact', () => {
    const html = renderToStaticMarkup(<CareerStoryBank
      stories={stories}
      approvedFacts={[{factId: 'fact-1', kind: 'accomplishment', text: 'Added service health checks', source: 'Acme work history', verified: false, userApproved: true}]}
      onCreateRevision={async () => ({storyId: stories[0].storyId, revision: stories[0].revisions[1]})}
      onReviewRevision={async () => stories[0].revisions[1]}
    />);

    expect(html).toContain('FACT NOT VERIFIED');
    expect(html).toContain('FACT USER-APPROVED');
    expect(html).toContain('This fact is not verified; its linked story text is not established as true.');
    expect(html).toContain('UNAVAILABLE FOR REUSE');
  });

  it('displays legacy unstructured text without parsing it as verified STAR fields', () => {
    const legacyStory: CareerStory = {
      storyId: 'legacy-story',
      revisions: [{
        revisionId: 'legacy-rev', revision: 1, createdAt: '2026-10-08T13:00:00Z',
        title: 'Legacy note', situation: '', task: '', action: '', result: '', factIds: [],
        allowedUses: [], provenance: [], staleFactIds: [], isLatest: true, reviewStatus: 'PENDING', reviewedAt: null,
        unstructuredText: 'Led a migration and improved reliability.',
      }],
    };
    const html = renderToStaticMarkup(<CareerStoryBank
      stories={[legacyStory]}
      approvedFacts={[]}
      onCreateRevision={async () => ({storyId: legacyStory.storyId, revision: legacyStory.revisions[0]})}
      onReviewRevision={async () => legacyStory.revisions[0]}
    />);

    expect(html).toContain('Legacy unstructured story text (not parsed as STAR fields)');
    expect(html).toContain('Led a migration and improved reliability.');
    expect(html).toContain('UNAVAILABLE FOR REUSE');
    expect(html).not.toContain('career-story-star-dl');
  });

  it('keeps current story state and the highest-value action visible while revision detail is progressive', () => {
    const latestPendingStories: CareerStory[] = [{
      storyId: 'story-1',
      revisions: [
        { ...stories[0].revisions[0], reviewStatus: 'APPROVED', reviewedAt: '2026-10-08T14:00:00Z' },
        { ...stories[0].revisions[1], reviewStatus: 'PENDING', reviewedAt: null },
      ],
    }];
    const html = renderToStaticMarkup(<CareerStoryBank
      stories={latestPendingStories}
      approvedFacts={[{ factId: 'fact-1', kind: 'accomplishment', text: 'Added service health checks', source: 'Acme work history', verified: true, userApproved: true }]}
      onCreateRevision={async () => ({ storyId: 'story-1', revision: latestPendingStories[0].revisions[1] })}
      onReviewRevision={async () => latestPendingStories[0].revisions[1]}
    />);
    const doc = new JSDOM(html).window.document;

    // The selected story's state and highest-value save action stay visible, not inside a disclosure.
    const editorState = doc.querySelector('.career-story-editor-state');
    expect(editorState?.closest('details')).toBeNull();
    expect(editorState?.textContent).toContain('Pending');
    expect(editorState?.textContent).toContain('Unavailable for reuse');
    const newStoryButton = [...doc.querySelectorAll('button')].find(button => button.textContent?.includes('New career story'));
    const saveButton = [...doc.querySelectorAll('button')].find(button => button.textContent?.includes('Save as new revision'));
    expect(newStoryButton?.className).toContain('ui-button-secondary');
    expect(saveButton?.className).toContain('ui-button-primary');

    // Latest revision appears first with review state visible; detailed text and sourcing are native closed disclosures.
    const articles = [...doc.querySelectorAll('article.career-story-revision')];
    expect(articles.map(article => article.getAttribute('aria-label'))).toEqual(['Revision 2', 'Revision 1']);
    expect(articles[0].querySelector('.career-story-revision-head')?.closest('details')).toBeNull();
    expect(articles[0].querySelector('.career-story-revision-head')?.textContent).toContain('STORY REVIEW STATUS: PENDING');
    const disclosures = [...doc.querySelectorAll('details.career-story-revision-disclosure')];
    expect(disclosures).toHaveLength(2);
    for (const disclosure of disclosures) {
      expect(disclosure.hasAttribute('open')).toBe(false);
      const summary = disclosure.querySelector(':scope > summary');
      expect(summary?.textContent).toContain('Review story text, facts and sources');
      expect(disclosure.querySelector('.career-story-revision-detail')).toBeTruthy();
    }
    expect(disclosures[0].textContent).toContain('Added service health checks');
    expect(disclosures[0].textContent).toContain('Acme work history');
    expect(disclosures[0].textContent).toContain('Linked fact fingerprint: fact-v1');
    expect(disclosures[0].textContent).toContain('Story provenance references: fact-1');

    // Current review confirmation and actions stay reachable without opening secondary detail.
    const reviewBox = articles[0].querySelector<HTMLInputElement>('input[type="checkbox"]');
    expect(reviewBox?.closest('details')).toBeNull();
    expect(reviewBox?.getAttribute('aria-label')).toBe('I reviewed Revision 2 and confirm it is accurate');
    const reviewButton = [...articles[0].querySelectorAll('button')].find(button => button.textContent?.trim() === 'Review this revision');
    expect(reviewButton?.closest('details')).toBeNull();
    // Confirmation remains required before the current review action enables.
    expect(reviewBox?.checked).toBe(false);
    expect(reviewButton?.disabled).toBe(true);
    const editButtons = [...articles[0].querySelectorAll('button')].filter(button => button.textContent?.includes('Edit Revision 2 as new revision'));
    expect(editButtons[0].closest('details')).toBeNull();
  });

  it('does not offer review on a superseded pending revision while keeping its history available', () => {
    const html = renderToStaticMarkup(<CareerStoryBank
      stories={stories}
      approvedFacts={[{ factId: 'fact-1', kind: 'accomplishment', text: 'Added service health checks', source: 'Acme work history', verified: true, userApproved: true }]}
      onCreateRevision={async () => ({ storyId: stories[0].storyId, revision: stories[0].revisions[1] })}
      onReviewRevision={async () => stories[0].revisions[1]}
    />);
    const doc = new JSDOM(html).window.document;
    const revisions = [...doc.querySelectorAll('article.career-story-revision')];
    expect(revisions.map(article => article.getAttribute('aria-label'))).toEqual(['Revision 2', 'Revision 1']);
    const superseded = revisions[1];
    expect(superseded.querySelector('input[type="checkbox"]')).toBeNull();
    expect(superseded.textContent).toContain('Only the latest pending revision can be reviewed. Edit this revision to create a new pending version.');
    const disabledReview = [...superseded.querySelectorAll('button')].find(button => button.textContent?.trim() === 'Review this revision');
    expect(disabledReview?.disabled).toBe(true);
    expect(superseded.querySelector('.career-story-revision-head')?.textContent).toContain('STORY REVIEW STATUS: PENDING');
    expect(superseded.querySelector('.career-story-revision-head')?.textContent).toContain('UNAVAILABLE FOR REUSE');
  });

  it('supports Home, End and arrow keyboard focus in the saved story list', async () => {
    const secondStory: CareerStory = {
      ...stories[0],
      storyId: 'story-2',
      revisions: stories[0].revisions.map(revision => ({ ...revision, title: 'Second synthetic story' })),
    };
    const host = document.createElement('div');
    document.body.append(host);
    const root = createRoot(host);
    await act(async () => root.render(<CareerStoryBank
      stories={[stories[0], secondStory]}
      approvedFacts={[{ factId: 'fact-1', kind: 'accomplishment', text: 'Added service health checks', source: 'Acme work history', verified: true, userApproved: true }]}
      onCreateRevision={async () => ({ storyId: stories[0].storyId, revision: stories[0].revisions[1] })}
      onReviewRevision={async () => stories[0].revisions[1]}
    />));
    const buttons = [...host.querySelectorAll<HTMLButtonElement>('button.career-story-select-button')];
    expect(buttons).toHaveLength(2);
    buttons[1].focus();
    fireEvent.keyDown(buttons[1], { key: 'Home' });
    expect(document.activeElement).toBe(buttons[0]);
    fireEvent.keyDown(buttons[0], { key: 'End' });
    expect(document.activeElement).toBe(buttons[1]);
    fireEvent.keyDown(buttons[1], { key: 'ArrowUp' });
    expect(document.activeElement).toBe(buttons[0]);
    fireEvent.keyDown(buttons[0], { key: 'ArrowDown' });
    expect(document.activeElement).toBe(buttons[1]);
    await act(async () => root.unmount());
    host.remove();
  });

  it('uses semantic tokens, visible disclosure focus and reduced-motion handling', () => {
    const withoutComments = css.replace(/\/\*[\s\S]*?\*\//g, '');
    expect(withoutComments).not.toMatch(/#[0-9a-fA-F]{3,8}\b/);
    expect(withoutComments).not.toMatch(/\b(?:rgb|rgba|hsl|hsla|oklch)\s*\(/i);
    expect(withoutComments).not.toMatch(/[\s:]-(?:clamp|min|max|var)\(/);
    expect(withoutComments).toContain('.career-story-revision-disclosure > summary:focus-visible');
    expect(withoutComments).toContain('outline: 3px solid var(--color-focus);');
    expect(withoutComments).toContain('.career-story-select-button:focus-visible');
    expect(withoutComments).toContain('min-height: var(--height-control-touch);');
    expect(withoutComments).toContain('@media (prefers-reduced-motion: reduce)');
    expect(withoutComments).toMatch(/@media \(prefers-reduced-motion: reduce\)[\s\S]*?\.career-story-disclosure-icon[\s\S]*?transition: none;/);
  });
});
