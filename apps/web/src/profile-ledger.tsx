import React, { useEffect, useRef, useState } from 'react';
import { ApplicationRoutePreference, type ApplicationRoutePreferenceValue } from './application-route-preference';
import {
  ProfileApplicationRules,
  type ProfileApplicationRulesValue,
} from './application-rules-profile';
import {
  CareerFactRejection,
  CareerFactReviewReload,
  FACT_REVIEW_VERSION_MISMATCH_MESSAGE,
  hasUnsavedProfileDraft,
  type FactRejection,
} from './career-fact-rejection';
import { CompanyDiscoveryPolicy, type CompanyDiscoveryPolicyValue } from './company-discovery-policy';
import { DataExport } from './data-export';
import { ProfileRestore } from './profile-restore';
import { ResumeLibrary, type Extraction, type Resume } from './resume-library';
import {
  SENSITIVE_ANSWER_CATEGORIES,
  SensitiveAnswerPolicy,
  type SensitiveAnswerPolicyValue,
} from './sensitive-answer-policy';
import { SettingsTransfer } from './settings-transfer';
import { SheetsTrackerPreview } from './sheets-tracker-preview';
import {
  Button,
  EmptyState,
  ErrorState,
  Field,
  LedgerSection,
  PageHeader,
  SkeletonRows,
  StatusChip,
} from './ui/components';
import './profile-screen.css';

export type ProfileFact = {
  id: string;
  fact_id?: string;
  kind: string;
  text: string;
  source: string;
  confidence: number;
  verified: boolean;
  user_approved: boolean;
};

export type ProfileAnswer = Omit<ProfileFact, 'kind' | 'fact_id'> & { question?: string };

export type ProfileContact = {
  first_name: string;
  middle_name: string;
  last_name: string;
  preferred_name: string;
  phones: string[];
  address_line1: string;
  address_line2: string;
  city: string;
  state: string;
  postal_code: string;
  country: string;
  linkedin: string;
  github: string;
  portfolio: string;
};

export type ProfilePreferences = {
  desired_roles: string[];
  employment_types: string[];
  work_arrangements: string[];
  shifts: string[];
  max_commute_miles: number | null;
  max_commute_minutes: number | null;
  travel_preference: string;
  salary_expectations: string;
  career_goals: string;
  work_authorization: string;
  sponsorship_needs: string;
  criminal_history_attestation: string;
  minimum_age_attestation: string;
  conflict_of_interest_disclosure: string;
  legal_certifications: string;
  non_compete_obligations: string;
  avoid_terms: string[];
  sensitive_answer_policies: SensitiveAnswerPolicyValue;
  company_discovery: CompanyDiscoveryPolicyValue;
  application_route_preference: ApplicationRoutePreferenceValue;
  application_channel_policy?: 'SINGLE_APPLICATION' | 'SEPARATE_APPLICATIONS';
  application_rules: ProfileApplicationRulesValue;
  form_preparation_enabled: boolean;
};

export type ProfileRecord = {
  id: string;
  name: string;
  email: string;
  version?: string;
  facts: ProfileFact[];
  answers: ProfileAnswer[];
  contact?: Partial<ProfileContact>;
  preferences?: Partial<ProfilePreferences>;
};

const NAME_FIELDS: ReadonlyArray<{ key: keyof ProfileContact; label: string; autoComplete?: string }> = [
  { key: 'first_name', label: 'First name', autoComplete: 'given-name' },
  { key: 'middle_name', label: 'Middle name', autoComplete: 'additional-name' },
  { key: 'last_name', label: 'Last name', autoComplete: 'family-name' },
  { key: 'preferred_name', label: 'Preferred name', autoComplete: 'nickname' },
];

const LEGAL_DECLARATIONS = [
  { key: 'criminal_history_attestation', id: 'profile-criminal-history', label: 'Criminal history declaration' },
  { key: 'minimum_age_attestation', id: 'profile-minimum-age', label: 'Minimum age declaration' },
  { key: 'conflict_of_interest_disclosure', id: 'profile-conflicts', label: 'Conflicts of interest disclosure' },
  { key: 'legal_certifications', id: 'profile-legal-certifications', label: 'Legal certifications' },
  { key: 'non_compete_obligations', id: 'profile-non-compete', label: 'Non-compete obligations' },
] as const;

const ADDRESS_FIELDS: ReadonlyArray<{ key: keyof ProfileContact; label: string; autoComplete?: string }> = [
  { key: 'address_line1', label: 'Address line 1', autoComplete: 'address-line1' },
  { key: 'address_line2', label: 'Address line 2', autoComplete: 'address-line2' },
  { key: 'city', label: 'City', autoComplete: 'address-level2' },
  { key: 'state', label: 'State or province', autoComplete: 'address-level1' },
  { key: 'postal_code', label: 'Postal code', autoComplete: 'postal-code' },
  { key: 'country', label: 'Country', autoComplete: 'country-name' },
];

const LINK_FIELDS: ReadonlyArray<{ key: keyof ProfileContact; label: string; placeholder: string }> = [
  { key: 'linkedin', label: 'LinkedIn', placeholder: 'https://linkedin.com/in/...' },
  { key: 'github', label: 'GitHub', placeholder: 'https://github.com/...' },
  { key: 'portfolio', label: 'Portfolio', placeholder: 'https://...' },
];

const EMPLOYMENT_TYPES: ReadonlyArray<{ value: string; label: string }> = [
  { value: 'FULL_TIME', label: 'Full-time' },
  { value: 'PART_TIME', label: 'Part-time' },
  { value: 'CONTRACT', label: 'Contract' },
  { value: 'CONSULTING', label: 'Consulting' },
  { value: 'PER_DIEM', label: 'Per diem' },
  { value: 'TEMPORARY', label: 'Temporary' },
  { value: 'INTERNSHIP', label: 'Internship' },
];

const WORK_ARRANGEMENTS: ReadonlyArray<{ value: string; label: string }> = [
  { value: 'REMOTE', label: 'Remote' },
  { value: 'HYBRID', label: 'Hybrid' },
  { value: 'ON_SITE', label: 'On-site' },
];

const SHIFT_OPTIONS: ReadonlyArray<{ value: string; label: string }> = [
  { value: 'DAY', label: 'Day' },
  { value: 'EVENING', label: 'Evening' },
  { value: 'NIGHT', label: 'Night' },
  { value: 'FLEXIBLE', label: 'Flexible' },
];

const FACT_KINDS = [
  { value: 'skill', label: 'Skill' },
  { value: 'summary', label: 'Summary' },
  { value: 'experience', label: 'Experience' },
  { value: 'responsibility', label: 'Responsibility' },
  { value: 'education', label: 'Education' },
  { value: 'certification', label: 'Certification' },
  { value: 'project', label: 'Project' },
  { value: 'accomplishment', label: 'Accomplishment' },
  { value: 'technology_experience', label: 'Technology experience' },
] as const;

type CheckboxChipGroupProps = {
  legend: string;
  options: ReadonlyArray<{ value: string; label: string }>;
  selected: string[];
  disabled: boolean;
  onChange: (next: string[]) => void;
};

function CheckboxChipGroup({ legend, options, selected, disabled, onChange }: CheckboxChipGroupProps) {
  const toggle = (value: string, checked: boolean) => {
    const next = checked
      ? Array.from(new Set([...selected, value]))
      : selected.filter(item => item !== value);
    onChange(next);
  };
  return (
    <fieldset className="profile-chip-fieldset">
      <legend>{legend}</legend>
      <div className="profile-chip-options">
        {options.map(option => (
          <label key={option.value} className="profile-chip-option">
            <input
              type="checkbox"
              checked={selected.includes(option.value)}
              disabled={disabled}
              onChange={event => toggle(option.value, event.currentTarget.checked)}
            />
            <span>{option.label}</span>
          </label>
        ))}
      </div>
    </fieldset>
  );
}

export type ProfileLedgerProps = {
  profileId: string;
  profileSaved: boolean;
  editor: ProfileRecord;
  baseline: ProfileRecord | null;
  resumes: Resume[];
  busy: boolean;
  operationMode: string | null;
  factRejectionError: string;
  eligibleFact: (fact: ProfileFact) => boolean;
  currentFactReview: (fact: ProfileFact) => FactRejection | undefined;
  onSubmit: (event: React.FormEvent<HTMLFormElement>) => void;
  onEditorChange: (next: ProfileRecord) => void;
  onContactChange: (key: keyof ProfileContact, value: string) => void;
  onPreferenceChange: (key: keyof Omit<ProfilePreferences, 'application_channel_policy'>, value: unknown) => void;
  onAddFact: () => void;
  onEditFact: (index: number, change: Partial<ProfileFact>) => void;
  onRemoveFact: (index: number) => void;
  onRejectFact: (fact: ProfileFact) => void;
  onReloadFactReview: (discardDraft: boolean) => void;
  onAddAnswer: () => void;
  onEditAnswer: (index: number, change: Partial<ProfileAnswer>) => void;
  onRemoveAnswer: (index: number) => void;
  action: (label: string, run: () => Promise<void>) => Promise<void>;
  onResumesStored: (rows: Resume[]) => void;
  onApplyExtraction: (extraction: Extraction, facts: Set<string>, contact: Set<string>) => void;
  onLoadDemo: () => void;
  onExportSettings: () => Promise<string>;
  onImportSettings: (fileText: string) => Promise<{ ok: boolean; importedCount?: number; errorCode?: string }>;
  onProfileRestored: (profileId: string) => void;
};

function stickyHeaderHeight() {
  if (typeof window === 'undefined' || typeof document === 'undefined'
      || typeof window.getComputedStyle !== 'function') return 0;
  const header = document.querySelector<HTMLElement>('.app-topbar');
  if (!header) return 0;
  const position = window.getComputedStyle(header).position;
  return position === 'sticky' || position === 'fixed' ? header.getBoundingClientRect().height : 0;
}

function activeSectionForViewport(ids: string[], fallback: string) {
  if (typeof window === 'undefined' || typeof document === 'undefined') return fallback;
  const viewportHeight = typeof window.innerHeight === 'number' && window.innerHeight > 0
    ? window.innerHeight
    : 0;
  const probe = stickyHeaderHeight() + Math.min(viewportHeight * 0.25, 120);
  const positions = ids.flatMap(id => {
    const element = document.getElementById(id);
    if (!element) return [];
    const rect = element.getBoundingClientRect();
    if (rect.width === 0 && rect.height === 0) return [];
    return [{ id, top: rect.top }];
  }).sort((left, right) => left.top - right.top);
  if (!positions.length) return fallback;
  const reached = positions.filter(position => position.top <= probe);
  return reached.length ? reached[reached.length - 1].id : positions[0].id;
}

function jumpToSection(id: string) {
  const target = document.getElementById(id);
  if (!target) return;
  const reduced = typeof window !== 'undefined'
    && typeof window.matchMedia === 'function'
    && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const headerHeight = stickyHeaderHeight();
  if (headerHeight > 0 && typeof window.scrollTo === 'function') {
    const top = target.getBoundingClientRect().top + window.scrollY - headerHeight - 16;
    window.scrollTo({ top, behavior: reduced ? 'auto' : 'smooth' });
  } else {
    target.scrollIntoView?.({ behavior: reduced ? 'auto' : 'smooth', block: 'start' });
  }
  if (target instanceof HTMLElement) {
    target.focus({ preventScroll: true });
  }
}

export function ProfileLedger({
  profileId,
  profileSaved,
  editor,
  baseline,
  resumes,
  busy,
  operationMode,
  factRejectionError,
  eligibleFact,
  currentFactReview,
  onSubmit,
  onEditorChange,
  onContactChange,
  onPreferenceChange,
  onAddFact,
  onEditFact,
  onRemoveFact,
  onRejectFact,
  onReloadFactReview,
  onAddAnswer,
  onEditAnswer,
  onRemoveAnswer,
  action,
  onResumesStored,
  onApplyExtraction,
  onLoadDemo,
  onExportSettings,
  onImportSettings,
  onProfileRestored,
}: ProfileLedgerProps) {
  const loadingSelected = Boolean(profileId && editor.id !== profileId);
  const unsaved = baseline ? hasUnsavedProfileDraft(editor, baseline) : false;
  const isNewProfile = !profileId;
  const approvedFactsCount = editor.facts.filter(eligibleFact).length;
  const pendingFactsCount = editor.facts.length - approvedFactsCount;
  const approvedAnswersCount = editor.answers.filter(
    answer => answer.verified && answer.user_approved && answer.confidence >= 80 && Boolean(answer.question),
  ).length;
  const resumeList = editor.id === profileId ? resumes : [];
  const configuredSensitiveCount = SENSITIVE_ANSWER_CATEGORIES.filter(
    category => (editor.preferences?.sensitive_answer_policies?.[category.key]?.mode ?? 'ALWAYS_REQUIRE_REVIEW') !== 'ALWAYS_REQUIRE_REVIEW',
  ).length;
  const discoveryEnabled = editor.preferences?.company_discovery?.company_discovery_enabled ?? true;
  const canManageProfileData = Boolean(profileId && editor.id === profileId);

  const navItems = isNewProfile
    ? [
      { id: 'profile-contact', label: 'Contact' },
      { id: 'profile-facts', label: 'Career facts' },
      { id: 'profile-answers', label: 'Answers' },
      { id: 'profile-resumes', label: 'Resumes' },
      { id: 'profile-preferences', label: 'Preferences' },
      { id: 'profile-data', label: 'Data & backup' },
    ]
    : [
      { id: 'profile-facts', label: 'Career facts' },
      { id: 'profile-answers', label: 'Answers' },
      { id: 'profile-resumes', label: 'Resumes' },
      { id: 'profile-contact', label: 'Contact' },
      { id: 'profile-preferences', label: 'Preferences' },
      { id: 'profile-data', label: 'Data & backup' },
    ];
  const sectionIds = navItems.map(item => item.id).join(' ');
  const [activeSection, setActiveSection] = useState(navItems[0]?.id || 'profile-facts');
  const pendingJumpRef = useRef<{ id: string; expiresAt: number } | null>(null);
  const profileStateLabel = loadingSelected
    ? 'Loading profile'
    : isNewProfile
      ? 'New profile'
      : unsaved
        ? 'Unsaved changes'
        : 'Saved profile';
  const profileStateVariant = isNewProfile || loadingSelected ? 'attribute' : unsaved ? 'stale' : 'current';
  const profileStateIcon = isNewProfile || loadingSelected ? undefined : unsaved ? 'warning' : 'check';

  useEffect(() => {
    if (typeof window === 'undefined' || typeof document === 'undefined') return;
    const ids = sectionIds.split(' ').filter(Boolean);
    const fallback = ids[0] || 'profile-facts';
    const sync = () => {
      const pending = pendingJumpRef.current;
      if (pending) {
        const target = document.getElementById(pending.id);
        const targetRect = target?.getBoundingClientRect();
        const headerHeight = stickyHeaderHeight();
        const scrollMargin = target && typeof window.getComputedStyle === 'function'
          ? Number.parseFloat(window.getComputedStyle(target).scrollMarginTop || '0') || 0
          : 0;
        const expectedTop = headerHeight > 0 ? headerHeight + 16 : scrollMargin;
        const arrived = !!targetRect && Math.abs(targetRect.top - expectedTop) <= 2;
        if (!arrived && Date.now() < pending.expiresAt) return;
        pendingJumpRef.current = null;
      }
      const next = activeSectionForViewport(ids, fallback);
      setActiveSection(current => current === next ? current : next);
    };
    let timer: number | undefined;
    const schedule = () => {
      if (timer !== undefined) window.clearTimeout(timer);
      timer = window.setTimeout(() => {
        timer = undefined;
        sync();
      }, 120);
    };
    const finishScroll = () => {
      if (timer !== undefined) {
        window.clearTimeout(timer);
        timer = undefined;
      }
      pendingJumpRef.current = null;
      sync();
    };
    sync();
    window.addEventListener('scroll', schedule, { passive: true });
    window.addEventListener('scrollend', finishScroll);
    window.addEventListener('resize', sync);
    return () => {
      if (timer !== undefined) window.clearTimeout(timer);
      window.removeEventListener('scroll', schedule);
      window.removeEventListener('scrollend', finishScroll);
      window.removeEventListener('resize', sync);
    };
  }, [sectionIds]);

  const factsSection = (
    <div id="profile-facts" className="profile-anchor-wrap" data-first-run-anchor="review-extracted-facts" tabIndex={-1}>
      <LedgerSection
        title="Career facts"
        description="New or edited facts stay pending until you approve them or explicitly reject an incorrect extraction."
        action={<Button type="button" variant="secondary" disabled={busy || loadingSelected} onClick={onAddFact}>Add fact</Button>}
      >
        <CareerFactReviewReload
          stale={factRejectionError === FACT_REVIEW_VERSION_MISMATCH_MESSAGE}
          hasUnsavedDraft={hasUnsavedProfileDraft(editor, baseline)}
          disabled={busy}
          onReload={() => onReloadFactReview(hasUnsavedProfileDraft(editor, baseline))}
        />
        {factRejectionError && factRejectionError !== FACT_REVIEW_VERSION_MISMATCH_MESSAGE && (
          <div className="profile-error-slot">
            <ErrorState
              title="Could not update fact review"
              problem={factRejectionError}
              recovery="Reload the profile or check your pending fact status before trying again."
            />
          </div>
        )}
        {editor.facts.length === 0 ? (
          <EmptyState
            title="No career facts yet"
            reason="Add a sourced skill, accomplishment, or experience manually, or upload a resume below to review extracted suggestions."
          />
        ) : (
          <div className="profile-record-list">
            {editor.facts.map((fact, index) => {
              const review = currentFactReview(fact);
              const isEligible = eligibleFact(fact);
              const isRejected = review?.review_status === 'REJECTED';
              const chipVariant = isEligible ? 'current' : isRejected ? 'degraded' : 'stale';
              const chipIcon = isEligible ? 'check' : isRejected ? 'warning' : 'clock';
              const chipLabel = isEligible ? 'Eligible' : isRejected ? 'Rejected' : 'Pending';
              const baseId = `profile-fact-${fact.id}`;
              const headingId = `${baseId}-heading`;
              return (
                <fieldset className="fact profile-record-item" key={fact.id} aria-labelledby={headingId}>
                  <div className="profile-record-head">
                    <div id={headingId} className="profile-record-title">
                      <h3>Fact {index + 1}</h3>{' '}
                      <StatusChip variant={chipVariant} icon={chipIcon}>{chipLabel}</StatusChip>
                    </div>
                    <Button
                      type="button"
                      variant="secondary"
                      size="small"
                      disabled={busy}
                      onClick={() => onRemoveFact(index)}
                    >
                      Remove
                    </Button>
                  </div>
                  <div className="profile-field-grid">
                    <Field id={`${baseId}-kind`} label="Type">
                      <select value={fact.kind} onChange={event => onEditFact(index, { kind: event.target.value })}>
                        {FACT_KINDS.map(kind => <option key={kind.value} value={kind.value}>{kind.label}</option>)}
                      </select>
                    </Field>
                    <Field id={`${baseId}-confidence`} label="Confidence (0–100)">
                      <input
                        type="number"
                        min={0}
                        max={100}
                        required
                        value={fact.confidence}
                        onChange={event => onEditFact(index, { confidence: Number(event.target.value) })}
                      />
                    </Field>
                  </div>
                  <Field id={`${baseId}-text`} label="Fact text">
                    <textarea
                      maxLength={10000}
                      value={fact.text}
                      onChange={event => onEditFact(index, { text: event.target.value })}
                    />
                  </Field>
                  <Field id={`${baseId}-source`} label="Evidence / source">
                    <input
                      maxLength={1000}
                      value={fact.source}
                      onChange={event => onEditFact(index, { source: event.target.value })}
                    />
                  </Field>
                  <div className="profile-record-approvals">
                    <label>
                      <input
                        type="checkbox"
                        checked={fact.verified}
                        onChange={event => onEditFact(index, { verified: event.target.checked })}
                      />
                      <span>I verified this fact</span>
                    </label>
                    <label>
                      <input
                        type="checkbox"
                        checked={fact.user_approved}
                        onChange={event => onEditFact(index, { user_approved: event.target.checked })}
                      />
                      <span>I approve its use in documents</span>
                    </label>
                  </div>
                  <CareerFactRejection
                    review={review}
                    pending={!fact.verified && !fact.user_approved}
                    disabled={busy}
                    onReject={() => onRejectFact(fact)}
                  />
                </fieldset>
              );
            })}
          </div>
        )}
        <p className="profile-fact-footnote">
          Only sourced, verified, approved facts with confidence of at least 80 are included.
        </p>
      </LedgerSection>
    </div>
  );

  const answersSection = (
    <section id="profile-answers" className="panel profile-section-host profile-anchor-wrap" tabIndex={-1}>
      <LedgerSection
        title="Reusable application answers"
        description="Matching methods only suggest saved answers. Any substantive edit resets approval."
        action={<Button type="button" variant="secondary" disabled={busy || loadingSelected} onClick={onAddAnswer}>Add answer</Button>}
      >
        {editor.answers.length === 0 ? (
          <EmptyState
            title="No reusable answers yet"
            reason="Save vetted answers to recurring application questions. You still review every answer before use."
          />
        ) : (
          <div className="profile-record-list">
            {editor.answers.map((answer, index) => {
              const approved = answer.verified && answer.user_approved && answer.confidence >= 80 && Boolean(answer.question);
              const baseId = `profile-answer-${answer.id}`;
              const headingId = `${baseId}-heading`;
              return (
                <fieldset className="fact profile-record-item" key={answer.id} aria-labelledby={headingId}>
                  <div className="profile-record-head">
                    <div id={headingId} className="profile-record-title">
                      <h3>Answer {index + 1}</h3>{' '}
                      <StatusChip variant={approved ? 'current' : 'stale'} icon={approved ? 'check' : 'clock'}>
                        {approved ? 'Approved' : 'Pending'}
                      </StatusChip>
                    </div>
                    <Button
                      type="button"
                      variant="secondary"
                      size="small"
                      disabled={busy}
                      onClick={() => onRemoveAnswer(index)}
                    >
                      Remove
                    </Button>
                  </div>
                  <Field id={`${baseId}-question`} label="Question this answer addresses">
                    <input
                      maxLength={2000}
                      value={answer.question || ''}
                      placeholder="Exact employer question"
                      onChange={event => onEditAnswer(index, { question: event.target.value })}
                    />
                  </Field>
                  <Field id={`${baseId}-text`} label="Answer text">
                    <textarea
                      maxLength={10000}
                      value={answer.text}
                      onChange={event => onEditAnswer(index, { text: event.target.value })}
                    />
                  </Field>
                  <div className="profile-field-grid">
                    <Field id={`${baseId}-source`} label="Provenance">
                      <input
                        maxLength={1000}
                        value={answer.source}
                        onChange={event => onEditAnswer(index, { source: event.target.value })}
                      />
                    </Field>
                    <Field id={`${baseId}-confidence`} label="Confidence (0–100)">
                      <input
                        type="number"
                        min={0}
                        max={100}
                        value={answer.confidence}
                        onChange={event => onEditAnswer(index, { confidence: Number(event.target.value) })}
                      />
                    </Field>
                  </div>
                  <div className="profile-record-approvals">
                    <label>
                      <input
                        type="checkbox"
                        checked={answer.verified}
                        onChange={event => onEditAnswer(index, { verified: event.target.checked })}
                      />
                      <span>I reviewed and verified this answer</span>
                    </label>
                    <label>
                      <input
                        type="checkbox"
                        checked={answer.user_approved}
                        onChange={event => onEditAnswer(index, { user_approved: event.target.checked })}
                      />
                      <span>I approve exact reuse for this question</span>
                    </label>
                  </div>
                  {!answer.question && (
                    <p className="profile-record-note">
                      Legacy answer: retained for its original fictional test path, and unavailable for question matching until you provide its source question.
                    </p>
                  )}
                </fieldset>
              );
            })}
          </div>
        )}
      </LedgerSection>
    </section>
  );

  const resumesSection = (
    <div id="profile-resumes" className="profile-anchor-wrap" data-first-run-anchor="upload-resume" tabIndex={-1}>
      <LedgerSection
        title="Resume history"
        description="Keep several named resumes and their original versions. Extract a saved file to review suggestions for your profile."
      >
        <div className="profile-embedded-host profile-resume-host">
          <ResumeLibrary
            key={editor.id}
            profileId={editor.id}
            saved={profileSaved}
            resumes={resumeList}
            busy={busy}
            action={action}
            onStored={onResumesStored}
            onApply={onApplyExtraction}
          />
        </div>
      </LedgerSection>
    </div>
  );

  const contactSection = (
    <div id="profile-contact" className="profile-anchor-wrap" data-first-run-anchor="create-profile" tabIndex={-1}>
      <LedgerSection
        title="Contact details"
        description="Name and email are required to save. Other fields are optional. Resume contact details are included only when you select that option."
      >
        <div className="profile-field-stack">
          <div className="profile-field-group">
            <h3>Identity</h3>
            <div className="profile-field-grid">
              <Field id="profile-full-name" label="Full name">
                <input
                  required
                  maxLength={200}
                  autoComplete="name"
                  value={editor.name}
                  onChange={event => onEditorChange({ ...editor, name: event.target.value })}
                />
              </Field>
              <Field id="profile-email" label="Email">
                <input
                  type="email"
                  required
                  maxLength={320}
                  autoComplete="email"
                  value={editor.email}
                  onChange={event => onEditorChange({ ...editor, email: event.target.value })}
                />
              </Field>
            </div>
            <div className="profile-field-grid profile-field-grid-compact profile-field-grid-four profile-contact-names">
              {NAME_FIELDS.map(field => (
                <Field key={field.key} id={`profile-contact-${field.key}`} label={field.label}>
                  <input
                    autoComplete={field.autoComplete}
                    value={String(editor.contact?.[field.key] || '')}
                    onChange={event => onContactChange(field.key, event.target.value)}
                  />
                </Field>
              ))}
            </div>
            <Field id="profile-contact-phones" label="Phone numbers (one per line)">
              <textarea
                value={(editor.contact?.phones || []).join('\n')}
                onChange={event => onEditorChange({
                  ...editor,
                  contact: { ...editor.contact, phones: event.target.value.split('\n') },
                })}
              />
            </Field>
          </div>

          <div className="profile-field-group">
            <h3>Mailing address</h3>
            <div className="profile-field-grid profile-field-grid-compact profile-field-grid-three">
              {ADDRESS_FIELDS.map(field => (
                <Field key={field.key} id={`profile-contact-${field.key}`} label={field.label}>
                  {/* Existing CLI and browser acceptance selectors require exact lowercase "city". */}
                  <input
                    autoComplete={field.autoComplete}
                    aria-label={field.key === 'city' ? 'city' : undefined}
                    value={String(editor.contact?.[field.key] || '')}
                    onChange={event => onContactChange(field.key, event.target.value)}
                  />
                </Field>
              ))}
            </div>
          </div>

          <div className="profile-field-group">
            <h3>Links</h3>
            <div className="profile-field-grid profile-field-grid-compact profile-field-grid-three">
              {LINK_FIELDS.map(field => (
                <Field key={field.key} id={`profile-contact-${field.key}`} label={field.label}>
                  <input
                    type="url"
                    placeholder={field.placeholder}
                    value={String(editor.contact?.[field.key] || '')}
                    onChange={event => onContactChange(field.key, event.target.value)}
                  />
                </Field>
              ))}
            </div>
          </div>
        </div>
      </LedgerSection>
    </div>
  );

  const preferencesSection = (
    <div id="profile-preferences" className="profile-anchor-wrap" data-first-run-anchor="configure-location" tabIndex={-1}>
      <LedgerSection
        title="Preferences and policies"
        description="Stored preferences are ready for future matching controls; they are not automatic search filters yet."
      >
        <div className="profile-field-stack">
          <div className="profile-field-group">
            <h3>Role and schedule targets</h3>
            <Field id="profile-desired-roles" label="Desired roles (one per line)">
              <textarea
                value={(editor.preferences?.desired_roles || []).join('\n')}
                onChange={event => onPreferenceChange('desired_roles', event.target.value.split('\n'))}
              />
            </Field>
            <Field
              id="profile-avoid-terms"
              label="Avoid terms in generated career content (one per line)"
              hint="Whole terms are blocked in resumes, cover letters, and reviewed answer exports. Maximum 50 terms, 120 characters each."
            >
              <textarea
                maxLength={6149}
                value={(editor.preferences?.avoid_terms || []).join('\n')}
                onChange={event => onPreferenceChange('avoid_terms', event.target.value.split('\n'))}
              />
            </Field>
            <CheckboxChipGroup
              legend="Employment types"
              options={EMPLOYMENT_TYPES}
              selected={editor.preferences?.employment_types || []}
              disabled={busy || loadingSelected}
              onChange={next => onPreferenceChange('employment_types', next)}
            />
            <CheckboxChipGroup
              legend="Work arrangements"
              options={WORK_ARRANGEMENTS}
              selected={editor.preferences?.work_arrangements || []}
              disabled={busy || loadingSelected}
              onChange={next => onPreferenceChange('work_arrangements', next)}
            />
            <CheckboxChipGroup
              legend="Shifts"
              options={SHIFT_OPTIONS}
              selected={editor.preferences?.shifts || []}
              disabled={busy || loadingSelected}
              onChange={next => onPreferenceChange('shifts', next)}
            />
            <div className="profile-field-grid profile-field-grid-compact profile-field-grid-four">
              <Field id="profile-travel" label="Travel preference">
                <input
                  value={editor.preferences?.travel_preference || ''}
                  onChange={event => onPreferenceChange('travel_preference', event.target.value)}
                />
              </Field>
              <Field id="profile-salary" label="Salary expectations">
                <input
                  value={editor.preferences?.salary_expectations || ''}
                  onChange={event => onPreferenceChange('salary_expectations', event.target.value)}
                />
              </Field>
              <Field id="profile-commute-miles" label="Maximum commute miles">
                <input
                  type="number"
                  min={0}
                  value={editor.preferences?.max_commute_miles ?? ''}
                  onChange={event => onPreferenceChange(
                    'max_commute_miles',
                    event.target.value === '' ? null : Number(event.target.value),
                  )}
                />
              </Field>
              <Field id="profile-commute-minutes" label="Maximum commute minutes">
                <input
                  type="number"
                  min={0}
                  value={editor.preferences?.max_commute_minutes ?? ''}
                  onChange={event => onPreferenceChange(
                    'max_commute_minutes',
                    event.target.value === '' ? null : Number(event.target.value),
                  )}
                />
              </Field>
            </div>
            <Field id="profile-career-goals" label="Career goals">
              <textarea
                value={editor.preferences?.career_goals || ''}
                onChange={event => onPreferenceChange('career_goals', event.target.value)}
              />
            </Field>
          </div>

          <div className="profile-field-group">
            <h3>Work authorization</h3>
            <p>Optional, in your own words. These details do not approve application answers or authorize submission.</p>
            <div className="profile-field-grid">
              <Field id="profile-work-auth" label="Work authorization details">
                <input
                  maxLength={300}
                  value={editor.preferences?.work_authorization || ''}
                  onChange={event => onPreferenceChange('work_authorization', event.target.value)}
                />
              </Field>
              <Field id="profile-sponsorship" label="Sponsorship needs">
                <select
                  value={editor.preferences?.sponsorship_needs || 'NOT_SPECIFIED'}
                  onChange={event => onPreferenceChange('sponsorship_needs', event.target.value)}
                >
                  <option value="NOT_SPECIFIED">Not specified</option>
                  <option value="REQUIRED">Sponsorship required</option>
                  <option value="NOT_REQUIRED">Sponsorship not required</option>
                </select>
              </Field>
            </div>
          </div>

          <div className="profile-field-group">
            <h3>Legal declarations</h3>
            <p>
              Optional, in your own words. MJobs never guesses these, and saving one does not approve an
              application answer or authorize submission. Blank, N/A or unsure wording such as “maybe”
              or “I think” counts as not declared. To withdraw a declaration, clear it and save.
            </p>
            <div className="profile-field-grid profile-field-grid-compact profile-field-grid-three">
              {LEGAL_DECLARATIONS.map(declaration => (
                <Field key={declaration.key} id={declaration.id} label={declaration.label}>
                  <input
                    maxLength={300}
                    autoComplete="off"
                    disabled={busy || loadingSelected}
                    value={editor.preferences?.[declaration.key] || ''}
                    onChange={event => onPreferenceChange(declaration.key, event.target.value)}
                  />
                </Field>
              ))}
            </div>
          </div>

          <div
            className="profile-anchor-wrap profile-embedded-host"
            data-first-run-anchor="configure-application-preferences"
            tabIndex={-1}
          >
            <ApplicationRoutePreference
              value={editor.preferences?.application_route_preference}
              onValueChange={preference => onPreferenceChange('application_route_preference', preference)}
              disabled={busy}
            />
          </div>

          <div className="profile-field-group" aria-label="Application channel policy">
            <Field
              id="application-channel-policy"
              label="Applications across distinct submission channels"
              hint="Separate applications are created only when route evidence proves different submission systems. This preference never submits an application."
            >
              <select
                value={editor.preferences?.application_channel_policy || 'SINGLE_APPLICATION'}
                disabled={busy || loadingSelected}
                onChange={event => onPreferenceChange(
                  'application_channel_policy' as keyof Omit<ProfilePreferences, 'application_channel_policy'>,
                  event.currentTarget.value,
                )}
              >
                <option value="SINGLE_APPLICATION">Keep one application</option>
                <option value="SEPARATE_APPLICATIONS">Track each proven channel separately</option>
              </select>
            </Field>
          </div>

          <div className="profile-anchor-wrap profile-embedded-host">
            <ProfileApplicationRules
              value={editor.preferences?.application_rules || { enabled: false, rules: [] }}
              onValueChange={rules => onPreferenceChange('application_rules', rules)}
              disabled={busy || loadingSelected}
            />
          </div>

          <div className="profile-field-group" aria-label="Local form preparation">
            <label className="profile-inline-check">
              <input
                type="checkbox"
                checked={editor.preferences?.form_preparation_enabled ?? true}
                disabled={busy}
                onChange={event => onPreferenceChange('form_preparation_enabled', event.target.checked)}
              />
              <span>Prepare local rehearsal automatically</span>
            </label>
          </div>

          <div className="profile-disclosures">
            <details className="ledger-disclosure" open>
              <summary>
                <span className="ledger-disclosure-summary-copy">
                  <strong>Company discovery policy</strong>
                  <span>Match thresholds, hourly discovery cap, and public employer-link verification rules.</span>
                </span>
                <span className="ledger-disclosure-meta">
                  <StatusChip variant={discoveryEnabled ? 'current' : 'attribute'}>
                    {discoveryEnabled ? 'Enabled' : 'Disabled'}
                  </StatusChip>
                </span>
              </summary>
              <div className="ledger-disclosure-body profile-discovery-body">
                <CompanyDiscoveryPolicy
                  value={editor.preferences?.company_discovery || {}}
                  onValueChange={policy => onPreferenceChange('company_discovery', policy)}
                  disabled={busy}
                />
              </div>
            </details>

            <details className="ledger-disclosure" open>
              <summary>
                <span className="ledger-disclosure-summary-copy">
                  <strong>Sensitive answer preferences</strong>
                  <span>Demographic response policies. Any proposed value requires review per application.</span>
                </span>
                <span className="ledger-disclosure-meta">
                  <StatusChip variant="attribute">
                    {configuredSensitiveCount > 0
                      ? `${configuredSensitiveCount} customized`
                      : 'Always review'}
                  </StatusChip>
                </span>
              </summary>
              <div className="ledger-disclosure-body profile-sensitive-body">
                <SensitiveAnswerPolicy
                  value={editor.preferences?.sensitive_answer_policies || {}}
                  onValueChange={policies => onPreferenceChange('sensitive_answer_policies', policies)}
                  disabled={busy}
                />
              </div>
            </details>
          </div>
        </div>
      </LedgerSection>
    </div>
  );

  return (
    <div className="profile-ledger">
      <div className="profile-management-layout">
        <aside className="profile-management-rail" aria-label="Profile management">
          <div className="profile-management-rail-inner">
            <PageHeader
              headingLevel={2}
              title={isNewProfile ? 'Create profile' : (editor.name || 'Profile')}
              description={isNewProfile
                ? 'Enter your name and email to start a local profile. You can add facts, answers, and resumes once saved.'
                : 'Manage approved career facts, reusable answers, resumes, contact details, and workspace preferences.'}
              action={(
                <Button type="submit" form="profile-editor-form" variant="primary" disabled={busy || loadingSelected}>
                  Save profile
                </Button>
              )}
            />

            <div className="profile-status-row">
              <StatusChip variant={profileStateVariant} icon={profileStateIcon}>
                {profileStateLabel}
              </StatusChip>
            </div>

            <dl className="profile-scope-strip" aria-label="Profile summary">
              <div className="profile-scope-active">
                <dt>Active profile</dt>
                <dd>{isNewProfile ? 'New unsaved profile' : (editor.name || 'Selected profile')}</dd>
              </div>
              <div>
                <dt>Approved facts</dt>
                <dd className="num">{approvedFactsCount}</dd>
              </div>
              <div>
                <dt>Pending facts</dt>
                <dd className="num">{pendingFactsCount}</dd>
              </div>
              <div>
                <dt>Approved answers</dt>
                <dd className="num">{approvedAnswersCount}</dd>
              </div>
              <div>
                <dt>Resumes</dt>
                <dd className="num">{resumeList.length}</dd>
              </div>
            </dl>

            <nav className="profile-section-nav" aria-label="Profile sections">
              {navItems.map(item => (
                <button
                  key={item.id}
                  type="button"
                  aria-current={activeSection === item.id ? 'location' : undefined}
                  onClick={() => {
                    pendingJumpRef.current = { id: item.id, expiresAt: Date.now() + 1600 };
                    setActiveSection(item.id);
                    jumpToSection(item.id);
                  }}
                >
                  {item.label}
                </button>
              ))}
            </nav>
          </div>
        </aside>

        <div className="profile-management-main">
          <form id="profile-editor-form" className="profile-editor-form" aria-label="Profile editor" onSubmit={onSubmit}>
            {loadingSelected && (
              <div className="profile-loading-banner">
                <p role="status">Loading the selected profile before edits can be made.</p>
                <SkeletonRows count={4} />
              </div>
            )}

            <fieldset className="profile-editor-gate" disabled={loadingSelected}>
              {isNewProfile ? (
                <>
                  {contactSection}
                  {factsSection}
                  {answersSection}
                  {resumesSection}
                  {preferencesSection}
                </>
              ) : (
                <>
                  {factsSection}
                  {answersSection}
                  {resumesSection}
                  {contactSection}
                  {preferencesSection}
                </>
              )}
            </fieldset>
          </form>

          <div id="profile-data" className="profile-anchor-wrap" tabIndex={-1}>
        <LedgerSection
          title="Data, backup, and integrations"
          description={unsaved
            ? 'Save your profile edits before exporting or transferring settings. Rarely used workspace tools stay collapsed here.'
            : 'Rarely used export, backup, restore, and optional sync utilities.'}
        >
          <div className="profile-disclosures">
            {profileSaved && (
              <details className="ledger-disclosure" open>
                <summary>
                  <span className="ledger-disclosure-summary-copy">
                    <strong>Settings transfer</strong>
                    <span>Move search profiles, automation rules, and source configuration (also related to Settings).</span>
                  </span>
                  <span className="ledger-disclosure-meta">JSON</span>
                </summary>
                <div className="ledger-disclosure-body">
                  <SettingsTransfer
                    profileId={profileId}
                    busy={busy}
                    onExport={onExportSettings}
                    onImport={onImportSettings}
                  />
                </div>
              </details>
            )}

            {canManageProfileData && (
              <details className="ledger-disclosure" open>
                <summary>
                  <span className="ledger-disclosure-summary-copy">
                    <strong>Data export</strong>
                    <span>Download jobs CSV, applications CSV, profile JSON, or a complete local backup.</span>
                  </span>
                  <span className="ledger-disclosure-meta">Local files</span>
                </summary>
                <div className="ledger-disclosure-body">
                  <DataExport profileId={profileId} busy={busy} />
                </div>
              </details>
            )}

            {canManageProfileData && (
              <details className="ledger-disclosure" open>
                <summary>
                  <span className="ledger-disclosure-summary-copy">
                    <strong>Google Sheets tracker sync (append-only)</strong>
                    <span>Optional external mirror for new applications. Disabled by default with no network access.</span>
                  </span>
                  <span className="ledger-disclosure-meta">Optional</span>
                </summary>
                <div className="ledger-disclosure-body">
                  <SheetsTrackerPreview profileId={profileId} busy={busy} />
                </div>
              </details>
            )}

            <details className="ledger-disclosure" open>
              <summary>
                <span className="ledger-disclosure-summary-copy">
                  <strong>Restore a profile backup</strong>
                  <span>Import a backup JSON as a new profile without overwriting existing profiles.</span>
                </span>
                <span className="ledger-disclosure-meta">Up to 5 MiB</span>
              </summary>
              <div className="ledger-disclosure-body">
                <ProfileRestore profileId={profileId} onRestored={onProfileRestored} />
              </div>
            </details>

            {operationMode === 'FIXTURE' && (
              <details className="ledger-disclosure" open>
                <summary>
                  <span className="ledger-disclosure-summary-copy">
                    <strong>Try the local demo</strong>
                    <span>Create a separate fictional profile and two fictional jobs. Never overwrites your profile.</span>
                  </span>
                  <span className="ledger-disclosure-meta">Fixture mode</span>
                </summary>
                <div className="ledger-disclosure-body">
                  <div className="profile-demo-card">
                    <p>Creates a separate fictional profile and two fictional jobs. It never overwrites your profile.</p>
                    <Button type="button" variant="secondary" disabled={busy || loadingSelected} onClick={onLoadDemo}>
                      Load fictional demo
                    </Button>
                  </div>
                </div>
              </details>
            )}
          </div>
        </LedgerSection>
          </div>
        </div>
      </div>
    </div>
  );
}
