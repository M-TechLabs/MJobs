import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';
import { MAIN_TABS, tabTitle } from './navigation';

const mainSource = readFileSync(new URL('./main.tsx', import.meta.url), 'utf8');
const savedSearchesPanelSource = readFileSync(new URL('./saved-searches-panel.tsx', import.meta.url), 'utf8');
const navigationSource = readFileSync(new URL('./navigation.tsx', import.meta.url), 'utf8');
const indexSource = readFileSync(new URL('../index.html', import.meta.url), 'utf8');

describe('web entrypoint characterization', () => {
  it('keeps the requirement primary navigation order, labels, and titles', () => {
    expect(MAIN_TABS.map(tab => [tab, tabTitle(tab)])).toEqual([
      ['Dashboard', 'Your opportunities at a glance.'],
      ['Jobs', 'Find your next opportunity.'],
      ['Saved Searches', 'Manage reusable job searches.'],
      ['Companies', 'Explore company sources.'],
      ['Applications', 'Track application progress.'],
      ['Review Queue', 'Review application blockers.'],
      ['Documents', 'Review and manage your saved documents.'],
      ['Automation', 'See automation at a glance.'],
      ['Sources', 'Choose where to look.'],
      ['Analytics', 'Understand your activity and outcomes.'],
      ['Settings', 'Configure workspace settings.'],
      ['Diagnostics', 'Review recorded failures and recovery options.'],
    ]);
  });

  it('keeps first-run actions mapped to their current tabs and anchors', () => {
    expect(navigationSource).toContain(
      "'create-profile':{tab:'Profile',anchor:'create-profile'}",
    );
    expect(navigationSource).toContain(
      "'upload-resume':{tab:'Profile',anchor:'upload-resume'}",
    );
    expect(navigationSource).toContain(
      "'review-extracted-facts':{tab:'Profile',anchor:'review-extracted-facts'}",
    );
    expect(navigationSource).toContain(
      "'configure-desired-jobs':{tab:'Sources',anchor:'configure-desired-jobs'}",
    );
    expect(navigationSource).toContain(
      "'configure-location':{tab:'Profile',anchor:'configure-location'}",
    );
    expect(navigationSource).toContain(
      "'configure-application-preferences':{tab:'Profile',anchor:'configure-application-preferences'}",
    );
    expect(navigationSource).toContain(
      "'configure-ai':{tab:'AI Settings',anchor:''}",
    );
    expect(navigationSource).toContain(
      "'enable-sources':{tab:'Sources',anchor:'enable-sources'}",
    );
  });

  it('keeps tab changes as the navigation cancellation seam', () => {
    expect(mainSource).toMatch(
      /function setTab\(next:Tab\) \{\s*\+\+navigationSequence\.current;\s*\+\+appSequence\.current;\s*setApplicationLoading\(null\);\s*applicationRestoreProfile\.current=profileRef\.current;\s*setTabState\(next\);[\s\S]*?\n  \}/,
    );
  });

  it('keeps default resume tailoring preview-bound and preserves explicit OFF and reviewed preparation scope', () => {
    expect(mainSource).toContain('const [tailorResume,setTailorResume]=useState(true);');
    expect(mainSource).toMatch(/setTailorResume\(true\);setIncludeResumeContact\(false\);setResumeSelection\(null\);setResumeAlignmentPreview\(null\)/);
    expect(mainSource).toContain('tailor_resume:tailorResume');
    expect(mainSource).toContain('setTailorResume(e.target.checked);setResumeSelection(null);setResumeAlignmentPreview(null);');
    expect(mainSource).toContain('resumeAlignmentPreview.profileVersion!==editor.version');
    expect(mainSource).toContain("...(tailorResume&&activeAlignmentPreview?{expected_profile_version:activeResumeSelection?.version||activeAlignmentPreview.profileVersion,expected_job_fingerprint:activeAlignmentPreview.jobFingerprint}:{})");
    expect(mainSource).toContain('...(tailorResume&&activeResumeSelection?{tailor_fact_ids:activeResumeSelection.ids}:{}),');
    expect(mainSource).toContain("if(tailorResume&&activeResumeSelection?.rewrites.some(item=>!item.reviewed))throw new Error('Review each rewritten resume fact before preparing documents.')");
  });

  it('passes the accepted Jobs view and falls back to current visibility only for legacy responses', () => {
    expect(mainSource.replace(/\s+/g, '')).toContain(
      'jobComparisonClient.compare(request.profile_id,request.search_profile_id,request.job_ids,' +
      'comparisonJobsScope.membershipContext===undefined?' +
      '{include_dismissed:showDismissed,include_blacklisted:showBlacklisted}:undefined,' +
      'comparisonJobsScope.membershipContext,)',
    );
  });

  it('keeps any-title saved searches editable and unchanged on save', () => {
    expect(mainSource).toContain('required={!editingSearchId}');
    expect(mainSource).toContain("const titles=existingTitles&&searchTitles===existingTitles.join('\\n')");
  });

  it('keeps Jobs-filter snapshots view-only for collection and resume controls', () => {
    expect(mainSource).toContain('return search?.criteria.job_filters!=null;');
    expect(savedSearchesPanelSource).toContain('return !!search.criteria.job_filters;');
    expect(savedSearchesPanelSource).toContain('Shows jobs already in this workspace.');
    expect(savedSearchesPanelSource).toContain('{!viewOnly && (');
  });

  it('initializes the theme before mounting the localized app in the document root', () => {
    expect(indexSource).toContain('<div id="root"></div>');
    expect(mainSource).toMatch(
      /initializeTheme\(\);\s*createRoot\(document\.getElementById\('root'\)!\)\.render\(<React\.StrictMode><LocaleProvider><App\/><\/LocaleProvider><\/React\.StrictMode>\);/,
    );
  });

  it('mounts the resume impact panel only for the exact profile version and job fingerprint', () => {
    expect(mainSource).toContain("import { ResumeImpactAnalysisConnected } from './resume-impact-analysis';");
    expect(mainSource).toContain(`<ResumeImpactAnalysisConnected key={\`impact:\${profileId}:\${detail.id}:\${editor.version}:\${detail.alignment_fingerprint}\`} profileId={profileId} jobId={detail.id} profileVersion={editor.version} jobFingerprint={detail.alignment_fingerprint}/>`);
  });

  it('mounts job and application task views and opens the linked application from reminders', () => {
    expect(mainSource).toContain("import { ApplicationJobTasks, JobTasks, type JobTaskApplicationOption } from './job-tasks';");
    expect(mainSource).toContain('applications={apps.filter(app=>app.profile_id===profileId&&app.job_id===detail.id)');
    expect(mainSource).toContain('applicationId={selectedApp.id} client={jobTasksClient}');
    expect(mainSource).toContain('onOpenApplication={applicationId=>{void showApp(applicationId)');
  });

  it('opens a saved manual capture before optional automatic rescore without queue polling', () => {
    const start = mainSource.indexOf('async function saveManualCapture()');
    const end = mainSource.indexOf('async function showJob(id:string)', start);
    expect(start).toBeGreaterThan(-1);
    expect(end).toBeGreaterThan(start);
    const body = mainSource.slice(start, end);
    expect(body.indexOf('await showJob(result.job.id)')).toBeGreaterThan(-1);
    expect(body.indexOf('await showJob(result.job.id)')).toBeLessThan(
      body.indexOf('startManualCaptureRescore('),
    );
    expect(body).toContain('startManualCaptureRescore(');
    expect(body).toContain('result.job.company_id');
    expect(body).not.toContain("queue('/matches'");
  });

});
