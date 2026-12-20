import {AIJobSourceEvidence,type AIJobEvidence,AIProviderAccess,type AIProviderAccessInfo,AIEvaluationFreshness,AICandidatePreview, AISearchProvenance, AIScoreDetails, type AISearchScope, type AIScoreEvidence, type AICandidate} from './ai-search-provenance';
import React, { useEffect, useState, useRef, useMemo } from 'react';
import { createRoot } from 'react-dom/client';
import {initializeTheme, ResponsiveThemeControl} from './theme';
import {safeExternalHref} from './safe-external-url';
import { withRequestDeadline, api, eligible, requestWithDeadline, terminal } from './api';
import {DurableAIEvaluation} from './durable-ai-evaluation';
import { AIEvaluationUsageSummary, type AIEvaluationUsage } from './ai-cost-funnel';
import { ProfileAIEvaluationUsage } from './profile-ai-usage';
import {MockRunControls} from './mock-run-controls';
import {ApplicationAutomationModePreference} from './application-automation-mode-preference';
import {resumeMockAfterIntervention,resumeMockDryRun} from './mock-run-client';
import {CredentialConnectionFeedback} from './credential-connection-feedback';
import { GmailVerificationPanel } from './gmail-verification';
import { updateReviewedFact } from './fact-review';
import { CompanySources, type CompanySourceView } from './company-sources';
import { SourceHealthDashboard } from './source-health-dashboard';
import { CompanyDiscovery } from './company-discovery';
import { CompanyDiscoveryRequests, discoveryRequestReadbackIsCurrent, type DiscoveryRequest } from './company-discovery-requests';
import { CompanyDiscoveryActivity } from './company-discovery-activity';
import { CompanyDiscoveryQueue, type CompanyDiscoveryQueueItem, type CompanyDiscoveryQueueCounts } from './company-discovery-queue';
import { WorkerHealthConnected } from './worker-health';
import { createSearchHistoryClient } from './search-history-client';
import { JobsManualCollection, type JobsCollectionReceipt } from './jobs-manual-collection';
import { DiceSearchPreview } from './dice-search-preview';
import { SearchHistoryPanel } from './search-history-panel';
import { SavedSearchJobsEmptyState, type SearchReceiptLookup } from './saved-search-jobs-empty-state';
import { DashboardOverview } from './dashboard-overview';
import { RecentlyViewedPanel } from './recently-viewed-panel';
import { recentlyViewedClient } from './recently-viewed-client';
import { SourceCandidateReviewPanel } from './source-candidate-review-panel';
import { createSourceCandidateReviewClient, type SourceCandidateReview } from './source-candidate-review-client';
import { discoveryActivity, type DiscoveryActivity } from './company-activity';
import { addSelectedExtraction, cleanLines } from './profile-import';
import { ResumeLibrary, type Resume, type Extraction } from './resume-library';
import { SourceValueEvidence, type SourceValueResolution } from './source-value-evidence';
import { SelectableCard } from './selectable-card';
import { JobCard, matchGradeLevel } from './job-card';
import { JobsFiltersBar } from './jobs-filters';
import {
  BulkApplicationActions,
  BulkJobActions,
  type BulkApplicationStatus,
  type BulkActionOutcome,
  runBulkAction,
} from './bulk-actions';
import { DocumentHistory, type GeneratedDocument } from './document-history';
import { DocumentLibrary } from './document-library';
import { LinkedInProfileImport } from './linkedin-profile-import';
import { DocumentArchive, type ArchivableDocument } from './document-archive';
import { ResumeFactSelection,type ResumeFactChoice } from './resume-fact-selection';
import { matchCategory } from './match-category';
import { JobMatchScoreFilter } from './job-match-score-filter';
import { SalarySearchControls, applySalarySearchParams, readSalarySelection, salarySearchUrl, type SalaryPeriod, type SalaryPolicy } from './salary-search-controls';
import { JobSalary, type SalaryFields } from './job-salary';
import { JobDetailFacts } from './job-detail-facts';
import { JobDetailActivity, type JobDetailActivityClient } from './job-detail-activity';
import { JobSourceFilter } from './job-source-filter';
import { isSensitiveAnswerQuestion, suggestAnswers } from './answer-matching';
import { ApplicationAnswerMatching } from './application-answer-matching';
import {
  createApplicationAnswerResumeClient,
  hasBoundReviewScope,
  resumeAndRevalidateAnswer,
  type ApplicationAnswerReview,
  type AnswerSaveReadback,
  type ReviewedAnswer,
} from './application-review-answers';
import { ApplicationStoryReferenceWorkspace, type ApplicationStoryCitation } from './application-story-reference-workspace';
import { JobTasks } from './job-tasks';
import { jobTasksClient } from './job-tasks-client';
import { JobRiskSignalsPanel, type JobRiskSignalsResponse } from './job-risk-signals';
import { RecruiterClassificationCard, type RecruiterClassification } from './recruiter-classification';
import {
  matchApplicationAnswers,
  isRetryableAnswerMatchError,
  type ApplicationAnswerMatchResponse,
  type ApplicationAnswerSuggestionDraft,
} from './application-answer-matching-client';
import { ApplicationReviewQueue, selectApplicationReviewItems, type ReviewQueueApplication } from './application-review-queue';
import { DailyReviewInboxConnected } from './daily-review-inbox-connected';
import { ApplicationAdapterKnowledgePanel } from './application-adapter-knowledge';
import { ApplicationPreviewConfidence } from './application-preview-confidence';
import { ApplicationFollowUpReadback, type ApplicationFollowUpReadbackIdentity } from './application-follow-up-readback';
import { ApplicationSupportingDocuments } from './application-supporting-documents';
import { ApplicationAttemptHistory } from './application-attempt-history';
import { ApplicationFormReviewCapabilityConnected } from './application-form-review-connected';
import { ApplicationConfirmationRecovery } from './application-confirmation-recovery';
import { DocumentGenerationFailure } from './document-generation-failure';
import { ApplicationLinkFilter, type ApplicationLinkStatusFilter } from './application-link-filter';
import { ApplicationPipelineStatusFilter, type ApplicationPipelineStatusFilterValue } from './application-pipeline-status-filter';
import { ApplicationCapabilityFilter, type ApplicationCapabilityFilterValue } from './application-capability-filter';
import { ManualMockAuthentication } from './manual-mock-authentication';
import { SensitiveAnswerPolicy, type SensitiveAnswerPolicyValue } from './sensitive-answer-policy';
import { isValidSavedSearchScheduleWindow, savedSearchSchedulerPayload, SavedSearchSchedule, type SavedSearchScheduleValue, type SavedSearchSchedulerPayload } from './saved-search-schedule';
import { SearchProfileSuggestions, type SearchProfileTitleSuggestion } from './search-profile-suggestions';
import { SearchProfileSeed, type SearchProfileSeedDraft } from './search-profile-seed';
import { CampaignConfigurationEditor, campaignConfigurationDraft, type CampaignConfigurationDraft } from './campaign-configuration-editor';
import { remoteResidenceLabel, type RemoteResidenceEvidence } from './remote-residence-evidence';
import { TechnologySkillSeed, displayTechnologySkillPreferences } from './technology-skill-seed';
import { enabledSourcesForSearch, sourceForSearchCollection, withSavedSearchCollectionScope } from './saved-search-collection';
import { COLLECTION_SCOPE_ERROR, COLLECTION_STORAGE_ERROR, collectionDisabledBeforeAdmission,
  collectionOperationMatches, collectionStorageKey, isCollectionStorageKey, loadCollectionIntents,
  removeCollectionIntent, sameCollectionRequest, sourceCollectionBackedOff, storeCollectionIntent,
  uniqueCollectionOperation, validCollectionId, waitForCollectionReadback,
  type CollectionIntent } from './saved-search-collection-intents';
import { SkillGapHeatmap, useSkillGapLearningPlan, type SkillGapHeatmapData } from './skill-gap-heatmap';
import { AnalyticsConnected } from './analytics';
import { JobPrefilter, type JobPrefilterCriteria, type JobPrefilterResponse } from './job-prefilter';
import {EmployerSearchRules, type EmployerSearchCriteria} from './employer-search-rules';
import { ResumePageFit, type ResumePageFitGenerated, type ResumePageFitPreview } from './resume-page-fit';
import { CareerStoryBankConnected } from './career-story-bank-connected';
import { ProfileSectionRecommendationsConnected } from './profile-section-recommendations';
import { InterviewPreparationConnected } from './interview-preparation-connected';
import { NetworkingOutreachConnected } from './networking-outreach-connected';
import { ProfessionalContacts } from './professional-contacts';
import { ContactProposals } from './contact-proposals';
import { CoverLetterStorySelection } from './cover-letter-story-selection';
import { CoverLetterReviewPreview } from './cover-letter-review-preview';
import { ApplicationCoverLetterReview } from './application-cover-letter-review';
import { ResumeStorySelection } from './resume-story-selection';
import { RoleLensSelectionLoader } from './role-lens-selection';
import type { RoleLensChoice } from './role-lens-picker';
import { RoleScoringProfileEditor } from './role-scoring-profile-editor';
import { createRoleScoringProfileClient } from './role-scoring-profile-client';
import { ApplicationPriorityPanel } from './application-priority-panel';
import { createApplicationPriorityClient } from './application-priority-client';
import { MatchFeedback } from './match-feedback';
import { createMatchFeedbackClient } from './match-feedback-client';
import { CompanyPreferences } from './company-preferences';
import { CompanySave, createCompanySaveClient } from './company-save';
import { createCompanyPreferenceClient } from './company-preferences-client';
import { CompanyDiscoveryPolicy, type CompanyDiscoveryPolicyValue } from './company-discovery-policy';
import { ApplicationRoutePreference, type ApplicationRoutePreferenceValue } from './application-route-preference';
import { JobApplicationActions, type JobApplicationRouteMode } from './job-application-actions';
import { FirstRunWizard, type FirstRunWizardStep } from './first-run-wizard';
import {AutomationScreen, MainNavigation, firstRunNavigationTarget, navigationSurface, tabTitle, type AutomationQueueDepth, type Tab} from './navigation';
import {SourceAttributionAnalytics} from './source-attribution-analytics';
import {ResumeOutcomeAnalytics} from './resume-outcome-analytics';
import {CampaignAnalytics} from './campaign-analytics';
import {
  CareerFactRejection, CareerFactReviewReload,
  FACT_REVIEW_VERSION_MISMATCH_MESSAGE, assertProfileDraftUnchanged, factReviewMatchesProfileVersion,
  hasUnsavedProfileDraft, isFactReviewVersionConflict,
  profileDraftFingerprint,
  type FactRejections,
} from './career-fact-rejection';
import { ApplicationRouteDiscovery, type ApplicationRouteDiscoveryResult, type BlockedAtsDiscoveryReceipt, type VerifiedRouteDiscoveryIntentReceipt } from './application-route-discovery';
import { settleVerifiedDestinationSave, type RouteSaveRawIntent } from './route-save-outcome';
import { ApplicationMultipageWorkspace, type ApplicationMultipagePage } from './application-multipage-workspace';
import { DynamicApplicationFormConnected } from './dynamic-application-form-connected';
import { MatchingExplanationWorkflow } from './matching-explanation-workflow';
import { createMatchingExplanationClient } from './matching-explanation-client';
import { ExplainableMatchingBreakdown, type MatchBreakdownState, type MatchFactorItemView, type ScoreReconciliationView } from './explainable-matching-breakdown';
import { JobComparisonWorkspace } from './job-comparison-workspace';
import { createJobComparisonClient, JobComparisonClientError, requireJobsMembership, type JobsMembershipContext } from './job-comparison-client';
import { ResumeWorkspaceConnected } from './resume-workspace-connected';
import { ResumeImpactAnalysisConnected } from './resume-impact-analysis';
import { AtsResumeCompatibility } from './ats-resume-compatibility';
import { SettingsTransfer } from './settings-transfer';
import { DataExport } from './data-export';
import { SheetsTrackerPreview } from './sheets-tracker-preview';
import { SourceRelationshipGraph } from './source-relationship-graph';
import { RetentionActivity } from './feature-connections';
import { OperationNotifications } from './operation-notifications';
import { DesktopNotifications } from './desktop-notifications';
import { OperationProgressConnected } from './operation-progress-connected';
import { ApplicationRehearsal } from './application-rehearsal';
import { ControlledApplicationDryRun } from './controlled-application-dry-run';
import { ProfileRestore } from './profile-restore';
import { PipelineWorkbench } from './pipeline-workbench';
import { ApplicationHistory, applicationHistoryClient, loadApplicationHistorySummary, type ApplicationHistoryRow } from './application-history';
import { EmailStatusReview } from './email-status-review';
import { ErrorManagementDiagnostics } from './error-management';

const jobRiskSignalsClient = {
  get: (profileId: string, jobId: string) => api<JobRiskSignalsResponse>(
    `/profiles/${encodeURIComponent(profileId)}/jobs/${encodeURIComponent(jobId)}/risk-signals`,
  ),
};
const roleScoringProfileClient = createRoleScoringProfileClient();
const matchingExplanationClient = createMatchingExplanationClient();
const jobComparisonClient = createJobComparisonClient();
import { BrowserJobExtraction } from './browser-job-extraction';
import { createBrowserJobExtractionCaptureClient } from './browser-job-extraction-capture';
import type { BrowserJobExtractionConfirmedPayload } from './browser-job-extraction-confirmation';
import './style.css';
import { Icon } from './icons';
import { Button, EmptyState, ErrorState, JobsEmptyActions, PageHeader, SkeletonRows, SplitView, StatusChip } from './ui/components';

const sourceCandidateReviewClient = createSourceCandidateReviewClient();
const applicationPriorityClient = createApplicationPriorityClient();
const matchFeedbackClient = createMatchFeedbackClient();
const companyPreferenceClient = createCompanyPreferenceClient();
const companySaveClient = createCompanySaveClient();
const applicationAnswerResumeClient = createApplicationAnswerResumeClient();
const getApplicationPriority = (profileId:string,jobId:string) => applicationPriorityClient.load(profileId,jobId);
const multipageApplicationPages:ApplicationMultipagePage[]=[
  {id:'contact',title:'Contact information',fields:[
    {id:'email',label:'Email',type:'email',required:true},
    {id:'phone',label:'Phone',type:'tel'},
  ]},
  {id:'experience',title:'Experience',fields:[
    {id:'summary',label:'Experience summary',type:'textarea'},
  ]},
];

type Fact = { id: string; fact_id?: string; kind: string; text: string; source: string; confidence: number; verified: boolean; user_approved: boolean };
type Answer = Omit<Fact, 'kind' | 'fact_id'> & {question?:string};
type Contact = {first_name:string;middle_name:string;last_name:string;preferred_name:string;phones:string[];address_line1:string;address_line2:string;city:string;state:string;postal_code:string;country:string;linkedin:string;github:string;portfolio:string};
type Preferences = {desired_roles:string[];employment_types:string[];work_arrangements:string[];shifts:string[];max_commute_miles:number|null;max_commute_minutes:number|null;travel_preference:string;salary_expectations:string;career_goals:string;work_authorization:string;sponsorship_needs:string;avoid_terms:string[];sensitive_answer_policies:SensitiveAnswerPolicyValue;company_discovery:CompanyDiscoveryPolicyValue;application_route_preference:ApplicationRoutePreferenceValue;form_preparation_enabled:boolean};
type Profile = {id:string; name:string; email:string; version?:string; facts:Fact[]; answers:Answer[]; contact?:Partial<Contact>; preferences?:Partial<Preferences>};
type MatchExplanationProjection = {
  positive_factors:MatchFactorItemView[];
  negative_factors:MatchFactorItemView[];
  unknown_factors:MatchFactorItemView[];
  total_score:number;
  category_label:string;
  formatted_text:string;
  signed_subtotal:number;
  state:MatchBreakdownState;
  reconciliation:ScoreReconciliationView|null;
};
type Match = {score:number|null; missing:string[]; components:{method?:string; matched?:string[]; detected?:string[]; limitation?:string;skill_evidence_coverage?:{covered_weight:number;possible_weight:number;percentage:number|null};fit_factors?:{id:string;label:string;status:'ALIGNS'|'NO_DIRECT_MATCH'|'UNKNOWN';explanation:string;score_effect:'NONE'}[];requirements?:{skill:string;strength:'REQUIRED'|'PREFERRED'|'NICE_TO_HAVE'|'UNKNOWN';profile_evidence:'APPROVED'|'NO_APPROVED_EVIDENCE';weight?:number;covered_weight?:number;explanation:string}[]}};
type JobTracking = {disposition:'ACTIVE'|'SAVED'|'HIDDEN'|'NOT_INTERESTED';notes?:{id:string;text:string;sequence:number;timestamp:string}[];history?:{type:'disposition'|'note';disposition?:string;id?:string;text?:string;sequence:number;timestamp:string}[]};
type JobRoutePlan = {distinct_count:number;all_options:{preferred_route:{authority:string}}[]};
type Job = SalaryFields & {id:string; company_id:string; title:string; company:string; provider:string; location:string; remote_type:string; description:string; skills:string[]; alignment_fingerprint?:string; cover_letter_preview_fingerprint?:string; application_url:string; match_score:number|null; application_priority_score?:number|null; application_priority_band?:'UNKNOWN'|'LOW'|'NORMAL'|'HIGH'; posting_count:number; posting_sources?:string[];search_evidence?:{remote_residence?:RemoteResidenceEvidence;work_arrangement?:string|null}; routes?:{id:string;provider:string;tenant:string;url:string;preferred_by_profile?:boolean;authority?:'VERIFIED_EMPLOYER'|'VERIFIED_ATS'|'TRUSTED_INTEGRATED_BOARD'|'DIRECT_EMPLOYER'|'AGGREGATOR'|'UNKNOWN';canonical_ats_identity?:{company_id:string;provider:string;tenant:string;requisition:string};adapter_knowledge?:{provider:string|null;adapter_status:'FIXTURE_ONLY'|'UNSUPPORTED'|'REVIEW_REQUIRED'|'UNKNOWN';external_submission_enabled:boolean};direct_employer_resolution?:{status:'ATS_CANDIDATE_FOUND'|'UNRESOLVED'|'AMBIGUOUS'|'NOT_AGGREGATOR';source_route_id:string;candidate_route_ids:string[]}}[]; tracking?:JobTracking; application?:{id:string;profile_id:string;job_id:string;title:string;company:string;state:string;target:string;document_version:number;pipeline_status?:string|null;pipeline_attribution?:string|null}|null; attributes:SalaryFields & {fictional?:boolean; captured_at?:string; source_type?:string; company_identity?:string; skill_evidence?:string; reported_posted_at?:string|null; certifications?:{id:string;name:string;strength:'REQUIRED'|'PREFERRED'|'NICE_TO_HAVE'|'UNKNOWN'}[]; salary?:{min:number;max:number;currency:string;period:string}[]; salary_source?:string; last_collected_at?:string; source_resolution?:SourceValueResolution|null}; match?:Match|null; match_explanation?:MatchExplanationProjection|null; postings?:{source:string;source_job_id:string;source_url?:string;application_url?:string;fetched_at:string;raw?:{submitted_fields?:{application_url?:string;reference_url?:string;source_details?:Record<string,unknown>}};snapshots:{sha256:string;retrieved_at:string}[]}[]};
type ApplicationTracking = {status:string|null;attribution:'USER_REPORTED'|'EXTERNAL_USER_REPORTED'|null;notes:{id:string;text:string;sequence:number;timestamp:string}[];external_reports?:{source:string;applied_at:string;application_url?:string;sequence:number;timestamp:string}[];history:{type:'status'|'note'|'external_application';status?:string;attribution?:string;text?:string;source?:string;applied_at?:string;sequence:number;timestamp:string}[]};
type Application = {id:string; title:string; company:string; state:string; target:string; job_id:string; profile_id:string; route_id?:string; route_choices?:{route_id:string;underlying_key:string;requested_mode:string;state:string}[]; adapter_knowledge?:{provider:string|null;tenant_identifier:string|null;basis:string;adapter_status:string;external_submission_enabled:boolean}; document_version:number; profile_version:string; fact_ids:string[]; trace:string[]; confirmation:Record<string,unknown>|null; question_preflight?:{result:'PASS'|'FAIL'|'UNKNOWN';reason:string|null;observed_at:string;is_current?:boolean|null;missing:{question_id:string;question:string;fact_ids?:string[];answer_ids?:string[];profile_paths?:string[];document_kinds?:string[];application_context?:string[]}[]}|null; review_blockers?:ReviewQueueApplication['review_blockers']; pipeline_status?:string|null; pipeline_attribution?:string|null; external_reports?:{source:string;applied_at:string;application_url?:string;sequence:number;timestamp:string}[]; answer_bank?:Answer[]; attempts?:{id:string;state:string;started_at:string;steps:string[]}[]};
type AnswerConfidencePolicy = {minimum_saved_answer_confidence:number;minimum_question_match_confidence:number};
type SensitiveAnswerSuggestion = {category:string|null;response:string;mode:'PREFER_NOT_TO_ANSWER'|'USE_CONFIGURED_RESPONSE'|'ALWAYS_REQUIRE_REVIEW';source?:'PROFILE_CONFIGURATION';review_required:true};
type AnswerDraft = {question:string;text:string;answer_id?:string;reviewed:boolean;resumeReview?:ApplicationAnswerReview;savedReadback?:AnswerSaveReadback;storyCitation?:ApplicationStoryCitation;bankConfidence?:number;bankConsent?:boolean;sensitivePolicySuggestion?:SensitiveAnswerSuggestion;matchResponse?:ApplicationAnswerMatchResponse|null;matchRequestId?:string;matchLoading?:boolean;matchError?:string;matchRetryable?:boolean};
type Doc = GeneratedDocument;
const jobDetailActivityClient: JobDetailActivityClient = {
  readTracking: (profileId, applicationId) => api<ApplicationTracking>(`/profiles/${encodeURIComponent(profileId)}/applications/${encodeURIComponent(applicationId)}/tracking`),
  readDocuments: (profileId, applicationId) => api<{documents:Doc[]}>(`/profiles/${encodeURIComponent(profileId)}/applications/${encodeURIComponent(applicationId)}/documents`),
};
type DocumentArchiveLibrary = {
  uploaded: (Resume & {revision_id?:string;document_kind?:string;archived_at?:string|null})[];
  generated: (GeneratedDocument & {application_id:string;job_title:string;company:string;archived_at?:string|null})[];
};
function archiveableDocuments(library:DocumentArchiveLibrary,profileId:string):ArchivableDocument[] {
  const rows:ArchivableDocument[]=[];
  for(const row of library.uploaded||[]) {
    if(row.profile_id!==profileId||!row.revision_id)continue;
    const kind=row.document_kind==='COVER_LETTER'?'cover letter':
      ['BASE_RESUME','MASTER_RESUME','TAILORED_RESUME'].includes(row.document_kind||'')?'resume':null;
    if(!kind)continue;
    rows.push({id:row.revision_id,profileId,applicationId:null,revisionId:row.revision_id,
      label:`${row.label||row.filename} · version ${row.version}`,kind,
      archivedAt:typeof row.archived_at==='string'?row.archived_at:null});
  }
  for(const row of library.generated||[]) {
    if(row.profile_id!==profileId||!row.application_id||!['resume','cover-letter'].includes(row.kind))continue;
    rows.push({id:row.id,profileId,applicationId:row.application_id,revisionId:row.id,
      label:`${row.job_title} · ${row.kind==='resume'?'resume':'cover letter'} v${row.version}`,kind:row.kind==='resume'?'resume':'cover letter',
      archivedAt:typeof row.archived_at==='string'?row.archived_at:null});
  }
  return rows;
}
type Operation = {id:string; entity_id:string; kind:string; state:string; error:string|null;error_category?:string|null;params?:Record<string,unknown>;attempt_count:number;cancel_requested:boolean;updated_at:string;current_step?:string|null;next_attempt_at?:string|null;last_attempt_at?:string|null;dead_lettered_at?:string|null;discarded_at?:string|null;retryable?:boolean;retry_blocked_reason?:string};
type AuditEvent = {id:string;type:string;summary:string;subject:string;company:string;timestamp:string};
type CompanyDiscoveryActivityEvent = {timestamp:string|null;event_type:string;summary:string;details?:unknown};
type Source = {id:string;provider:string;tenant:string;name:string;enabled:boolean;health_status:string;jobs_seen:number;last_error:string|null;last_success:string|null;backoff_until:string|null;poll_interval:number;concurrency:number;request_timeout:number;rate_limit:number;jitter_seconds:number;strategy:string;capabilities:{capabilities:string[]};collection_snapshot:{captured_at:string;new_postings:number;duplicates:number;rejected:number;partial:boolean;scope:'OBSERVED_BATCH'}|null};
type SourceCandidate = {id:string;domain:string;display_name:string;site_type:string;state:string;first_seen_at:string;last_seen_at:string;collection_enabled:boolean;review_reason:string|null;integration_issue:number|null;integration_issue_status:'USER_SUPPLIED_UNVERIFIED'|'NOT_LINKED';observations:{id:string;job_id:string|null;application_id:string|null;discovery_origin:string|null;origin_attribution:string;source_url:string|null;application_url:string|null;observed_hops:(string|{state:string})[];capture_method:string;evidence_status:string;observed_at:string}[];review_history:SourceCandidateReview[]};
type ExperienceLevel='INTERNSHIP'|'ENTRY'|'JUNIOR'|'ASSOCIATE'|'MID'|'SENIOR'|'LEAD'|'MANAGER'|'DIRECTOR'|'EXECUTIVE'|'UNKNOWN';
type EmploymentType='FULL_TIME'|'PART_TIME'|'CONTRACT'|'CONTRACT_TO_HIRE'|'TEMPORARY'|'INTERNSHIP'|'OTHER'|'UNKNOWN';
type EducationRequirement='BACHELORS_OR_EQUIVALENT_EXPERIENCE'|'BACHELORS_PREFERRED'|'BACHELORS_REQUIRED'|'DEGREE_PREFERRED'|'NONE_SPECIFIED';
type ClearanceLevel='NONE_STATED'|'PUBLIC_TRUST'|'SECRET'|'TOP_SECRET'|'TS_SCI'|'OTHER';
const EDUCATION_REQUIREMENTS:{id:EducationRequirement;label:string}[]=[
  {id:'BACHELORS_OR_EQUIVALENT_EXPERIENCE',label:"Bachelor's degree or equivalent experience"},
  {id:'BACHELORS_PREFERRED',label:"Bachelor's degree preferred"},
  {id:'BACHELORS_REQUIRED',label:"Bachelor's degree required"},
  {id:'DEGREE_PREFERRED',label:'Degree preferred'},
  {id:'NONE_SPECIFIED',label:'No education requirement detected'},
];
const CLEARANCE_LEVELS:{id:ClearanceLevel;label:string}[]=[
  {id:'NONE_STATED',label:'No clearance stated'},
  {id:'PUBLIC_TRUST',label:'Public trust'},
  {id:'SECRET',label:'Secret'},
  {id:'TOP_SECRET',label:'Top secret'},
  {id:'TS_SCI',label:'TS/SCI'},
  {id:'OTHER',label:'Other clearance'},
];
type SearchSkill={id:string;label:string};
type DateWindow='LAST_HOUR'|'TODAY'|'LAST_24_HOURS'|'LAST_3_DAYS'|'LAST_7_DAYS'|'LAST_30_DAYS'|'CUSTOM';
type DateWindowControl=DateWindow|''|'LEGACY_14_DAYS';
type SearchProfile = {id:string;profile_id:string;name:string;enabled:boolean;scheduler?:SavedSearchSchedulerPayload;criteria:Record<string,unknown> & {include_titles:string[];remote:string;employment_types:string[];optional_skills?:string[];remote_residence_state?:string|null;states?:string[];cities?:string[];work_arrangements?:string[];scheduler?:SavedSearchSchedulerPayload;date_window?:DateWindow|'ANY';date_start?:string|null;date_end?:string|null;job_filters?:{arrangement_basis?:'STORED'|'EVALUATED';q:string;title?:string;company?:string;location?:string;salary_min?:string;salary_max?:string;salary_period?:SalaryPeriod;salary_policy?:SalaryPolicy;min_match_score?:string;experience_level?:ExperienceLevel|'';employment_type?:EmploymentType|'';skill?:string;education_requirement?:EducationRequirement|'';clearance_level?:ClearanceLevel|'';posted_within_days?:string;ats_provider?:'greenhouse'|'lever'|'mock-ats'|'';application_link_status?:ApplicationLinkStatusFilter;application_pipeline_status?:ApplicationPipelineStatusFilterValue;application_capability?:ApplicationCapabilityFilterValue;job_source_id?:string;include_dismissed?:boolean;include_blacklisted?:boolean;remote_type:string;provider:string;sort:string}};source_ids:string[];created_at:string;updated_at:string};

function isJobsFilterSnapshot(search?:SearchProfile):boolean {
  return search?.criteria.job_filters!=null;
}
function savedSearchScheduleValue(scheduler?:SavedSearchSchedulerPayload):SavedSearchScheduleValue {
  return {enabled:scheduler?.enabled??false,interval:scheduler?.interval_seconds??3600,window:scheduler?.window??null};
}
function utcDateBound(value:string){if(!value)return'';return `${value.length===16?value+':00':value}Z`;}
function utcDateInput(value:unknown){if(typeof value!=='string'||!value)return'';return value.replace(/\+00:00$/,'').replace(/Z$/,'').slice(0,19);}
function legacyDateWindow(value:string|undefined):DateWindowControl{return({1:'LAST_24_HOURS',3:'LAST_3_DAYS',7:'LAST_7_DAYS',14:'LEGACY_14_DAYS',30:'LAST_30_DAYS'} as Record<string,DateWindowControl>)[value||'']||'';}
type OperationMode = 'FIXTURE'|'PERSONAL';
type AITaskKey = 'job_parsing'|'job_scoring'|'requirement_extraction'|'resume_tailoring'|'cover_letters'|'free_form_answers'|'company_summarization';
type AIProviderChoice = 'disabled'|'ollama'|'openai';
type AITaskSelection = {provider:AIProviderChoice;model:string|null};
type AITaskSettings = Record<AITaskKey,AITaskSelection>;
type AITaskFallback = {mode:'DETERMINISTIC'|'QUEUE_FOR_LATER'|'UNAVAILABLE';description:string};
type AITaskFallbacks = Record<AITaskKey,AITaskFallback>;
type CredentialProvider = 'openai'|'anthropic';
type ProviderCredential = {provider:CredentialProvider;configured:boolean;masked:string;created_at:string;updated_at:string;last_tested_at:string|null;last_test_status:'NOT_TESTED'|'CONNECTED'|'FAILED';rotation_count:number};
type AICostPolicy = {minimum_score:number;max_input_candidates:number;max_ai_candidates:number;max_document_candidates:number};
type AICostPlan = {provider_access?:AIProviderAccessInfo|null;scoring_basis?:string|null;unscored_job_count?:number;fingerprint:string;search_scope:AISearchScope|null;candidates:AICandidate[];scanned_job_count:number;scored_candidate_count:number;unique_count:number;eligible_count:number;ai_candidate_count:number;document_candidate_count:number};
type AICostEvaluation = {job_evidence?:AIJobEvidence|null;input_status?:'CURRENT'|'STALE'|'UNKNOWN';score_evidence?:AIScoreEvidence|null;job_id:string;title:string;company:string;deterministic_score:number;category:'STRONG'|'REVIEW'|'WEAK';rationale:string;document_reviewed?:boolean};
type AICostEvaluationResult = {provider_access?:AIProviderAccessInfo|null;scoring_basis?:string|null;search_scope?:AISearchScope|null;usage?:AIEvaluationUsage|null;run_id:string;profile_version:string;policy:AICostPolicy;task_provider:string;task_model:string;created_at:string;evaluated_candidate_count:number;evaluations:AICostEvaluation[];document_candidate_ids:string[];documents_created:number;deterministic_matches_unchanged:boolean};
const aiTaskRows: {key:AITaskKey;label:string}[] = [
  {key:'job_parsing',label:'Job parsing'},
  {key:'job_scoring',label:'Job scoring'},
  {key:'requirement_extraction',label:'Requirement extraction'},
  {key:'resume_tailoring',label:'Resume tailoring'},
  {key:'cover_letters',label:'Cover letters'},
  {key:'free_form_answers',label:'Free-form answers'},
  {key:'company_summarization',label:'Company summarization'},
];
const defaultAITaskSettings = ():AITaskSettings => Object.fromEntries(
  aiTaskRows.map(({key})=>[key,{provider:'disabled',model:null}])
) as AITaskSettings;
const defaultAICostPolicy = ():AICostPolicy => ({minimum_score:75,max_input_candidates:5000,max_ai_candidates:75,max_document_candidates:20});
const defaultAnswerConfidencePolicy = ():AnswerConfidencePolicy => ({minimum_saved_answer_confidence:80,minimum_question_match_confidence:0.75});
const newFact = ():Fact => ({id:crypto.randomUUID(),kind:'skill',text:'',source:'',confidence:100,verified:false,user_approved:false});
const newAnswer = ():Answer => ({id:crypto.randomUUID(),question:'',text:'',source:'Manual entry',confidence:100,verified:false,user_approved:false});
const newProfile = ():Profile => ({id:crypto.randomUUID(),name:'',email:'',facts:[],answers:[],contact:{},preferences:{}});
type ManualCaptureDraft = {title:string;company:string;description:string;location:string;remote_type:string;reference_url:string;application_url:string;discovery_origin:string;source_details_json:string};
const emptyManualCapture = ():ManualCaptureDraft => ({title:'',company:'',description:'',location:'',remote_type:'UNKNOWN',reference_url:'',application_url:'',discovery_origin:'',source_details_json:'{}'});
const searchHistoryClient = createSearchHistoryClient();
const stamp = (value:string|null|undefined) => value ? new Date(value).toLocaleString() : 'Not yet';
const answerMatchLabel = (method:'EXACT_NORMALIZATION'|'FUZZY'|'CURATED_SEMANTIC') => method==='EXACT_NORMALIZATION'?'Exact normalized match':method==='FUZZY'?'Fuzzy wording match':'Curated semantic synonym match (local rules)';
const applicationStages = ['SAVED','READY','APPLIED','RECRUITER_CONTACT','INTERVIEW','TECHNICAL_INTERVIEW','FINAL_INTERVIEW','OFFER','REJECTED','WITHDRAWN'];
const applicationStageLabel = (stage:string|null|undefined) => stage==='APPLIED'?'Applied — reported by you':stage?stage.split('_').map(word=>word[0]+word.slice(1).toLowerCase()).join(' '):'Not tracked';
const localDateTimeInput = () => {const date=new Date();const part=(value:number)=>String(value).padStart(2,'0');return `${date.getFullYear()}-${part(date.getMonth()+1)}-${part(date.getDate())}T${part(date.getHours())}:${part(date.getMinutes())}`;};

function ApplicationReview({application,documents,answerExportText,issues,profileId}:{application:Application;documents:Doc[];answerExportText:{documentId:string;text:string|null}|null;issues:string[];profileId:string}) {
  const latest=(kind:string)=>documents.filter(document=>document.kind===kind).sort((left,right)=>right.version-left.version)[0];
  const resume=latest('resume');
  const letter=latest('cover-letter');
  const exports=documents.filter(document=>document.kind==='application-answer-export').sort((left,right)=>right.version-left.version);
  const route=application.route_choices?.find(choice=>choice.route_id===application.route_id);
  return <section className="panel" aria-label="Application review">
    <h3>Application review</h3>
    <p className="muted">This screen reads the saved application and document history. Viewing or reloading it does not open an employer site, start automation, or submit anything.</p>
    <dl>
      <dt>Job</dt><dd>{application.title||'UNKNOWN'}</dd>
      <dt>Company</dt><dd>{application.company||'UNKNOWN'}</dd>
      <dt>Route</dt><dd>{route?`${application.adapter_knowledge?.provider||'UNKNOWN'}${application.adapter_knowledge?.tenant_identifier?' · '+application.adapter_knowledge.tenant_identifier:''} · ${route.requested_mode} · ${route.state}`:'UNKNOWN — no saved route choice is available.'}</dd>
      <dt>Resume</dt><dd>{resume?`Saved version ${resume.version} · ${resume.fact_ids.length} source facts · files ${Object.keys(resume.files).join(', ')||'UNKNOWN'}`:'UNKNOWN — no resume document is saved.'}{resume?.missing_fact_ids?.length?` · Missing sources: ${resume.missing_fact_ids.join(', ')}`:''}</dd>
      <dt>Cover letter</dt><dd>{letter?.preview_text?`Validated saved preview · version ${letter.version}`:letter?.preview_error?'BLOCKED — '+letter.preview_error:'UNKNOWN — no validated cover-letter preview is available.'}{letter?.avoid_list_error?' · BLOCKED — '+letter.avoid_list_error:''}{letter?.preview_text&&<pre aria-label="Saved cover letter preview" style={{whiteSpace:'pre-wrap',fontFamily:'inherit'}}>{letter.preview_text}</pre>}</dd>
      <dt>All answers</dt><dd>{answerExportText?.text?<><p>Reviewed export version {exports[0]?.version||'UNKNOWN'} · read from saved TXT document.</p><pre aria-label="Saved application answers" style={{whiteSpace:'pre-wrap',fontFamily:'inherit'}}>{answerExportText.text}</pre></>:exports.length?'UNKNOWN — the saved answer export could not be read back.':'UNKNOWN — no reviewed answer export is saved.'}</dd>
      <dt>Outstanding issues</dt><dd><ul aria-label="Outstanding application issues">{issues.map((issue,index)=><li key={index}>{issue}</li>)}</ul></dd>
      <ApplicationPreviewConfidence application={application} documents={documents} answerExportText={answerExportText} expectedProfileId={profileId}/>
    </dl>
    <ApplicationAdapterKnowledgePanel knowledge={application.adapter_knowledge}/>
  </section>;
}

function App() {
  const [tab,setTabState] = useState<Tab>('Jobs');
  const contentTab = navigationSurface(tab);
  const [profiles,setProfiles] = useState<Profile[]>([]);
  const [profileId,setProfileId] = useState(localStorage.getItem('mjobs-profile') || '');
  const recruiterClassificationClient = useMemo(() => ({
    classify: async (jobId: string): Promise<RecruiterClassification> => {
      const response = await api<{
        job_id: string;
        classification: RecruiterClassification['classification'];
        reasons: string[];
        evidence: Array<{
          classification: string;
          subject_type: string;
          source: string;
          evidence_ref: string;
        }>;
        unknowns: string[];
      }>(`/profiles/${encodeURIComponent(profileId)}/jobs/${encodeURIComponent(jobId)}/recruiter-classification`);
      const reasons = [
        ...response.reasons,
        ...response.unknowns.map(value => `Unknown: ${value.replaceAll('_', ' ')}.`),
      ].filter(value => typeof value === 'string' && value.trim());
      return {
        job_id: response.job_id,
        classification: response.classification,
        explanation: reasons.join(' ') || 'No current classification explanation is available.',
        evidence: response.evidence.map(item => ({
          signal: `${item.classification.replaceAll('_', ' ')} (${item.subject_type.toLowerCase()})`,
          detail: item.evidence_ref,
          source: item.source,
        })),
      };
    },
  }), [profileId]);
  const [editor,setEditor] = useState<Profile>(newProfile);
  const editorRef = useRef(editor);
  editorRef.current = editor;
  const [jobs,setJobs] = useState<Job[]>([]);
  const [focusedJobListEvidence,setFocusedJobListEvidence] = useState<{jobId:string;evidence:Job['search_evidence']}|null>(null);
  const [jobsNextCursor,setJobsNextCursor] = useState<string|null>(null);
  const [jobsHasMore,setJobsHasMore] = useState(false);
  const [jobsLoadingMore,setJobsLoadingMore] = useState(false);
  const [jobsLoadMoreError,setJobsLoadMoreError] = useState('');
  const [jobsPaginationTruncated,setJobsPaginationTruncated] = useState(false);
  const [jobsPaginationScope,setJobsPaginationScope] = useState<{profileId:string;queryKey:string}|null>(null);
  const [jobsFailedPageNavigation,setJobsFailedPageNavigation] = useState<{
    profileId:string;queryKey:string;cursor:string|null;pageNumber:number;fromPageNumber:number;
  }|null>(null);
  const jobsLoadingMoreRef = useRef(false);
  const [jobsPageNumber,setJobsPageNumber] = useState(1);
  const jobsPageCursors = useRef<(string|null)[]>([null]);
  const jobsPageNumberRef = useRef(1);
  const [jobsCollectionReceipt,setJobsCollectionReceipt] = useState<JobsCollectionReceipt|null>(null);
  const [jobsSearchScope,setJobsSearchScope] = useState<{
    profileId:string;searchProfileId:string;queryKey:string;sequence:number;membershipContext?:JobsMembershipContext;
  }|null>(null);
  const [comparisonRefreshScope,setComparisonRefreshScope]=useState<{profileId:string;queryKey:string}|null>(null);
  const [reviewJobsRevision,setReviewJobsRevision]=useState(0);
  const [historyReopen,setHistoryReopen]=useState<{profileId:string;searchId:string}|null>(null);
  const [searchReceiptLookupState,setSearchReceiptLookupState]=useState<{profileId:string;searchProfileId:string;lookup:SearchReceiptLookup}|null>(null);
  const [searchReceiptRevision,setSearchReceiptRevision]=useState(0);
  const [selectedJobIds,setSelectedJobIds] = useState<string[]>([]);
  const [selectedJobsById,setSelectedJobsById] = useState<Record<string,Pick<Job,'id'|'title'|'company'|'search_evidence'>>>({});
  const selectedJobIdsVersion = useRef(0);
  const [viewsRevision,setViewsRevision] = useState(0);
  const [showDismissed,setShowDismissed] = useState(false);
  const [showBlacklisted,setShowBlacklisted] = useState(false);
  const [jobNoteDraft,setJobNoteDraft] = useState('');
  const [jobNoteRequestId,setJobNoteRequestId] = useState(()=>crypto.randomUUID());
  const jobDispositionRequestIds = useRef(new Map<string,string>());
  const [manualCaptureOpen,setManualCaptureOpen] = useState(false);
  const [manualCapture,setManualCapture] = useState<ManualCaptureDraft>(emptyManualCapture);
  const [manualCaptureRequestId,setManualCaptureRequestId] = useState(()=>crypto.randomUUID());
  const [apps,setApps] = useState<Application[]>([]);
  const [selectedApplicationIds,setSelectedApplicationIds] = useState<string[]>([]);
  const [bulkApplicationStatus,setBulkApplicationStatus] = useState<BulkApplicationStatus>('');
  useEffect(()=>{resetSelectedJobIds();setSelectedApplicationIds([]);setBulkApplicationStatus('');},[profileId]);
  const [externalCompany,setExternalCompany]=useState('');
  const [externalTitle,setExternalTitle]=useState('');
  const [externalUrl,setExternalUrl]=useState('');
  const [externalSourceUrl,setExternalSourceUrl]=useState('');
  const [externalOrigin,setExternalOrigin]=useState('');
  const [externalDescription,setExternalDescription]=useState('');
  const [externalSource,setExternalSource]=useState<'MANUAL'|'REFERRAL'|'BROWSER'|'OTHER'>('MANUAL');
  const [externalAppliedAt,setExternalAppliedAt]=useState(localDateTimeInput);
  const externalCaptureRequestId=useRef(crypto.randomUUID());
  const [sources,setSources] = useState<Source[]>([]);
  const [sourceCandidates,setSourceCandidates] = useState<SourceCandidate[]>([]);
  const [sourceReportUrl,setSourceReportUrl] = useState('');
  const [sourceReportOrigin,setSourceReportOrigin] = useState('');
  const sourceReportRequest=useRef<{profileId:string;sourceUrl:string;origin:string;requestId:string}|null>(null);
  const [aiTaskSettings,setAITaskSettings] = useState<AITaskSettings>(defaultAITaskSettings);
  const [aiTaskFallbacks,setAITaskFallbacks] = useState<Partial<AITaskFallbacks>>({});
  const [aiSettingsLoading,setAISettingsLoading] = useState(false);
  const [aiSettingsReadError,setAISettingsReadError] = useState<{profileId:string;message:string}|null>(null);
  const [aiSettingsProfileId,setAISettingsProfileId] = useState('');
  const [providerCredentials,setProviderCredentials] = useState<ProviderCredential[]>([]);
  const [providerCredentialFeedback,setProviderCredentialFeedback] = useState<Record<CredentialProvider,{status:'CONNECTED'|'FAILED';code:string|null}|null>>({openai:null,anthropic:null});
  const [credentialDrafts,setCredentialDrafts] = useState<Record<CredentialProvider,string>>({openai:'',anthropic:''});
  const credentialSequence = useRef(0);
  const [aiCostPolicy,setAICostPolicy] = useState<AICostPolicy>(defaultAICostPolicy);
  const [aiCostLoading,setAICostLoading] = useState(false);
  const [aiCostReady,setAICostReady] = useState(false);
  const [aiCostPlan,setAICostPlan] = useState<AICostPlan|null>(null);
  const [aiCostHistory,setAICostHistory] = useState<AICostEvaluationResult[]>([]);
  const [aiUsageRefresh,setAIUsageRefresh] = useState(0);
  const [aiDocumentReviewConsent,setAIDocumentReviewConsent] = useState<Record<string,boolean>>({});
  const [aiDocumentPreparation,setAIDocumentPreparation] = useState<{runId:string;jobId:string}|null>(null);
  const COMPANY_SOURCES_PAGE_SIZE = 40;
  const [companySources,setCompanySources] = useState<CompanySourceView[]>([]);
  const [companySourcesTotalCount,setCompanySourcesTotalCount] = useState<number|null>(null);
  const [companySourcesPageNumber,setCompanySourcesPageNumber] = useState(1);
  const companySourcesPageCursors = useRef<(string|null)[]>([null]);
  const companySourcesPageNumberRef = useRef(1);
  const companySourcesScopeProfileRef = useRef('');
  const [companySourcesNextCursor,setCompanySourcesNextCursor] = useState<string|null>(null);
  const [companySourcesHasMore,setCompanySourcesHasMore] = useState(false);
  const [companySourcesLoading,setCompanySourcesLoading] = useState(false);
  const companySourcesLoadingRef = useRef(false);
  const [companySourcesError,setCompanySourcesError] = useState('');
  const [companySourcesFailedNavigation,setCompanySourcesFailedNavigation] = useState<{
    profileId:string;cursor:string|null;pageNumber:number;fromPageNumber:number;
  }|null>(null);
  const [discoveryRequests,setDiscoveryRequests] = useState<DiscoveryRequest[]>([]);
  const [companyRequestsLoading,setCompanyRequestsLoading] = useState(false);
  const companySourcesSequence = useRef(0);
  function resetCompanySourcesPagination() {
    companySourcesPageCursors.current=[null];
    companySourcesPageNumberRef.current=1;
    companySourcesScopeProfileRef.current='';
    companySourcesLoadingRef.current=false;
    setCompanySources([]);
    setCompanySourcesTotalCount(null);
    setCompanySourcesPageNumber(1);
    setCompanySourcesNextCursor(null);
    setCompanySourcesHasMore(false);
    setCompanySourcesLoading(false);
    setCompanySourcesError('');
    setCompanySourcesFailedNavigation(null);
  }
  const [operationMode,setOperationMode] = useState<OperationMode|null>(null);
  const [ops,setOps] = useState<Operation[]>([]);
  const [notificationsEnabled,setNotificationsEnabled] = useState(false);
  const [notificationReadError,setNotificationReadError] = useState(false);
  const [desktopNotificationSnapshot,setDesktopNotificationSnapshot] = useState<{profileId:string;operations:Operation[]}|null>(null);
  const [opsProfileId,setOpsProfileId] = useState<string|null>(null);
  const [deadLetters,setDeadLetters] = useState<Operation[]>([]);
  const [deadLetterCount,setDeadLetterCount] = useState(0);
  const [deadLettersProfileId,setDeadLettersProfileId] = useState<string|null>(null);
  const [auditEvents,setAuditEvents] = useState<AuditEvent[]>([]);
  const [auditHistoryLoading,setAuditHistoryLoading] = useState(false);
  const [companyDiscoveryActivity,setCompanyDiscoveryActivity] = useState<DiscoveryActivity[]>([]);
  const [companyDiscoveryActivityLoading,setCompanyDiscoveryActivityLoading] = useState(false);
  const [companyDiscoveryActivityError,setCompanyDiscoveryActivityError] = useState(false);
  const companyDiscoveryActivitySequence = useRef(0);
  const [companyDiscoveryQueueItems,setCompanyDiscoveryQueueItems] = useState<CompanyDiscoveryQueueItem[]>([]);
  const [companyDiscoveryQueueCounts,setCompanyDiscoveryQueueCounts] = useState<CompanyDiscoveryQueueCounts>({total:0,queued:0,running:0,succeeded:0,needs_review:0,cancelled:0,unknown:0});
  const [companyDiscoveryQueueLoading,setCompanyDiscoveryQueueLoading] = useState(false);
  const [companyDiscoveryQueueError,setCompanyDiscoveryQueueError] = useState(false);
  const companyDiscoveryQueueSequence = useRef(0);
  const [ready,setReady] = useState<{status:string;checks:Record<string,boolean>}|null>(null);
  const [automationSettings,setAutomationSettings]=useState<{external_submission_enabled:boolean;submission_limits:{hourly:number;daily:number;company:number}}|null>(null);
  const [automationCounts,setAutomationCounts]=useState<{profileId:string;queueDepth:AutomationQueueDepth|null;pendingApplications:number|null;dailySubmissionCount:number|null}|null>(null);
  const automationCountsSequence=useRef(0);
  const readinessRequest = useRef<AbortController|null>(null);
  const initialSalary = useMemo(()=>readSalarySelection(typeof window==='undefined'?'':window.location.search),[]);
  const [q,setQ] = useState(''); const [title,setTitle]=useState(''); const [company,setCompany]=useState(''); const [locationText,setLocationText]=useState(''); const [salaryMin,setSalaryMin]=useState(initialSalary.min); const [salaryMax,setSalaryMax]=useState(initialSalary.max); const [salaryPeriod,setSalaryPeriod]=useState<SalaryPeriod>(initialSalary.period); const [salaryPolicy,setSalaryPolicy]=useState<SalaryPolicy>(initialSalary.policy); const [minMatchScore,setMinMatchScore]=useState(''); const [experienceLevel,setExperienceLevel]=useState<ExperienceLevel|''>(''); const [employmentType,setEmploymentType]=useState<EmploymentType|''>(''); const [skillId,setSkillId]=useState(''); const [educationRequirement,setEducationRequirement]=useState<EducationRequirement|''>(''); const [clearanceLevel,setClearanceLevel]=useState<ClearanceLevel|''>(''); const [applicationLinkStatus,setApplicationLinkStatus]=useState<ApplicationLinkStatusFilter>(''); const [applicationPipelineStatus,setApplicationPipelineStatus]=useState<ApplicationPipelineStatusFilterValue>(''); const [applicationCapability,setApplicationCapability]=useState<ApplicationCapabilityFilterValue>(''); const [skillOptions,setSkillOptions]=useState<SearchSkill[]>([]); const [dateWindow,setDateWindow]=useState<DateWindowControl>(''); const [dateStart,setDateStart]=useState(''); const [dateEnd,setDateEnd]=useState(''); const [atsProvider,setAtsProvider]=useState<'greenhouse'|'lever'|'mock-ats'|''>(''); const [jobSourceId,setJobSourceId]=useState(''); const [remote,setRemote]=useState(''); const [provider,setProvider]=useState(''); const [sort,setSort]=useState('score');
  const [detail,setDetail]=useState<Job|null>(null);
  const [jobActivityRefreshRevision,setJobActivityRefreshRevision]=useState(0);
  const [applicationRoutePlan,setApplicationRoutePlan]=useState<{scope:string;plan:JobRoutePlan}|null>(null);
  const [applicationRouteSelection,setApplicationRouteSelection]=useState<{profileId:string;jobId:string;routeId:string}|null>(null);
  const [roleLensSelection,setRoleLensSelection]=useState<(RoleLensChoice & {profileId:string;jobId:string})|null>(null);
  const [tailorResume,setTailorResume]=useState(true);
  const [includeResumeContact,setIncludeResumeContact]=useState(false);
  const [coverLetterLength,setCoverLetterLength]=useState<'VERY_SHORT'|'CONCISE'|'NORMAL'|'DETAILED'>('NORMAL');
  const [coverLetterStyle,setCoverLetterStyle]=useState<'professional'|'warm'|'technical'|'direct'|'conversational'|'formal'>('professional');
  const [coverLetterStorySelection,setCoverLetterStorySelection]=useState<{profileId:string;profileVersion:string;jobId:string;jobFingerprint:string;storyIds:string[]}|null>(null);
  const [resumeStorySelection,setResumeStorySelection]=useState<{profileId:string;profileVersion:string;jobId:string;jobFingerprint:string;storyIds:string[]}|null>(null);
  const [resumeSelection,setResumeSelection]=useState<ResumeFactChoice|null>(null);
  const [resumeAlignmentPreview,setResumeAlignmentPreview]=useState<{profileId:string;jobId:string;profileVersion:string;jobFingerprint:string}|null>(null);
  const [pageFitPreview,setPageFitPreview]=useState<ResumePageFitPreview|null>(null);
  const [pageFitGenerated,setPageFitGenerated]=useState<ResumePageFitGenerated|null>(null);
  const [pageFitError,setPageFitError]=useState('');
  useEffect(()=>{setTailorResume(true);setIncludeResumeContact(false);setResumeSelection(null);setResumeAlignmentPreview(null);setPageFitPreview(null);setPageFitGenerated(null);setPageFitError('');setRoleLensSelection(null);setCoverLetterStorySelection(null);setResumeStorySelection(null);setJobNoteDraft('');setJobNoteRequestId(crypto.randomUUID());jobDispositionRequestIds.current.clear();},[detail?.id,profileId,editor.version]);
  useEffect(()=>{setSourceCandidates([]);setExternalOrigin('');setExternalSourceUrl('');},[profileId]);
  const [selectedApp,setSelectedApp]=useState<Application|null>(null);
  const [requestedApplicationReadback,setRequestedApplicationReadbackState]=useState<ApplicationFollowUpReadbackIdentity|null>(null);
  const [successfulApplicationReadback,setSuccessfulApplicationReadbackState]=useState<ApplicationFollowUpReadbackIdentity|null>(null);
  const requestedApplicationReadbackRef=useRef<ApplicationFollowUpReadbackIdentity|null>(null);
  const successfulApplicationReadbackRef=useRef<ApplicationFollowUpReadbackIdentity|null>(null);
  // Update readiness before React schedules a render. An old application control
  // must not admit a new action after another selection has already started.
  function setRequestedApplicationReadback(value:ApplicationFollowUpReadbackIdentity|null) {
    requestedApplicationReadbackRef.current=value;setRequestedApplicationReadbackState(value);
  }
  function setSuccessfulApplicationReadback(value:ApplicationFollowUpReadbackIdentity|null) {
    successfulApplicationReadbackRef.current=value;setSuccessfulApplicationReadbackState(value);
  }
  const [applicationLoading,setApplicationLoading]=useState<{sequence:number;profileId:string;id:string}|null>(null);
  const applicationReadbackBlocked=!!applicationLoading&&(selectedApp?.id!==applicationLoading.id||selectedApp?.profile_id!==applicationLoading.profileId);
  const [reviewQueueApplications,setReviewQueueApplications]=useState<ReviewQueueApplication[]>([]);
  const [reviewQueueLoading,setReviewQueueLoading]=useState(false);
  const [reviewQueueLoadError,setReviewQueueLoadError]=useState(false);
  const [answerExportText,setAnswerExportText]=useState<{documentId:string;text:string|null}|null>(null);
  const [applicationTracking,setApplicationTracking]=useState<ApplicationTracking|null>(null);
  const [applicationStatusDraft,setApplicationStatusDraft]=useState('');
  const [applicationNoteDraft,setApplicationNoteDraft]=useState('');
  const [applicationNoteRequestId,setApplicationNoteRequestId]=useState(()=>crypto.randomUUID());
  const applicationStatusRequestIds=useRef(new Map<string,string>());
  const [answerDrafts,setAnswerDrafts]=useState<AnswerDraft[]>([]);
  const sensitiveSuggestionTimers=useRef(new Map<number,number>());
  useEffect(()=>{
    const timers=sensitiveSuggestionTimers.current;
    return()=>{for(const timer of timers.values())window.clearTimeout(timer);timers.clear();};
  },[profileId,selectedApp?.id]);
  const [answerConfidencePolicy,setAnswerConfidencePolicy]=useState<AnswerConfidencePolicy>(defaultAnswerConfidencePolicy);
  const [answerConfidencePolicyDraft,setAnswerConfidencePolicyDraft]=useState<AnswerConfidencePolicy>(defaultAnswerConfidencePolicy);
  const [answerConfidencePolicyProfileId,setAnswerConfidencePolicyProfileId]=useState('');
  const [docs,setDocs]=useState<Doc[]>([]);
  const [documentArchive,setDocumentArchive]=useState<ArchivableDocument[]>([]);
  const [documentArchiveLoading,setDocumentArchiveLoading]=useState(false);
  const [documentArchiveBusy,setDocumentArchiveBusy]=useState(false);
  const [documentArchiveError,setDocumentArchiveError]=useState('');
  const [resumes,setResumes]=useState<Resume[]>([]);
  const [sourceProvider,setSourceProvider]=useState('greenhouse'); const [leverRegion,setLeverRegion]=useState('global'); const [tenant,setTenant]=useState(''); const [sourceIntervalMinutes,setSourceIntervalMinutes]=useState(30); const [sourceConcurrency,setSourceConcurrency]=useState(1); const [sourceTimeout,setSourceTimeout]=useState(10); const [sourceRate,setSourceRate]=useState(60); const [sourceJitter,setSourceJitter]=useState(30);
    const selectSourceProvider=(next:string)=>{setSourceProvider(next);if(next==='yubhub')setSourceRate(rate=>Math.min(rate,30));};
  const [searchProfiles,setSearchProfiles]=useState<SearchProfile[]>([]); const [searchProfilesLoadedFor,setSearchProfilesLoadedFor]=useState(''); const [searchScheduleDrafts,setSearchScheduleDrafts]=useState<Record<string,SavedSearchScheduleValue>>({}); const [selectedSearchProfileId,setSelectedSearchProfileId]=useState(''); const [searchCollectionSourceIds,setSearchCollectionSourceIds]=useState<Record<string,string>>({}); const [searchName,setSearchName]=useState(''); const [searchTitles,setSearchTitles]=useState(''); const [searchOptionalSkills,setSearchOptionalSkills]=useState<string[]>([]); const [searchRemote,setSearchRemote]=useState<'ANY'|'REQUIRED'|'EXCLUDED'>('ANY'); const [searchEmployment,setSearchEmployment]=useState('FULL_TIME'); const [searchSource,setSearchSource]=useState('all'); const [searchRemoteResidenceState,setSearchRemoteResidenceState]=useState(''); const [searchStates,setSearchStates]=useState(''); const [searchCities,setSearchCities]=useState(''); const [searchWorkArrangements,setSearchWorkArrangements]=useState<string[]>([]); const [editingSearchId,setEditingSearchId]=useState(''); const [savedJobSearchName,setSavedJobSearchName]=useState('');
  const [campaignOverride,setCampaignOverride]=useState<{profileId:string;searchId:string;value:CampaignConfigurationDraft}|null>(null);
  const currentCampaignOverride=campaignOverride?.profileId===profileId&&campaignOverride.searchId===editingSearchId?campaignOverride.value:null;
  const campaignConfiguration=currentCampaignOverride??campaignConfigurationDraft(
    searchProfiles.find(search=>search.id===editingSearchId&&search.profile_id===profileId)?.criteria.campaign_configuration,
  );
  const [firstRunAcknowledgements,setFirstRunAcknowledgements]=useState<Record<string,string[]>>({});
  const [firstRunSearchComplete,setFirstRunSearchComplete]=useState(false);
  const [firstRunSourceId,setFirstRunSourceId]=useState('');
  const [firstRunSearchId,setFirstRunSearchId]=useState('');
  const [firstRunAnchor,setFirstRunAnchor]=useState('');
  const [titleSuggestions,setTitleSuggestions]=useState<SearchProfileTitleSuggestion[]>([]); const [titleSuggestionsLoading,setTitleSuggestionsLoading]=useState(false); const [titleSuggestionsError,setTitleSuggestionsError]=useState(''); const [titleSuggestionsRefresh,setTitleSuggestionsRefresh]=useState(0);
  const [skillGapData,setSkillGapData]=useState<SkillGapHeatmapData|undefined>(); const [skillGapStatus,setSkillGapStatus]=useState<'loading'|'error'|'ready'>('loading'); const [skillGapError,setSkillGapError]=useState('');
  const learningPlanProfileVersion=editor.id===profileId&&editor.version&&skillGapData?.profile_version===editor.version?editor.version:'';
  const skillGapLearningPlan=useSkillGapLearningPlan({profileId:learningPlanProfileVersion?profileId:'',profileVersion:learningPlanProfileVersion});
  const [prefilterCriteria,setPrefilterCriteria]=useState<JobPrefilterCriteria>({include_titles:[],exclude_titles:[],required_keywords:[],excluded_keywords:[],exact_phrases:[]});
  const [employerCriteria,setEmployerCriteria]=useState<EmployerSearchCriteria>({company_include:[],company_exclude:[]});
  const [busy,setBusy]=useState(''); const [error,setError]=useState(''); const [notice,setNotice]=useState('');
  const [activeOp,setActiveOp]=useState('');
  const [collectionState,setCollectionState]=useState(readCollectionState);
  const collectionSession=useRef<{controller:AbortController;profileId:string;searchId:string}|null>(null);
  function readCollectionState():{intents:CollectionIntent[];unavailable:boolean} {
    try {return {intents:loadCollectionIntents(localStorage),unavailable:false};}
    catch {return {intents:[],unavailable:true};}
  }
  function refreshCollectionState() {setCollectionState(readCollectionState());}
  useEffect(()=>{
    const changed=(event:StorageEvent)=>{if(isCollectionStorageKey(event.key))refreshCollectionState();};
    window.addEventListener('storage',changed);
    return ()=>{
      window.removeEventListener('storage',changed);
      collectionSession.current?.controller.abort();
      collectionSession.current=null;
    };
  },[]);
  useEffect(()=>{
    const session=collectionSession.current;
    if(session&&(session.profileId!==profileId||session.searchId!==selectedSearchProfileId))session.controller.abort();
  },[profileId,selectedSearchProfileId]);
  const profileRef = useRef(profileId); profileRef.current = profileId;
  const selectedAppRef = useRef(selectedApp); selectedAppRef.current = selectedApp;
  const applicationTrackingRef = useRef(applicationTracking); applicationTrackingRef.current = applicationTracking;
  const answerDraftsRef = useRef(answerDrafts); answerDraftsRef.current = answerDrafts;
  const browserCaptureClients = useRef(new Map<string, ReturnType<typeof createBrowserJobExtractionCaptureClient>>());
  const searchScheduleDraftsRef = useRef<Record<string,SavedSearchScheduleValue>>({});
  useEffect(()=>{
    const profileKey=profileId||'new-profile';
    setFirstRunSourceId('');
    setFirstRunSearchId('');
    try {
      const saved=JSON.parse(localStorage.getItem(`mjobs-first-run-acknowledgements:${profileKey}`)||'[]') as unknown;
      setFirstRunAcknowledgements(current=>({...current,[profileKey]:Array.isArray(saved)?saved.filter((item):item is string=>typeof item==='string'):[]}));
    } catch {
      setFirstRunAcknowledgements(current=>({...current,[profileKey]:[]}));
    }
    setFirstRunSearchComplete(false);
    if(!profileId)return;
    let current=true;
    void searchHistoryClient.loadHistory(profileId,{limit:1}).then(response=>{
      if(current&&profileRef.current===profileId)setFirstRunSearchComplete(response.profile_id===profileId&&response.items.some(item=>item.status==='COMPLETED'));
    }).catch(()=>{if(current&&profileRef.current===profileId)setFirstRunSearchComplete(false);});
    return ()=>{current=false;};
  },[profileId]);
  function acknowledgeFirstRunStep(stepId:string) {
    const profileKey=profileId||'new-profile';
    const key=`mjobs-first-run-acknowledgements:${profileKey}`;
    let existing:string[]=[];
    try {const saved=JSON.parse(localStorage.getItem(key)||'[]') as unknown;if(Array.isArray(saved))existing=saved.filter((item):item is string=>typeof item==='string');} catch {existing=[];}
    const next=[...new Set([...existing,stepId])];
    localStorage.setItem(key,JSON.stringify(next));
    setFirstRunAcknowledgements(current=>({...current,[profileKey]:next}));
  }
  function updateSearchScheduleDraft(searchId:string,saved:SavedSearchScheduleValue,next:SavedSearchScheduleValue) {
    const updated={...searchScheduleDraftsRef.current};
    const sameWindow=next.window===null?saved.window===null:!!saved.window&&next.window.time_zone===saved.window.time_zone&&next.window.start_local===saved.window.start_local&&next.window.end_local===saved.window.end_local;
    if(next.enabled===saved.enabled&&next.interval===saved.interval&&sameWindow)delete updated[searchId];
    else updated[searchId]=next;
    searchScheduleDraftsRef.current=updated;
    setSearchScheduleDrafts(updated);
  }
  function clearSearchScheduleDrafts() {
    const empty:Record<string,SavedSearchScheduleValue>={};
    searchScheduleDraftsRef.current=empty;
    setSearchScheduleDrafts(empty);
  }
  const profileBaselineRef = useRef<Profile|null>(null);
  const factReviewReloadSequence = useRef(0);
  const [factRejections,setFactRejections]=useState<FactRejections|null>(null);
  const [factRejectionError,setFactRejectionError]=useState('');
  useEffect(()=>{
    let current=true;
    setFactRejections(null);setFactRejectionError('');
    const version=editor.id===profileId?editor.version:undefined;
    if(profileId&&version)void api<FactRejections>(`/profiles/${encodeURIComponent(profileId)}/fact-rejections`).then(result=>{
      if(!current)return;
      if(!factReviewMatchesProfileVersion(profileId,version,result)||!Array.isArray(result.facts))throw new Error(FACT_REVIEW_VERSION_MISMATCH_MESSAGE);
      setFactRejections(result);
    }).catch(error=>{if(current)setFactRejectionError(error instanceof Error?error.message:String(error));});
    return()=>{current=false;};
  },[profileId,editor.id,editor.version]);
  function currentFactReview(fact:Fact) {
    const baseline=profileBaselineRef.current;
    if(!baseline||baseline.id!==profileId||factRejections?.profile_id!==profileId||factRejections.profile_version!==baseline.version)return undefined;
    const id=fact.fact_id||fact.id;
    const saved=baseline.facts.find(item=>(item.fact_id||item.id)===id);
    if(!saved||(['kind','text','source','confidence','verified','user_approved'] as const).some(key=>saved[key]!==fact[key]))return undefined;
    return factRejections.facts.find(item=>item.fact_id===id);
  }
  async function reloadSavedFactReview(discardDraft:boolean) {
    const id=profileId, baseline=profileBaselineRef.current;
    if(!id||!baseline||baseline.id!==id)throw new Error('Select a saved profile before reloading its fact review.');
    const draftAtStart=editorRef.current;
    const draftChanged=hasUnsavedProfileDraft(draftAtStart,baseline);
    if(draftChanged!==discardDraft)throw new Error('The profile draft changed. Review the reload choice before continuing.');
    const draftFingerprint=profileDraftFingerprint(draftAtStart);
    const sequence=++factReviewReloadSequence.current;
    const saved=await api<Profile>(`/profiles/${encodeURIComponent(id)}`);
    const loaded={...saved,contact:saved.contact||{},preferences:saved.preferences||{},facts:(saved.facts||[]).map(f=>({...f,id:f.fact_id||f.id}))};
    const review=await api<FactRejections>(`/profiles/${encodeURIComponent(id)}/fact-rejections`);
    if(profileRef.current!==id||sequence!==factReviewReloadSequence.current)return;
    assertProfileDraftUnchanged(editorRef.current,draftFingerprint);
    if(saved.id!==id||typeof saved.version!=='string'||!factReviewMatchesProfileVersion(id,saved.version,review)||!Array.isArray(review.facts))
      throw new Error('The saved profile changed again. Reload its current facts before reviewing.');
    profileBaselineRef.current=loaded;
    setEditor(loaded);
    setFactRejections(review);
    setFactRejectionError('');
    setNotice('Saved facts and their review status were reloaded for the current profile version.');
  }
  async function rejectCareerFact(fact:Fact) {
    const review=currentFactReview(fact);
    const id=profileId,version=profileBaselineRef.current?.version;
    if(!id||!version||review?.review_status!=='PENDING'||fact.verified||fact.user_approved)throw new Error('Save and reload this pending fact before rejecting it.');
    let result:{profile_id:string;profile_version:string;fact_id:string;fact_sha256:string;decision:string;decision_id:string};
    try {
      result=await api<{profile_id:string;profile_version:string;fact_id:string;fact_sha256:string;decision:string;decision_id:string}>(
        `/profiles/${encodeURIComponent(id)}/facts/${encodeURIComponent(review.fact_id)}/reject`,
        {method:'POST',body:JSON.stringify({decision:'REJECT',confirmed:true,expected_profile_version:version,fact_sha256:review.fact_sha256})});
    } catch(error) {
      if(isFactReviewVersionConflict(error)) {
        setFactRejections(null);
        setFactRejectionError(FACT_REVIEW_VERSION_MISMATCH_MESSAGE);
      }
      throw error;
    }
    if(result.profile_id!==id||result.profile_version!==version||result.fact_id!==review.fact_id||result.fact_sha256!==review.fact_sha256||result.decision!=='REJECT')throw new Error('The server did not confirm this fact rejection.');
    const updated=await api<FactRejections>(`/profiles/${encodeURIComponent(id)}/fact-rejections`);
    if(updated.profile_id!==id||updated.profile_version!==version||!updated.facts.some(item=>item.fact_id===review.fact_id&&item.review_status==='REJECTED'&&item.decision_id===result.decision_id))throw new Error('The saved fact rejection could not be read back.');
    if(profileRef.current===id&&profileBaselineRef.current?.version===version){setFactRejections(updated);setFactRejectionError('');setNotice('Fact rejection saved. The original fact remains unapproved and unchanged.');}
  }
  const queryRef = useRef({q,title,company,locationText,salaryMin,salaryMax,salaryPeriod,salaryPolicy,minMatchScore,experienceLevel,employmentType,skillId,educationRequirement,clearanceLevel,applicationLinkStatus,applicationPipelineStatus,applicationCapability,dateWindow,dateStart,dateEnd,atsProvider,jobSourceId,sort,remote,provider,showDismissed,showBlacklisted,searchProfileId:selectedSearchProfileId}); queryRef.current={q,title,company,locationText,salaryMin,salaryMax,salaryPeriod,salaryPolicy,minMatchScore,experienceLevel,employmentType,skillId,educationRequirement,clearanceLevel,applicationLinkStatus,applicationPipelineStatus,applicationCapability,dateWindow,dateStart,dateEnd,atsProvider,jobSourceId,sort,remote,provider,showDismissed,showBlacklisted,searchProfileId:selectedSearchProfileId};
  const searchSelectionHydratedProfile = useRef('');
  const initialSearchSelection = useRef(true);
  useEffect(()=>{
    if(typeof window==='undefined')return;
    const next=salarySearchUrl(window.location.href,{min:salaryMin,max:salaryMax,period:salaryPeriod,policy:salaryPolicy});
    const current=window.location.pathname+window.location.search+window.location.hash;
    if(next!==current)window.history.replaceState(window.history.state,'',next);
  },[salaryMin,salaryMax,salaryPeriod,salaryPolicy]);
  useEffect(()=>{
    if(typeof window==='undefined')return;
    const restore=()=>{
      const next=readSalarySelection(window.location.search);
      setSalaryMin(next.min);setSalaryMax(next.max);setSalaryPeriod(next.period);setSalaryPolicy(next.policy);
    };
    window.addEventListener('popstate',restore);
    return()=>window.removeEventListener('popstate',restore);
  },[]);
  const profileListSequence = useRef(0);
  const jobsSequence = useRef(0); const jobsPageAppendSequence = useRef(0); const detailSequence = useRef(0); const appSequence = useRef(0); const applicationTrackingSequence = useRef(0); const editorSequence = useRef(0); const applicationRestoreProfile = useRef(''); const reviewQueueSequence = useRef(0); const documentArchiveSequence = useRef(0);
  const searchReceiptSequence = useRef(0);
  const navigationSequence = useRef(0);
  const pendingNavigationAnchor = useRef('');
  const pendingApplicationRestore = useRef<{profileId:string;navigation:number}|null>(null);

  useEffect(()=>{
    const anchor=pendingNavigationAnchor.current;
    pendingNavigationAnchor.current='';
    if(anchor)document.getElementById(anchor)?.scrollIntoView({block:'start'});
  },[tab]);

  function setTab(next:Tab) {
    ++navigationSequence.current;
    ++appSequence.current;
    setApplicationLoading(null);
    applicationRestoreProfile.current=profileRef.current;
    setTabState(next);
    if(next==='Automation')void refresh(profileRef.current,true).catch(error=>setError(String(error)));
    if(next==='Jobs'&&detail)void refresh(profileRef.current).catch(error=>setError(String(error)));
  }

  async function refresh(id=profileId, includeDailySubmissionCount=contentTab==='Automation') {
    const profileListRequest=++profileListSequence.current;
    const countsRequest=id===profileRef.current?++automationCountsSequence.current:null;
    if(countsRequest!==null)setAutomationCounts(null);
    const navigation=navigationSequence.current;
    const restoreApplication = !!id&&id===profileRef.current&&applicationRestoreProfile.current!==id&&pendingApplicationRestore.current?.profileId!==id
      ?localStorage.getItem(`mjobs-selected-application:${id}`):null;
    // Claim restoration before awaiting reads so concurrent refreshes cannot replay it.
    const restoreClaim=restoreApplication!==null?{profileId:id,navigation}:null;
    if(restoreClaim)pendingApplicationRestore.current=restoreClaim;
    const companySequence = ++companySourcesSequence.current;
    // This refresh supersedes any pending page read, whose stale finally
    // cannot release the shared navigation lock after the sequence advances.
    if(companySourcesLoadingRef.current){
      companySourcesLoadingRef.current=false;
      setCompanySourcesLoading(false);
    }
    const preserveCompanyPage = id === companySourcesScopeProfileRef.current;
    const activeCompanyPage = preserveCompanyPage ? companySourcesPageNumberRef.current : 1;
    const activeCompanyCursor = activeCompanyPage > 1 ? (companySourcesPageCursors.current[activeCompanyPage - 1] ?? null) : null;
    setCompanyRequestsLoading(true);
    try {
      const suffix = id ? `?profile_id=${encodeURIComponent(id)}` : '';
      const companySourcesParams = new URLSearchParams();
      if (id) companySourcesParams.set('profile_id', id);
      companySourcesParams.set('limit', String(COMPANY_SOURCES_PAGE_SIZE));
      if (activeCompanyCursor) companySourcesParams.set('cursor', activeCompanyCursor);
      const dailySubmissionSuffix=includeDailySubmissionCount?`${suffix?'&':'?'}include_daily_submission_count=true`:'';
      const selectedDetailId=id===profileRef.current?detail?.id:null;
      const selectedDetailSequence=detailSequence.current;
      const selectedDetailRequest=selectedDetailId
        ?api<Job>(`/jobs/${encodeURIComponent(selectedDetailId)}?profile_id=${encodeURIComponent(id!)}`).catch(()=>null)
        :Promise.resolve(null);
      const [p,a,s,o,sp,cs,dr,sc,automation,detailReadback] = await Promise.all([api<{profiles:Profile[]}>('/profiles'),api<{applications:Application[];pending_count:number;daily_submission_count?:number|null}>('/applications'+suffix+dailySubmissionSuffix),api<{sources:Source[]}>('/sources'),api<{operations:Operation[];queue_depth:AutomationQueueDepth}>('/operations'+suffix),id?api<{search_profiles:SearchProfile[]}>('/search-profiles'+suffix):Promise.resolve({search_profiles:[]} as {search_profiles:SearchProfile[]}),api<{company_sources:CompanySourceView[];total_count?:number;next_cursor?:string|null;has_more?:boolean}>('/company-sources/view?'+companySourcesParams),api<{requests:DiscoveryRequest[]}>('/company-discovery/requests'+suffix),id?api<{candidates:SourceCandidate[]}>('/source-candidates'+suffix):Promise.resolve({candidates:[]} as {candidates:SourceCandidate[]}),api<{external_submission_enabled:boolean;submission_limits:{hourly:number;daily:number;company:number}}>('/settings'),selectedDetailRequest]);
      setAutomationSettings(automation);
      if(companySequence===companySourcesSequence.current&&id===profileRef.current){
        companySourcesScopeProfileRef.current=id;
        setCompanySources(cs.company_sources);
        setCompanySourcesTotalCount(typeof cs.total_count==='number'?cs.total_count:null);
        const nextCursor=typeof cs.next_cursor==='string'&&cs.next_cursor?cs.next_cursor:null;
        setCompanySourcesNextCursor(nextCursor);
        setCompanySourcesHasMore(Boolean(cs.has_more&&nextCursor));
        setCompanySourcesError('');
        setCompanySourcesFailedNavigation(null);
        if(!activeCompanyCursor){
          companySourcesPageCursors.current=[null];
          companySourcesPageNumberRef.current=1;
          setCompanySourcesPageNumber(1);
        }
      }
      if(discoveryRequestReadbackIsCurrent(id,profileRef.current,companySequence,companySourcesSequence.current))setDiscoveryRequests(dr.requests);
      if(profileListRequest===profileListSequence.current)setProfiles(p.profiles);setSources(s.sources);if(id===profileRef.current){setApps(a.applications);setOps(o.operations);if(detailReadback&&selectedDetailId&&profileListRequest===profileListSequence.current&&detailSequence.current===selectedDetailSequence){setDetail(current=>current?.id===selectedDetailId?detailReadback:current);setJobActivityRefreshRevision(value=>value+1);}if(countsRequest!==null&&countsRequest===automationCountsSequence.current)setAutomationCounts({profileId:id,queueDepth:o.queue_depth??null,pendingApplications:Number.isSafeInteger(a.pending_count)?a.pending_count:null,dailySubmissionCount:typeof a.daily_submission_count==='number'&&Number.isSafeInteger(a.daily_submission_count)&&a.daily_submission_count>=0?a.daily_submission_count:null});setOpsProfileId(id);setSearchProfiles(sp.search_profiles.map(search=>({...search,scheduler:search.criteria.scheduler??search.scheduler})));setSearchProfilesLoadedFor(id);clearSearchScheduleDrafts();setSourceCandidates(sc.candidates);
        if(restoreClaim&&pendingApplicationRestore.current===restoreClaim&&navigation===navigationSequence.current&&applicationRestoreProfile.current!==id){
          const summary=a.applications.find(row=>row.id===restoreApplication);
          if(summary){setTabState('Applications');await showApp(restoreApplication!,summary,false);}
          else {
            const olderSummary=await loadApplicationHistorySummary(applicationHistoryClient,id,restoreApplication!);
            if(id===profileRef.current&&navigation===navigationSequence.current){
              setTabState('Applications');await showApp(restoreApplication!,olderSummary,false);
            }
          }
          if(pendingApplicationRestore.current===restoreClaim&&id===profileRef.current&&navigation===navigationSequence.current)applicationRestoreProfile.current=id;
        }
      }
    } finally {
      if(companySequence===companySourcesSequence.current)setCompanyRequestsLoading(false);
      // Failed reads release only this claim; explicit navigation remains authoritative.
      if(restoreClaim&&pendingApplicationRestore.current===restoreClaim)pendingApplicationRestore.current=null;
    }
  }
  async function loadCompanySourcesPage(id:string, navigation:{cursor:string|null;pageNumber:number}) {
    if(companySourcesLoadingRef.current)return;
    const companySequence=++companySourcesSequence.current;
    companySourcesLoadingRef.current=true;
    setCompanySourcesLoading(true);
    setCompanySourcesError('');
    const params=new URLSearchParams();
    if(id)params.set('profile_id',id);
    params.set('limit',String(COMPANY_SOURCES_PAGE_SIZE));
    if(navigation.cursor)params.set('cursor',navigation.cursor);
    try {
      const cs=await api<{company_sources:CompanySourceView[];total_count?:number;next_cursor?:string|null;has_more?:boolean}>('/company-sources/view?'+params);
      if(companySequence!==companySourcesSequence.current||id!==profileRef.current)return;
      companySourcesScopeProfileRef.current=id;
      companySourcesPageCursors.current=companySourcesPageCursors.current.slice(0,navigation.pageNumber-1);
      companySourcesPageCursors.current[navigation.pageNumber-1]=navigation.cursor;
      companySourcesPageNumberRef.current=navigation.pageNumber;
      setCompanySourcesPageNumber(navigation.pageNumber);
      setCompanySources(cs.company_sources);
      setCompanySourcesTotalCount(typeof cs.total_count==='number'?cs.total_count:null);
      const nextCursor=typeof cs.next_cursor==='string'&&cs.next_cursor?cs.next_cursor:null;
      setCompanySourcesNextCursor(nextCursor);
      setCompanySourcesHasMore(Boolean(cs.has_more&&nextCursor));
      setCompanySourcesFailedNavigation(null);
    } catch(error) {
      if(companySequence!==companySourcesSequence.current||id!==profileRef.current)return;
      setCompanySourcesError(error instanceof Error?error.message:String(error));
      setCompanySourcesFailedNavigation({
        profileId:id,cursor:navigation.cursor,pageNumber:navigation.pageNumber,
        fromPageNumber:companySourcesPageNumberRef.current,
      });
    } finally {
      if(companySequence===companySourcesSequence.current){
        companySourcesLoadingRef.current=false;
        setCompanySourcesLoading(false);
      }
    }
  }
  async function loadDeadLetters(id=profileId) {
    if(!id){setDeadLetters([]);setDeadLetterCount(0);setDeadLettersProfileId(null);return;}
    const response=await api<{count:number;operations:Operation[]}>('/operations/dead-letter-queue?profile_id='+encodeURIComponent(id));
    if(id===profileRef.current){setDeadLetters(response.operations);setDeadLetterCount(response.count);setDeadLettersProfileId(id);}
  }
  async function loadAuditHistory(id=profileId) {
    if(!id){setAuditEvents([]);setAuditHistoryLoading(false);return;}
    if(id===profileRef.current)setAuditHistoryLoading(true);
    try {
      const response=await api<{events:AuditEvent[]}>('/profiles/'+encodeURIComponent(id)+'/audit-history');
      if(id===profileRef.current)setAuditEvents(response.events);
    } finally {
      if(id===profileRef.current)setAuditHistoryLoading(false);
    }
  }
  async function loadCompanyDiscoveryActivity(id=profileId) {
    const sequence=++companyDiscoveryActivitySequence.current;
    if(!id){setCompanyDiscoveryActivity([]);setCompanyDiscoveryActivityError(false);setCompanyDiscoveryActivityLoading(false);return;}
    setCompanyDiscoveryActivityLoading(true);setCompanyDiscoveryActivityError(false);
    try {
      const response=await api<{profile_id:string;events:CompanyDiscoveryActivityEvent[]}>(
        `/profiles/${encodeURIComponent(id)}/company-discovery/activity?limit=100`);
      if(response.profile_id!==id)throw new Error('Company discovery activity profile mismatch.');
      const rows=Array.isArray(response.events)?discoveryActivity(response.events.map((event,index)=>({
        ...event,id:`${event.event_type}:${event.timestamp||'undated'}:${index}`,
      })),100):[];
      if(sequence===companyDiscoveryActivitySequence.current&&id===profileRef.current)setCompanyDiscoveryActivity(rows);
    } catch {
      if(sequence===companyDiscoveryActivitySequence.current&&id===profileRef.current)setCompanyDiscoveryActivityError(true);
    } finally {
      if(sequence===companyDiscoveryActivitySequence.current&&id===profileRef.current)setCompanyDiscoveryActivityLoading(false);
    }
  }
  async function loadCompanyDiscoveryQueue(id=profileId) {
    const sequence=++companyDiscoveryQueueSequence.current;
    if(!id){setCompanyDiscoveryQueueItems([]);setCompanyDiscoveryQueueCounts({total:0,queued:0,running:0,succeeded:0,needs_review:0,cancelled:0,unknown:0});setCompanyDiscoveryQueueError(false);setCompanyDiscoveryQueueLoading(false);return;}
    setCompanyDiscoveryQueueLoading(true);setCompanyDiscoveryQueueError(false);
    try {
      const response=await api<{profile_id:string;items:CompanyDiscoveryQueueItem[];counts:CompanyDiscoveryQueueCounts}>(
        `/profiles/${encodeURIComponent(id)}/company-discovery/queue?limit=100`);
      if(response.profile_id!==id)throw new Error('Company discovery queue profile mismatch.');
      if(sequence===companyDiscoveryQueueSequence.current&&id===profileRef.current){
        setCompanyDiscoveryQueueItems(Array.isArray(response.items)?response.items:[]);
        setCompanyDiscoveryQueueCounts(response.counts);
      }
    } catch {
      if(sequence===companyDiscoveryQueueSequence.current&&id===profileRef.current)setCompanyDiscoveryQueueError(true);
    } finally {
      if(sequence===companyDiscoveryQueueSequence.current&&id===profileRef.current)setCompanyDiscoveryQueueLoading(false);
    }
  }
  function resetJobsListState() {
    ++jobsPageAppendSequence.current;
    jobsLoadingMoreRef.current=false;
    jobsPageCursors.current=[null];jobsPageNumberRef.current=1;setJobsPageNumber(1);
    setJobs([]);setFocusedJobListEvidence(null);setJobsNextCursor(null);setJobsHasMore(false);setJobsLoadingMore(false);setJobsPaginationScope(null);setJobsLoadMoreError('');setJobsFailedPageNavigation(null);setJobsPaginationTruncated(false);
  }
  async function loadJobs(
    id=profileId,
    onCurrentError?:(error:unknown)=>void,
    cursor?:string,
    selectionRefresh?:{profileId:string;queryKey:string;selectionVersion:number;cursor:string|null;pageNumber:number},
    pageNavigation?:{cursor:string|null;pageNumber:number},
  ) {
    const current=queryRef.current;
    const requestedSearchId=current.searchProfileId;
    const queryKey=JSON.stringify(current);
    const isAppend=pageNavigation!==undefined;
    const selectionVersion=selectedJobIdsVersion.current;
    if(isAppend){
      if(!pageNavigation||!jobsPaginationScope||jobsPaginationScope.profileId!==id||jobsPaginationScope.queryKey!==queryKey||jobsLoadingMoreRef.current)return;
      jobsLoadingMoreRef.current=true;setJobsLoadingMore(true);
    }else{
      jobsLoadingMoreRef.current=false;setJobsLoadingMore(false);
    }
    // Keep jobsSequence fixed during page navigation so comparison scope and selected rows stay intact.
    const sequence=isAppend?jobsSequence.current:++jobsSequence.current;
    const appendSequence=++jobsPageAppendSequence.current;
    const params = new URLSearchParams({q:current.q,sort:current.sort});
    const isCurrent=()=>sequence===jobsSequence.current&&appendSequence===jobsPageAppendSequence.current&&
      id===profileRef.current&&requestedSearchId===queryRef.current.searchProfileId&&queryKey===JSON.stringify(queryRef.current);
    const selectedSearchProfile=searchProfiles.find(search=>search.id===requestedSearchId&&search.profile_id===id);
    const selectedSearchProfileActive=!!selectedSearchProfile;
    if(current.title)params.set('title',current.title);if(current.company)params.set('company',current.company);
    if(current.locationText)params.set('location',current.locationText);
    applySalarySearchParams(params,{min:current.salaryMin,max:current.salaryMax,period:current.salaryPeriod,policy:current.salaryPolicy});
    if(current.minMatchScore)params.set('min_match_score',current.minMatchScore);
    if(current.experienceLevel)params.set('experience_level',current.experienceLevel);
    if(current.employmentType)params.set('employment_type',current.employmentType);
    if(current.skillId)params.set('skill',current.skillId);
    if(current.educationRequirement)params.set('education_requirement',current.educationRequirement);
    if(current.clearanceLevel)params.set('clearance_level',current.clearanceLevel);
    if(current.applicationLinkStatus||current.searchProfileId)params.set('application_link_status',current.applicationLinkStatus);
    if(current.applicationPipelineStatus||current.searchProfileId)params.set('application_pipeline_status',current.applicationPipelineStatus);
    if(current.applicationCapability||current.searchProfileId)params.set('application_capability',current.applicationCapability);
    if(current.dateWindow==='LEGACY_14_DAYS')params.set('posted_within_days','14');
    else if(current.dateWindow&&current.dateWindow!=='CUSTOM')params.set('date_window',current.dateWindow);
    else if(current.dateWindow==='CUSTOM'&&current.dateStart&&current.dateEnd){params.set('date_window','CUSTOM');params.set('date_start',utcDateBound(current.dateStart));params.set('date_end',utcDateBound(current.dateEnd));}
    else if(selectedSearchProfileActive)params.set('date_window','ANY');
    if(current.atsProvider)params.set('ats_provider',current.atsProvider);if(current.jobSourceId)params.set('job_source_id',current.jobSourceId);
    if(id)params.set('profile_id',id);if(current.remote)params.set('remote_type',current.remote);if(current.provider)params.set('provider',current.provider);
    if(selectedSearchProfileActive){params.set('search_profile_id',requestedSearchId);params.set('override_saved_match_score','true');params.set('override_saved_job_filters','true');}
    if(current.showDismissed||selectedSearchProfile?.criteria.job_filters?.include_dismissed===true)
      params.set('include_dismissed',String(current.showDismissed));
    params.set('include_blacklisted',String(current.showBlacklisted));
    const requestParams=new URLSearchParams(params);
    if(isAppend&&pageNavigation?.cursor)requestParams.set('cursor',pageNavigation.cursor);
    else if(!isAppend&&cursor!==undefined)requestParams.set('cursor',cursor);
    try {
      const result=await api<{jobs:Job[];next_cursor?:string|null;has_more?:boolean;pagination_truncated?:boolean;membership_context?:JobsMembershipContext}>('/jobs?'+requestParams);
      if(!isCurrent())return;
      const membershipContext=selectedSearchProfileActive&&result.membership_context!==undefined
        ?requireJobsMembership(result.membership_context,id,requestedSearchId,params):undefined;
      setComparisonRefreshScope(null);
      setJobsLoadMoreError('');
      setJobsFailedPageNavigation(null);
      if(isAppend&&pageNavigation){
        setJobs(result.jobs);
        jobsPageCursors.current=jobsPageCursors.current.slice(0,pageNavigation.pageNumber-1);
        jobsPageCursors.current[pageNavigation.pageNumber-1]=pageNavigation.cursor;
        jobsPageNumberRef.current=pageNavigation.pageNumber;setJobsPageNumber(pageNavigation.pageNumber);
      }else{
        const preserveFailedSelection=selectionRefresh?.profileId===id&&selectionRefresh.queryKey===queryKey&&
          selectionRefresh.selectionVersion===selectionVersion;
        if(preserveFailedSelection&&selectedJobIdsVersion.current===selectionVersion){
          jobsPageCursors.current=jobsPageCursors.current.slice(0,selectionRefresh.pageNumber-1);
          jobsPageCursors.current[selectionRefresh.pageNumber-1]=selectionRefresh.cursor;
          jobsPageNumberRef.current=selectionRefresh.pageNumber;setJobsPageNumber(selectionRefresh.pageNumber);
        }else{
          jobsPageCursors.current=[null];jobsPageNumberRef.current=1;setJobsPageNumber(1);
          if(selectedJobIdsVersion.current===selectionVersion)resetSelectedJobIds();
        }
        setJobs(result.jobs);
        setJobsSearchScope(selectedSearchProfileActive?{
          profileId:id,searchProfileId:requestedSearchId,queryKey,sequence,membershipContext,
        }:null);
      }
      const nextCursor=typeof result.next_cursor==='string'&&result.next_cursor?result.next_cursor:null;
      setJobsNextCursor(nextCursor);
      setJobsHasMore(Boolean(result.has_more&&nextCursor));
      setJobsPaginationTruncated(Boolean(result.pagination_truncated&&!nextCursor));
      const activePageNumber=pageNavigation?.pageNumber??(
        selectionRefresh?.profileId===id&&selectionRefresh.queryKey===queryKey?selectionRefresh.pageNumber:1);
      setJobsPaginationScope(nextCursor||activePageNumber>1?{profileId:id,queryKey}:null);
    } catch(error) {
      if(!isCurrent())return;
      if(isAppend){
        setJobsLoadMoreError(error instanceof Error?error.message:String(error));
        if(pageNavigation)setJobsFailedPageNavigation({...pageNavigation,profileId:id,queryKey,
          fromPageNumber:jobsPageNumberRef.current});
        return;
      }
      if(!onCurrentError)throw error;
      onCurrentError(error);
    } finally {
      if(sequence===jobsSequence.current&&appendSequence===jobsPageAppendSequence.current){
        jobsLoadingMoreRef.current=false;setJobsLoadingMore(false);
      }
    }
  }
  function refreshJobsAfterComparison() {
    ++detailSequence.current;
    setError('');resetJobsListState();setDetail(null);setJobsSearchScope(null);
    void loadJobs(profileId,error=>setError(String(error)));
  }
  function setSelectedSearchProfile(id:string,owner=profileId) {
    setSelectedSearchProfileId(id);
    queryRef.current.searchProfileId=id;
    if(owner)localStorage.setItem(`mjobs-search-profile:${owner}`,id);
  }
  function selectSearchProfile(id:string) {
    setJobsCollectionReceipt(null);
    setHistoryReopen(null);
    setError('');setNotice('');
    setSelectedSearchProfile(id);
    const selected=searchProfiles.find(search=>search.id===id&&search.profile_id===profileId);
    const criteria:SearchProfile['criteria']=selected?.criteria||{include_titles:[],remote:'',employment_types:[]};
    setEmployerCriteria({
      company_include:Array.isArray(criteria.company_include)?criteria.company_include as string[]:[],
      company_exclude:Array.isArray(criteria.company_exclude)?criteria.company_exclude as string[]:[],
    });
    setPrefilterCriteria({
      include_titles:Array.isArray(criteria.include_titles)?criteria.include_titles as string[]:[],
      exclude_titles:Array.isArray(criteria.exclude_titles)?criteria.exclude_titles as string[]:[],
      required_keywords:Array.isArray(criteria.required_keywords)?criteria.required_keywords as string[]:[],
      excluded_keywords:Array.isArray(criteria.excluded_keywords)?criteria.excluded_keywords as string[]:[],
      exact_phrases:Array.isArray(criteria.exact_phrases)?criteria.exact_phrases as string[]:[],
    });
    const filters=selected?.criteria.job_filters;
    setShowDismissed(filters?.include_dismissed===true);
    setShowBlacklisted(filters?.include_blacklisted===true);
    const canonicalWindow=criteria.date_window&&criteria.date_window!=='ANY'?criteria.date_window as DateWindow:'';
    setDateWindow(canonicalWindow||legacyDateWindow(filters?.posted_within_days));setDateStart(utcDateInput(criteria.date_start));setDateEnd(utcDateInput(criteria.date_end));
    if(filters){setQ(filters.q);setTitle(filters.title||'');setCompany(filters.company||'');setLocationText(filters.location||'');setSalaryMin(filters.salary_min||'');setSalaryMax(filters.salary_max||'');setSalaryPeriod((filters.salary_period||'YEAR') as SalaryPeriod);setSalaryPolicy((filters.salary_policy||'DEFAULT') as SalaryPolicy);setMinMatchScore(filters.min_match_score||'');setExperienceLevel((filters.experience_level||'') as ExperienceLevel|'');setEmploymentType((filters.employment_type||'') as EmploymentType|'');setSkillId(filters.skill||'');setEducationRequirement((filters.education_requirement||'') as EducationRequirement|'');setClearanceLevel((filters.clearance_level||'') as ClearanceLevel|'');setApplicationLinkStatus((filters.application_link_status||'') as ApplicationLinkStatusFilter);setApplicationPipelineStatus((filters.application_pipeline_status||'') as ApplicationPipelineStatusFilterValue);setApplicationCapability((filters.application_capability||'') as ApplicationCapabilityFilterValue);setAtsProvider((filters.ats_provider||'') as 'greenhouse'|'lever'|'mock-ats'|'');setJobSourceId(filters.job_source_id||'');setRemote(filters.remote_type);setProvider(filters.provider);setSort(filters.sort);}
    else {setQ('');setTitle('');setCompany('');setLocationText('');setSalaryMin('');setSalaryMax('');setSalaryPeriod('YEAR');setSalaryPolicy('DEFAULT');setMinMatchScore('');setExperienceLevel('');setEmploymentType('');setSkillId('');setEducationRequirement('');setClearanceLevel('');setApplicationLinkStatus('');setApplicationPipelineStatus('');setApplicationCapability('');setAtsProvider('');setJobSourceId('');setRemote('');setProvider('');setSort('score');}
  }
  function reviewSavedSearchJobs(ownerProfileId:string,searchProfileId:string) {
    if(!profileId||ownerProfileId!==profileId||profileRef.current!==profileId||
      !searchProfiles.some(search=>search.id===searchProfileId&&search.profile_id===profileId))return;
    ++jobsSequence.current;
    ++detailSequence.current;
    selectSearchProfile(searchProfileId);
    setHistoryReopen({profileId:ownerProfileId,searchId:searchProfileId});
    setReviewJobsRevision(current=>current+1);
    setTab('Jobs');
  }
  async function collectSavedSearch(search:Pick<SearchProfile,'id'>,sourceId:string) {
    if(busy||collectionSession.current)return;
    const activeProfile=profileRef.current;
    const currentSearch=searchProfiles.find(candidate=>candidate.id===search.id&&candidate.profile_id===activeProfile);
    if(!activeProfile||!currentSearch) {setError('Select this saved search’s career profile before collecting.');return;}
    if(isJobsFilterSnapshot(currentSearch))return;
    const source=sourceForSearchCollection(currentSearch,sources,activeProfile,sourceId);
    if(!source) {setError('This saved search is paused or the selected source is not enabled and allowed by this search.');return;}
    if(sourceCollectionBackedOff(source)) {setError('This source is in backoff. Wait before collecting again.');return;}
    selectSearchProfile(currentSearch.id);
    await runSavedSearchCollection({profile_id:activeProfile,search_profile_id:currentSearch.id,
      source_id:source.id,source_name:source.name,request_id:crypto.randomUUID(),
      operation_id:null,phase:'SUBMITTING'},true);
  }

  async function runSavedSearchCollection(original:CollectionIntent,submit:boolean) {
    if(busy||collectionSession.current||original.profile_id!==profileRef.current)return;
    const session={controller:new AbortController(),profileId:original.profile_id,searchId:queryRef.current.searchProfileId};
    collectionSession.current=session;
    const isCurrent=()=>collectionSession.current===session&&profileRef.current===session.profileId
      &&queryRef.current.searchProfileId===session.searchId;
    let intent=original;
    setBusy(submit?'Collecting saved search':'Reconciling collection');setError('');setNotice('');
    try {
      await withRequestDeadline(async(_request,signal)=>{
        if(submit) {
          if(!storeCollectionIntent(localStorage,intent))throw new Error('Reconcile the original collection request before starting another collection.');
          refreshCollectionState();
          let result:{operation_id:string};
          try {
            result=await api<{operation_id:string}>('/sources/'+encodeURIComponent(intent.source_id)+'/collect',{
              method:'POST',signal,body:JSON.stringify(withSavedSearchCollectionScope({
                profile_id:intent.profile_id,request_id:intent.request_id},intent.search_profile_id)),
            });
          } catch(error) {
            if(collectionDisabledBeforeAdmission(error)) {
              if(!removeCollectionIntent(localStorage,intent))throw new Error(COLLECTION_STORAGE_ERROR);
              throw new Error('This saved search is disabled. Re-enable it before collecting jobs.');
            }
            const uncertain:CollectionIntent={...intent,phase:'UNCERTAIN'};
            if(storeCollectionIntent(localStorage,uncertain,intent))intent=uncertain;
            throw new Error('The collection result is uncertain. Reconcile its original request before collecting again.');
          }
          if(!validCollectionId(result.operation_id))throw new Error(COLLECTION_SCOPE_ERROR);
          const tracking:CollectionIntent={...intent,operation_id:result.operation_id,phase:'TRACKING'};
          if(!storeCollectionIntent(localStorage,tracking,intent))throw new Error(COLLECTION_STORAGE_ERROR);
          intent=tracking;
        } else {
          const latest=loadCollectionIntents(localStorage).find(value=>sameCollectionRequest(value,intent));
          if(!latest)throw new Error('The saved collection changed. Reload its status before reconciling.');
          intent=latest;
          if(!intent.operation_id) {
            const response=await api<{operations:Operation[]}>('/operations?profile_id='+encodeURIComponent(intent.profile_id)
              +'&request_id='+encodeURIComponent(intent.request_id),{signal});
            const operation=uniqueCollectionOperation(intent,response.operations);
            if(!operation)throw new Error('The original collection request is not yet visible. It remains unresolved; no request was resent.');
            const tracking:CollectionIntent={...intent,operation_id:operation.id,phase:'TRACKING'};
            if(!storeCollectionIntent(localStorage,tracking,intent))throw new Error(COLLECTION_STORAGE_ERROR);
            intent=tracking;
          }
        }
        refreshCollectionState();
        while(true) {
          signal.throwIfAborted();
          const operation=await api<Operation>('/operations/'+encodeURIComponent(intent.operation_id!),{signal});
          if(!collectionOperationMatches(intent,operation))throw new Error(COLLECTION_SCOPE_ERROR);
          if(!isCurrent()) {session.controller.abort();signal.throwIfAborted();}
          setActiveOp(operation.id);
          setOps(current=>[operation,...current.filter(item=>item.id!==operation.id)]);
          if(queryRef.current.searchProfileId===intent.search_profile_id) {
            setJobsCollectionReceipt({profile_id:intent.profile_id,search_profile_id:intent.search_profile_id,
              source_id:intent.source_id,operation_id:operation.id,state:operation.state,error:operation.error,
              attempt_count:operation.attempt_count,updated_at:operation.updated_at,
              current_step:operation.current_step??null,next_attempt_at:operation.next_attempt_at??null});
          }
          if(terminal.has(operation.state)) {
            if(!removeCollectionIntent(localStorage,intent))throw new Error(COLLECTION_STORAGE_ERROR);
            refreshCollectionState();
            if(queryRef.current.searchProfileId===intent.search_profile_id)setSearchReceiptRevision(current=>current+1);
            if(operation.state!=='COMPLETED')throw new Error('Collection '+operation.state.toLowerCase().replaceAll('_',' ')+'. Review Activity for details.');
            setNotice('Collection completed successfully.');
            if(queryRef.current.searchProfileId===intent.search_profile_id)setTab('Jobs');
            await refresh(intent.profile_id);
            if(isCurrent())await loadJobs(intent.profile_id);
            return;
          }
          await waitForCollectionReadback(signal);
        }
      },globalThis.fetch,{signal:session.controller.signal,timeoutMs:210000,
        timeoutMessage:'The collection is still pending. Reconcile its original request before collecting again.'});
    } catch(error) {
      if(submit&&intent.phase==='SUBMITTING') {
        try {storeCollectionIntent(localStorage,{...intent,phase:'UNCERTAIN'},intent);}
        catch { /* The original durable intent remains unresolved. */ }
      }
      if(isCurrent()&&!session.controller.signal.aborted)setError(error instanceof Error?error.message:String(error));
    } finally {
      if(collectionSession.current===session) {
        collectionSession.current=null;setBusy('');setActiveOp('');refreshCollectionState();
      }
    }
  }

  async function deleteSavedSearch(search:SearchProfile) {
    if(search.profile_id!==profileRef.current)return;
    await action('Deleting saved search',async()=>{
      const result=await api<{deleted:boolean;cancellation_pending:boolean}>(`/search-profiles/${encodeURIComponent(search.id)}?profile_id=${encodeURIComponent(search.profile_id)}`,{method:'DELETE'});
      if(profileRef.current!==search.profile_id)return;
      setSearchProfiles(current=>current.filter(item=>item.id!==search.id));
      if(queryRef.current.searchProfileId===search.id)setSelectedSearchProfile('',search.profile_id);
      if(editingSearchId===search.id){setEditingSearchId('');setCampaignOverride(null);}
      setSearchScheduleDrafts(current=>{const next={...current};delete next[search.id];return next;});
      setNotice(`Deleted ${search.name}.${result.cancellation_pending?' Active discovery cancellation is pending.':' Discovery cancellation is complete.'}`);
    });
  }
  function applySearchProfileSeed(seed:SearchProfileSeedDraft) {
    setSearchName(seed.name);
    setSearchTitles(seed.includeTitles.join('\n'));
    setSearchRemote(seed.remote);
    setSearchEmployment(seed.employmentType);
    setSearchSource('all');
    setSearchOptionalSkills([]);
    setSearchRemoteResidenceState(seed.remoteResidenceState||'');
    setSearchStates((seed.states||[]).join('\n'));
    setSearchCities((seed.cities||[]).join('\n'));
    setSearchWorkArrangements(seed.workArrangements||[]);
    setEditingSearchId('');
    setCampaignOverride(null);
    setNotice('Example loaded into the form. Review or edit it, then save when ready.');
  }
  function editSavedSearch(search:SearchProfile) {
    setEditingSearchId(search.id);
    setCampaignOverride(null);
    setSearchName(search.name);
    setSearchTitles(search.criteria.include_titles.join('\n'));
    setSearchOptionalSkills(search.criteria.optional_skills||[]);
    setSearchRemote(search.criteria.remote as 'ANY'|'REQUIRED'|'EXCLUDED');
    setSearchEmployment(search.criteria.employment_types[0]||'');
    setSearchSource(search.source_ids.length===0?'all':search.source_ids.length===1?search.source_ids[0]:'preserve');
    setSearchRemoteResidenceState(search.criteria.remote_residence_state||'');
    setSearchStates((search.criteria.states||[]).join('\n'));
    setSearchCities((search.criteria.cities||[]).join('\n'));
    setSearchWorkArrangements(search.criteria.work_arrangements||[]);
    setNotice(`Editing ${search.name}. Save to update this search.`);
  }
  async function addSuggestedTitle(targetProfileId:string,suggestedTitle:string) {
    const selected=searchProfiles.find(search=>search.id===targetProfileId&&search.profile_id===profileId);
    if(!selected||!suggestedTitle.trim())throw new Error('Choose a saved search for this profile before adding a title.');
    const titles=Array.isArray(selected.criteria.include_titles)?selected.criteria.include_titles:[];
    if(titles.some(value=>value.localeCompare(suggestedTitle,undefined,{sensitivity:'accent'})===0))
      throw new Error('This title is already saved in the selected search.');
    if(busy)throw new Error('Wait for the current action to finish before adding a title.');
    setBusy('Adding suggested title');setError('');setNotice('');
    try {
      await api('/search-profiles',{method:'PUT',body:JSON.stringify({
        id:selected.id,profile_id:selected.profile_id,name:selected.name,
        include_titles:[...titles,suggestedTitle],source_ids:selected.source_ids,
      })});
      const readback=await api<{search_profiles:SearchProfile[]}>(
        `/search-profiles?profile_id=${encodeURIComponent(selected.profile_id)}`
      );
      const saved=readback.search_profiles.find(search=>search.id===selected.id);
      const savedTitles=Array.isArray(saved?.criteria.include_titles)?saved.criteria.include_titles:[];
      const titleWasSaved=savedTitles.some(value=>value.localeCompare(suggestedTitle,undefined,{sensitivity:'accent'})===0);
      if(profileRef.current!==selected.profile_id||saved?.profile_id!==selected.profile_id
        ||!titleWasSaved||JSON.stringify(saved?.source_ids||[])!==JSON.stringify(selected.source_ids||[]))
        throw new Error('Could not confirm that this title was saved to the selected search.');
      setSearchProfiles(readback.search_profiles||[]);
      setNotice(`Added ${suggestedTitle} to ${selected.name}.`);
    } catch(error) {
      setError(error instanceof Error?error.message:String(error));
      throw error;
    } finally {setBusy('');setActiveOp('');}
  }
  async function savePrefilterCriteria() {
    const selected=searchProfiles.find(search=>search.id===selectedSearchProfileId&&search.profile_id===profileId);
    if(!selected||!profileId)return;
    await action('Saving title and keyword filters',async()=>{
      await api('/search-profiles',{method:'PUT',body:JSON.stringify({
        id:selected.id,profile_id:profileId,name:selected.name,source_ids:selected.source_ids,
        ...prefilterCriteria,
      })});
      const response=await api<{search_profiles:SearchProfile[]}>(`/search-profiles?profile_id=${encodeURIComponent(profileId)}`);
      setSearchProfiles(response.search_profiles||[]);
      setNotice(`Saved title and keyword filters for ${selected.name}.`);
    });
  }
  async function saveEmployerCriteria(expected:EmployerSearchCriteria) {
    const selected=searchProfiles.find(search=>search.id===selectedSearchProfileId&&search.profile_id===profileId);
    if(!selected||!profileId)return;
    const owner=profileId;
    await action('Saving employer rules',async()=>{
      await api('/search-profiles',{method:'PUT',body:JSON.stringify({
        id:selected.id,profile_id:owner,name:selected.name,source_ids:selected.source_ids,...expected,
      })});
      const response=await api<{search_profiles:SearchProfile[]}>(`/search-profiles?profile_id=${encodeURIComponent(owner)}`);
      const saved=response.search_profiles.find(search=>search.id===selected.id&&search.profile_id===owner);
      if(!saved||JSON.stringify(saved.criteria.company_include)!==JSON.stringify(expected.company_include)
        ||JSON.stringify(saved.criteria.company_exclude)!==JSON.stringify(expected.company_exclude))
        throw new Error('Could not confirm saved employer rules. Reload the search before retrying.');
      if(profileRef.current===owner){setEmployerCriteria(expected);setSearchProfiles(response.search_profiles);setNotice(`Employer rules saved for ${selected.name}.`);}
    });
  }
  async function loadSkillGapHeatmap(id=profileId) {
    if(!id){setSkillGapData(undefined);setSkillGapStatus('ready');setSkillGapError('');return;}
    setSkillGapStatus('loading');setSkillGapError('');
    try {
      const response=await api<{profile_id:string}&SkillGapHeatmapData>(`/profiles/${encodeURIComponent(id)}/skill-gap-heatmap`);
      if(response.profile_id!==id)throw new Error('Heatmap profile mismatch.');
      if(profileRef.current===id){setSkillGapData(response);setSkillGapStatus('ready');}
    } catch(error) {
      if(profileRef.current===id){setSkillGapError(error instanceof Error?error.message:String(error));setSkillGapStatus('error');}
    }
  }
  async function saveCurrentJobFilters() {
    const name=savedJobSearchName.trim();
    if(!profileId||!name)return;
    const selected=searchProfiles.find(search=>search.id===selectedSearchProfileId&&search.profile_id===profileId);
    const {job_filters:previousFilters,...semanticCriteria}=selected?.criteria||{};
    const arrangementBasis=previousFilters ? previousFilters.arrangement_basis??'STORED'
      : selected ? 'EVALUATED' : 'STORED';
    const id=crypto.randomUUID();
    await action('Saving Jobs filters',async()=>{
      await api('/search-profiles',{method:'PUT',body:JSON.stringify({id,profile_id:profileId,name,enabled:false,...semanticCriteria,date_window:dateWindow&&dateWindow!=='LEGACY_14_DAYS'?dateWindow:'ANY',date_start:dateWindow==='CUSTOM'?utcDateBound(dateStart):null,date_end:dateWindow==='CUSTOM'?utcDateBound(dateEnd):null,source_ids:selected?.source_ids||[],job_filters:{arrangement_basis:arrangementBasis,q,title,company,location:locationText,salary_min:salaryMin,salary_max:salaryMax,salary_period:salaryPeriod,salary_policy:salaryPolicy,min_match_score:minMatchScore,experience_level:experienceLevel,employment_type:employmentType,skill:skillId,education_requirement:educationRequirement,clearance_level:clearanceLevel,application_link_status:applicationLinkStatus,application_pipeline_status:applicationPipelineStatus,application_capability:applicationCapability,posted_within_days:dateWindow==='LEGACY_14_DAYS'?'14':'',ats_provider:atsProvider,job_source_id:jobSourceId,include_dismissed:showDismissed,include_blacklisted:showBlacklisted,remote_type:remote,provider,sort}})});
      setSavedJobSearchName('');setSelectedSearchProfile(id);
      setNotice('Saved Jobs filters. Select this search to restore its controls and matching jobs.');
    });
  }
  async function readiness() {
    // A slow poll must finish or time out before another poll can replace it.
    if(readinessRequest.current)return;
    const controller=new AbortController();readinessRequest.current=controller;
    try {
      const result=await requestWithDeadline('/readiness',{signal:controller.signal},response=>response.json());
      if(!controller.signal.aborted)setReady(result);
    } catch {
      if(!controller.signal.aborted)setReady({status:'unavailable',checks:{api:false}});
    } finally {
      if(readinessRequest.current===controller)readinessRequest.current=null;
    }
  }
  useEffect(() => {void api<{skills:SearchSkill[]}>('/search-skills').then(r=>setSkillOptions(r.skills)).catch(e=>setError(String(e)));void api<{operation_mode:OperationMode;notifications?:{enabled:boolean}}>('/settings').then(s=>{setOperationMode(s.operation_mode);setNotificationsEnabled(s.notifications?.enabled===true);}).catch(e=>setError(String(e)));void readiness();const timer=setInterval(()=>void readiness(),15000);return()=>{clearInterval(timer);readinessRequest.current?.abort();readinessRequest.current=null;};},[]);
  // Invalidate the prior profile before starting reads for the current one.
  useEffect(()=>{setDeadLetters([]);setDeadLetterCount(0);setAuditEvents([]);setAuditHistoryLoading(false);setCompanyDiscoveryActivity([]);setCompanyDiscoveryActivityError(false);setCompanyDiscoveryActivityLoading(false);++companyDiscoveryActivitySequence.current;setCompanyDiscoveryQueueItems([]);setCompanyDiscoveryQueueCounts({total:0,queued:0,running:0,succeeded:0,needs_review:0,cancelled:0,unknown:0});setCompanyDiscoveryQueueError(false);setCompanyDiscoveryQueueLoading(false);++companyDiscoveryQueueSequence.current;},[profileId]);
  useEffect(()=>{if(contentTab==='Activity'||contentTab==='Diagnostics'){void loadDeadLetters(profileId).catch(e=>setError(String(e)));void loadCompanyDiscoveryActivity(profileId);if(contentTab==='Activity'){void loadAuditHistory(profileId).catch(e=>setError(String(e)));void loadCompanyDiscoveryQueue(profileId);}}},[tab,profileId]);
  useEffect(()=>{
    let current=true;
    const selected=searchProfiles.find(search=>search.id===selectedSearchProfileId&&search.profile_id===profileId);
    if(!profileId||!selected){setTitleSuggestions([]);setTitleSuggestionsLoading(false);setTitleSuggestionsError('');return()=>{current=false;};}
    setTitleSuggestionsLoading(true);setTitleSuggestionsError('');
    void api<{profile_id:string;search_profile_id:string;suggestions:SearchProfileTitleSuggestion[]}>(
      `/profiles/${encodeURIComponent(profileId)}/search-profile-suggestions?search_profile_id=${encodeURIComponent(selected.id)}`
    ).then(result=>{
      if(current&&profileRef.current===profileId&&result.profile_id===profileId&&result.search_profile_id===selected.id)setTitleSuggestions(result.suggestions||[]);
      else if(current&&profileRef.current===profileId)throw new Error('Suggestions did not match the selected search profile.');
    }).catch(error=>{
      if(current&&profileRef.current===profileId){setTitleSuggestions([]);setTitleSuggestionsError(error instanceof Error?error.message:String(error));}
    }).finally(()=>{if(current)setTitleSuggestionsLoading(false);});
    return()=>{current=false;};
  },[profileId,selectedSearchProfileId,searchProfiles,titleSuggestionsRefresh]);
  useEffect(()=>{
    if(contentTab==='Learning')void loadSkillGapHeatmap(profileId);
  },[tab,profileId]);
  useEffect(()=>{
    const sequence=++reviewQueueSequence.current;
    if(contentTab!=='Review Queue'||!profileId){setReviewQueueApplications([]);setReviewQueueLoading(false);setReviewQueueLoadError(false);return;}
    const selectedProfile=profileId;
    const summaries=apps.filter(application=>application.profile_id===selectedProfile);
    setReviewQueueApplications([]);setReviewQueueLoading(summaries.length>0);setReviewQueueLoadError(false);
    void Promise.all(summaries.map(async summary=>{
      try {
        const detail=await api<Application>(`/profiles/${encodeURIComponent(selectedProfile)}/applications/${encodeURIComponent(summary.id)}`);
        if(detail.profile_id!==selectedProfile||detail.id!==summary.id)return {application:null,failed:true};
        return {application:{...summary,state:detail.state,target:detail.target,trace:detail.trace,question_preflight:detail.question_preflight,review_blockers:detail.review_blockers},failed:false};
      } catch { return {application:null,failed:true}; }
    })).then(rows=>{
      if(sequence===reviewQueueSequence.current&&profileRef.current===selectedProfile){
        setReviewQueueApplications(rows.flatMap(row=>row.application?[row.application]:[]) as ReviewQueueApplication[]);
        setReviewQueueLoadError(rows.some(row=>row.failed));
        setReviewQueueLoading(false);
      }
    });
    return ()=>{if(reviewQueueSequence.current===sequence)reviewQueueSequence.current++;};
  },[tab,profileId,apps]);
  useEffect(()=>{
    let current=true;const selected=profileId;const defaults=defaultAnswerConfidencePolicy();
    setAnswerConfidencePolicy(defaults);setAnswerConfidencePolicyDraft(defaults);setAnswerConfidencePolicyProfileId('');
    if(!selected)return()=>{current=false;};
    void api<{policy:AnswerConfidencePolicy}>(`/profiles/${encodeURIComponent(selected)}/application-answer-confidence-thresholds`)
      .then(result=>{if(current&&profileRef.current===selected){setAnswerConfidencePolicy(result.policy);setAnswerConfidencePolicyDraft(result.policy);setAnswerConfidencePolicyProfileId(selected);}})
      .catch(error=>{if(current&&profileRef.current===selected)setError(String(error));});
    return()=>{current=false;};
  },[profileId]);
  useEffect(() => {const sequence=++editorSequence.current;++appSequence.current;profileBaselineRef.current=null;localStorage.setItem('mjobs-profile',profileId);setApplicationLoading(null);setSearchProfiles([]);setHistoryReopen(null);setSearchProfilesLoadedFor('');searchSelectionHydratedProfile.current='';clearSearchScheduleDrafts();setSelectedSearchProfileId('');setJobSourceId('');setShowDismissed(false);setShowBlacklisted(false);setApplicationPipelineStatus('');setApplicationCapability('');setDetail(null);setSelectedApp(null);setRequestedApplicationReadback(null);setSuccessfulApplicationReadback(null);setApplicationTracking(null);setApplicationStatusDraft('');setApplicationNoteDraft('');setApplicationNoteRequestId(crypto.randomUUID());externalCaptureRequestId.current=crypto.randomUUID();setExternalCompany('');setExternalTitle('');setExternalUrl('');setExternalDescription('');setExternalAppliedAt(localDateTimeInput());setDocs([]);setResumes([]);setApps([]);setOps([]);resetCompanySourcesPagination();setAITaskSettings(defaultAITaskSettings());setAITaskFallbacks({});setAISettingsProfileId('');setAISettingsReadError(null);setAISettingsLoading(!!profileId);void refresh(profileId).catch(e=>setError(String(e)));if(profileId){void api<Profile>('/profiles/'+encodeURIComponent(profileId)).then(p=>{if(sequence===editorSequence.current&&p.id===profileRef.current){const loaded={...p,contact:p.contact||{},preferences:p.preferences||{},facts:(p.facts||[]).map(f=>({...f,id:f.fact_id||f.id}))};setEditor(loaded);profileBaselineRef.current=loaded;}}).catch(e=>setError(String(e)));void api<{resumes:Resume[]}>('/profiles/'+encodeURIComponent(profileId)+'/resumes').then(r=>{if(sequence===editorSequence.current&&profileId===profileRef.current)setResumes(r.resumes);}).catch(e=>setError(String(e)));void api<{tasks:AITaskSettings;fallback_capabilities:AITaskFallbacks}>(`/profiles/${encodeURIComponent(profileId)}/ai-task-settings`).then(r=>{if(sequence===editorSequence.current&&profileId===profileRef.current){setAITaskSettings(r.tasks);setAITaskFallbacks(r.fallback_capabilities);setAISettingsProfileId(profileId);}}).catch(e=>{if(sequence===editorSequence.current&&profileId===profileRef.current)setAISettingsReadError({profileId,message:e instanceof Error?e.message:String(e)});}).finally(()=>{if(sequence===editorSequence.current)setAISettingsLoading(false);});}else setAISettingsLoading(false);},[profileId]);
  useEffect(()=>{
    if(!profileId||searchProfilesLoadedFor!==profileId||searchSelectionHydratedProfile.current===profileId)return;
    searchSelectionHydratedProfile.current=profileId;
    const key=`mjobs-search-profile:${profileId}`;
    const stored=localStorage.getItem(key);
    const restored=stored?searchProfiles.find(search=>search.id===stored&&search.profile_id===profileId)?.id||'':'';
    if(stored&&!restored)localStorage.removeItem(key);
    const shouldApplySelection=!!restored||!initialSearchSelection.current;
    initialSearchSelection.current=false;
    if(shouldApplySelection)selectSearchProfile(restored);
  },[profileId,searchProfilesLoadedFor,searchProfiles]);
  useEffect(()=>{
    setNotificationReadError(false);
    setDesktopNotificationSnapshot(null);
    if(!notificationsEnabled||!profileId)return;
    const selected=profileId;const controller=new AbortController();
    let disposed=false;let timer:ReturnType<typeof setTimeout>|undefined;
    async function updateNotifications(){
      try {
        const response=await api<{operations:Operation[]}>(
          `/operations?profile_id=${encodeURIComponent(selected)}`,{signal:controller.signal});
        if(!disposed&&profileRef.current===selected){
          setOps(response.operations);setOpsProfileId(selected);setNotificationReadError(false);
          setDesktopNotificationSnapshot({profileId:selected,operations:response.operations});
        }
      } catch {
        if(!disposed&&profileRef.current===selected)setNotificationReadError(true);
      } finally {
        if(!disposed)timer=setTimeout(()=>void updateNotifications(),15000);
      }
    }
    void updateNotifications();
    return()=>{disposed=true;controller.abort();if(timer!==undefined)clearTimeout(timer);};
  },[notificationsEnabled,profileId]);
  useEffect(()=>{++credentialSequence.current;setProviderCredentials([]);setCredentialDrafts({openai:'',anthropic:''});setProviderCredentialFeedback({openai:null,anthropic:null});},[profileId]);
  useEffect(()=>{const sequence=++credentialSequence.current;if(!profileId||contentTab!=='AI Settings')return;const selected=profileId;void api<{credentials:ProviderCredential[]}>(`/profiles/${encodeURIComponent(selected)}/provider-credentials`).then(result=>{if(sequence===credentialSequence.current&&profileRef.current===selected)setProviderCredentials(result.credentials);}).catch(e=>{if(sequence===credentialSequence.current&&profileRef.current===selected)setError(String(e));});},[profileId,tab]);
  useEffect(()=>{setAICostPlan(null);},[selectedSearchProfileId]);
  useEffect(()=>{setAICostPolicy(defaultAICostPolicy());setAICostPlan(null);setAICostHistory([]);setAICostReady(false);setAICostLoading(!!profileId);if(!profileId)return;const selected=profileId;void api<{policy:AICostPolicy}>(`/profiles/${encodeURIComponent(selected)}/ai-cost-policy`).then(result=>{if(profileRef.current===selected){setAICostPolicy(result.policy);setAICostReady(true);}}).catch(e=>{if(profileRef.current===selected)setError(String(e));}).finally(()=>{if(profileRef.current===selected)setAICostLoading(false);});void api<{runs:AICostEvaluationResult[]}>(`/profiles/${encodeURIComponent(selected)}/ai-cost-plan/evaluations`).then(result=>{if(profileRef.current===selected)setAICostHistory(result.runs.map(run=>({...run,document_candidate_ids:[],documents_created:0,deterministic_matches_unchanged:true})));}).catch(e=>{if(profileRef.current===selected)setError(String(e));});},[profileId]);
  useEffect(() => {resetSelectedJobIds();++jobsSequence.current;++detailSequence.current;resetJobsListState();setDetail(null);setComparisonRefreshScope(null);const timer=setTimeout(()=>void loadJobs(profileId,error=>setError(String(error))),250);return()=>clearTimeout(timer);},[q,title,company,locationText,salaryMin,salaryMax,salaryPeriod,salaryPolicy,minMatchScore,experienceLevel,employmentType,skillId,educationRequirement,clearanceLevel,applicationLinkStatus,applicationPipelineStatus,applicationCapability,dateWindow,dateStart,dateEnd,atsProvider,jobSourceId,sort,remote,provider,profileId,showDismissed,showBlacklisted,selectedSearchProfileId,reviewJobsRevision]);
  useEffect(()=>{
    const sequence=++searchReceiptSequence.current;
    const selected=searchProfiles.find(search=>search.id===selectedSearchProfileId&&search.profile_id===profileId);
    if(!profileId||!selectedSearchProfileId||!selected){setSearchReceiptLookupState(null);return;}
    setSearchReceiptLookupState({profileId,searchProfileId:selected.id,lookup:{status:'loading'}});
    void searchHistoryClient.loadHistory(profileId,{limit:1,search_profile_id:selected.id}).then(response=>{
      if(sequence!==searchReceiptSequence.current||profileRef.current!==profileId||queryRef.current.searchProfileId!==selected.id)return;
      if(response.profile_id!==profileId||response.items.some(item=>item.profile_id!==profileId||item.search_profile_id!==selected.id)){
        setSearchReceiptLookupState({profileId,searchProfileId:selected.id,lookup:{status:'unavailable'}});
        return;
      }
      setSearchReceiptLookupState({profileId,searchProfileId:selected.id,lookup:{status:'ready',receipt:response.items[0]||null}});
    }).catch(()=>{
      if(sequence===searchReceiptSequence.current&&profileRef.current===profileId&&queryRef.current.searchProfileId===selected.id)
        setSearchReceiptLookupState({profileId,searchProfileId:selected.id,lookup:{status:'unavailable'}});
    });
    return()=>{if(sequence===searchReceiptSequence.current)searchReceiptSequence.current+=1;};
  },[profileId,selectedSearchProfileId,searchProfiles,searchReceiptRevision,reviewJobsRevision]);
  async function action(
    label:string,
    fn:()=>Promise<void>,
    getJobSelectionRefresh?:()=>{profileId:string;queryKey:string;selectionVersion:number;cursor:string|null;pageNumber:number}|undefined,
  ) {
    if(busy)return;setBusy(label);setError('');setNotice('');
    try {
      await fn();
      const selectionRefresh=getJobSelectionRefresh?.();
      await refresh(profileRef.current);
      const keepPage=selectionRefresh?.profileId===profileRef.current&&selectionRefresh.queryKey===JSON.stringify(queryRef.current);
      await loadJobs(profileRef.current,undefined,undefined,selectionRefresh,
        keepPage?{cursor:selectionRefresh.cursor,pageNumber:selectionRefresh.pageNumber}:undefined);
    }catch(e){setError(e instanceof Error?e.message:String(e));}finally{setBusy('');setActiveOp('');}
  }
  async function loadDocumentArchive(id=profileId, failureMessage='Could not load the document archive.') {
    if(!id)return false;
    const sequence=++documentArchiveSequence.current;
    setDocumentArchiveLoading(true);setDocumentArchiveError('');
    try {
      const library=await api<DocumentArchiveLibrary>(`/profiles/${encodeURIComponent(id)}/document-library?include_archived=true`);
      if(sequence!==documentArchiveSequence.current||profileRef.current!==id)return false;
      setDocumentArchive(archiveableDocuments(library,id));
      return true;
    } catch(e) {
      if(sequence===documentArchiveSequence.current&&profileRef.current===id)
        setDocumentArchiveError(`${failureMessage} ${e instanceof Error?e.message:String(e)}`);
      return false;
    } finally {
      if(sequence===documentArchiveSequence.current)setDocumentArchiveLoading(false);
    }
  }
  async function setDocumentArchived(document:ArchivableDocument,archived:boolean) {
    const id=document.profileId,revisionId=document.revisionId;
    if(!id||id!==profileRef.current||!revisionId||documentArchiveBusy)return;
    setDocumentArchiveBusy(true);setDocumentArchiveError('');
    try {
      let receipt:{profile_id?:string;document_id?:string;archived?:boolean};
      try {
        receipt=await api(`/profiles/${encodeURIComponent(id)}/document-library/${encodeURIComponent(revisionId)}/${archived?'archive':'restore'}`,{
          method:'POST',headers:{'Idempotency-Key':crypto.randomUUID()},
        });
      } catch(e) {
        if(profileRef.current===id)setDocumentArchiveError(`Could not confirm ${archived?'archiving':'restoring'} ${document.label}. The visible archive state was retained. ${e instanceof Error?e.message:String(e)}`);
        return;
      }
      if(receipt.profile_id!==id||receipt.document_id!==revisionId||receipt.archived!==archived) {
        if(profileRef.current===id)setDocumentArchiveError(`The server did not confirm ${archived?'archiving':'restoring'} ${document.label}. The visible archive state was retained.`);
        return;
      }
      if(profileRef.current!==id)return;
      const refreshed=await loadDocumentArchive(id,`The server confirmed ${archived?'archiving':'restoring'} ${document.label}, but the document list could not be refreshed.`);
      if(refreshed&&profileRef.current===id)setNotice(`${archived?'Archived':'Restored'} ${document.label}.`);
    } finally {
      setDocumentArchiveBusy(false);
    }
  }
  useEffect(()=>{
    ++documentArchiveSequence.current;
    setDocumentArchive([]);setDocumentArchiveError('');setDocumentArchiveLoading(false);
    if(contentTab==='Documents'&&profileId)void loadDocumentArchive(profileId);
  },[tab,profileId]);
  function editApplicationDocuments(applicationId:string) {
    const selectedProfile=profileRef.current;
    const application=apps.find(row=>row.id===applicationId);
    if(!selectedProfile||!application||application.profile_id!==selectedProfile) {
      setError('The saved application is not available for the active profile. Its immutable history can still be viewed and downloaded.');
      return;
    }
    setError('');
    const readback=showApp(applicationId,application);
    const sequence=appSequence.current;
    void readback.catch(error=>{
      if(profileRef.current===selectedProfile&&appSequence.current===sequence)
        setError(error instanceof Error?error.message:String(error));
    });
  }
  async function queue(path:string, body:unknown, onTerminal?:()=>void) {
    const result=await api<{operation_id:string;application_id?:string}>(path,{method:'POST',body:JSON.stringify(body)});
    return waitForOperation(result,onTerminal);
  }
  async function waitForOperation<T extends {operation_id:string}>(result:T,onTerminal?:()=>void) {
    setActiveOp(result.operation_id);
    const deadline=Date.now()+210000;
    while(Date.now()<deadline) {
      const operation=await api<Operation>('/operations/'+result.operation_id);
      setOps(current=>[operation,...current.filter(item=>item.id!==operation.id)]);
      if(terminal.has(operation.state)) {
        onTerminal?.();
        if(operation.state!=='COMPLETED')throw new Error(`${operation.state}: ${operation.error||'Review Activity for details'}`);
        setNotice('Completed. Your workspace has been updated.');return result;
      }
      await new Promise(resolve=>setTimeout(resolve,800));
    }
    throw new Error('This operation is still pending. Check Activity; it can recover when services return.');
  }
  async function refreshSelectedMatchData(id:string) {
    if(busy)throw new Error('Wait for the current workspace operation to finish before refreshing matches.');
    setBusy('Refreshing matches');setError('');setNotice('');
    try {
      await queue('/matches',{profile_id:id,request_id:crypto.randomUUID()});
      await refresh(id);
      await loadJobs(id);
    } catch(error) {
      setError(error instanceof Error?error.message:String(error));
      throw error;
    } finally {
      setBusy('');setActiveOp('');
    }
  }
  async function discoverCompany(selectedProfileId:string, companyName:string, companyWebsite:string) {
    const result = await api<{status:string;operation_id:string|null}>('/companies/discovery', {
      method:'POST', body:JSON.stringify({company_name:companyName,company_website:companyWebsite,
        reason:'USER_ADDED_COMPANY',request_id:crypto.randomUUID(),profile_id:selectedProfileId})
    });
    if (result.status === 'ALREADY_MONITORED') {
      setNotice('This company is already being monitored. Its saved source information is unchanged.');
      return;
    }
    if (!result.operation_id) throw new Error('Discovery could not be queued. Check Activity for details.');
    setActiveOp(result.operation_id);
    const deadline=Date.now()+210000;
    while(Date.now()<deadline) {
      const operation=await api<Operation>('/operations/'+result.operation_id);
      setOps(current=>[operation,...current.filter(item=>item.id!==operation.id)]);
      if(terminal.has(operation.state)) {
        if(operation.state!=='COMPLETED') throw new Error(`${operation.state}: ${operation.error||'Review Activity for details'}`);
        setNotice('Completed. Public company jobs and source information have been updated.');
        return;
      }
      await new Promise(resolve=>setTimeout(resolve,800));
    }
    throw new Error('This discovery is still pending. Check Activity; it can recover when services return.');
  }
  const request = () => ({profile_id:profileId,request_id:crypto.randomUUID()});
  function editManualCapture<K extends keyof ManualCaptureDraft>(key:K,value:ManualCaptureDraft[K]) {
    setManualCapture(current=>({...current,[key]:value}));
    setManualCaptureRequestId(crypto.randomUUID());
  }
  async function saveManualCapture() {
    await action('Saving captured job',async()=>{
      const sourceDetails:unknown=JSON.parse(manualCapture.source_details_json);
      if(!sourceDetails||typeof sourceDetails!=='object'||Array.isArray(sourceDetails))throw new Error('Other source fields must be a JSON object.');
      const result=await api<{job:Job;created:boolean}>('/jobs/manual',{method:'POST',body:JSON.stringify({
        request_id:manualCaptureRequestId,title:manualCapture.title,company:manualCapture.company,
        description:manualCapture.description,location:manualCapture.location.trim()||'Unknown',
        remote_type:manualCapture.remote_type,reference_url:manualCapture.reference_url.trim()||null,
        application_url:manualCapture.application_url.trim()||null,profile_id:profileId||null,
        discovery_origin:manualCapture.discovery_origin.trim()||null,source_details:sourceDetails,
      })});
      setManualCaptureOpen(false);setManualCapture(emptyManualCapture());setManualCaptureRequestId(crypto.randomUUID());
      setQ('');setRemote('');setProvider('');setSort('title');setDetail(result.job);
      if(profileId){
        try{await queue('/matches',request());await showJob(result.job.id);}
        catch{setNotice('Job saved; match refresh failed. The capture remains in your Jobs list. Use Refresh matches to retry.');return;}
      }
      setNotice(result.created?'Job captured and evaluated from approved profile facts. No job page was fetched.':'This capture was already saved and evaluated.');
    });
  }
  async function showJob(id:string) {
    const sequence=++detailSequence.current;const selected=profileRef.current;
    const listRecord=jobs.find(job=>job.id===id)||selectedJobsById[id];
    setFocusedJobListEvidence(listRecord?{jobId:id,evidence:listRecord.search_evidence}:null);
    const searchId=queryRef.current.searchProfileId;
    const isCurrent=()=>sequence===detailSequence.current&&selected===profileRef.current
      &&searchId===queryRef.current.searchProfileId;
    setDetail(null);
    setApplicationRoutePlan(null);
    const profileQuery=selected?'?profile_id='+encodeURIComponent(selected):'';
    const [result,routePlan]=await Promise.all([
      api<Job>('/jobs/'+encodeURIComponent(id)+profileQuery),
      api<JobRoutePlan>('/jobs/'+encodeURIComponent(id)+'/routes'+profileQuery).catch(()=>null),
    ]);
    if(isCurrent()) {
      setDetail(result);
      setApplicationRoutePlan(routePlan?{scope:`${selected}\u0000${id}`,plan:routePlan}:null);
      // Only explicit detail opens record a visit. This never touches saved,
      // hidden, application or search-run tracking.
      if(selected) {
        try {
          await recentlyViewedClient.record(selected,id);
          if(isCurrent())setViewsRevision(value=>value+1);
        } catch {
          if(isCurrent())setNotice('Job opened, but its visit could not be recorded. Check Recently viewed before retrying.');
        }
      }
    }
  }
  async function captureReviewedBrowserJob(payload:BrowserJobExtractionConfirmedPayload) {
    const selectedProfile=profileRef.current;
    if(!selectedProfile||payload.preview.profile_id!==selectedProfile)
      throw new Error('The active profile changed. Reopen the job and review its extracted details again.');
    let client=browserCaptureClients.current.get(selectedProfile);
    if(!client){client=createBrowserJobExtractionCaptureClient(selectedProfile);browserCaptureClients.current.set(selectedProfile,client);}
    await action('Saving reviewed browser capture',async()=>{
      if(profileRef.current!==selectedProfile)throw new Error('The active profile changed before this capture could be saved.');
      let result;
      try {
        result=await client.capture(payload,payload.manualDetails);
      } catch(error) {
        // A POST may have committed before a later readback failed. Refresh visible state,
        // then let the user retry with the same in-memory idempotency key.
        await refresh(selectedProfile).catch(()=>undefined);
        await loadJobs(selectedProfile).catch(()=>undefined);
        throw error;
      }
      if(profileRef.current!==selectedProfile)throw new Error('The active profile changed while the capture was being read back.');
      await showJob(result.job.id);
      setNotice(result.created
        ? `Reviewed capture saved as ${String(result.job.title||'job')} at ${String(result.job.company||'company')}. Job and source-candidate records were read back in this profile. No employer site was opened and no application was submitted.`
        : `This reviewed capture was already saved as ${String(result.job.title||'job')}. Job and source-candidate records were read back in this profile; no application was submitted.`);
    });
  }
  async function previewResumePageFit(jobId:string,targetPages:number) {
    if(!profileId||!jobId)return;
    setPageFitError('');
    await action('Measuring resume PDF page fit',async()=>{
      try {
        const stories=resumeStorySelection?.profileId===profileId
          &&resumeStorySelection.jobId===jobId
          &&resumeStorySelection.profileVersion===editor.version
          ?resumeStorySelection
          :null;
        const result=await api<ResumePageFitPreview>(`/profiles/${encodeURIComponent(profileId)}/jobs/${encodeURIComponent(jobId)}/resume-page-fit-previews`,{
          method:'POST',body:JSON.stringify({target_pdf_pages:targetPages,
            ...(stories?.storyIds.length?{resume_story_ids:stories.storyIds,expected_profile_version:stories.profileVersion,expected_job_fingerprint:stories.jobFingerprint}:{})}),
        });
        if(result.profile_id!==profileId||result.job_id!==jobId)throw new Error('The page-fit preview belongs to a different profile or job.');
        setPageFitPreview(result);setPageFitGenerated(null);
      } catch(failure) {
        setPageFitError(failure instanceof Error?failure.message:String(failure));
        throw failure;
      }
    });
  }
  async function generateReviewedPageFit(jobId:string,previewId:string) {
    if(!profileId||!jobId)return;
    setPageFitError('');
    await action('Generating reviewed resume PDF',async()=>{
      try {
        const result=await api<ResumePageFitGenerated>(`/profiles/${encodeURIComponent(profileId)}/jobs/${encodeURIComponent(jobId)}/resume-page-fit-previews/${encodeURIComponent(previewId)}/generate`,{
          method:'POST',body:JSON.stringify({reviewed:true}),
        });
        if(result.profile_id!==profileId||result.job_id!==jobId||result.preview_id!==previewId||result.submit!==false||result.status!=='PREPARED') {
          throw new Error('The API did not confirm a prepared resume without submitting an application.');
        }
        setPageFitGenerated(result);setPageFitPreview(null);
        await showApp(result.application_id);
      } catch(failure) {
        setPageFitError(failure instanceof Error?failure.message:String(failure));
        throw failure;
      }
    });
  }
  function toggleSelectedJob(id:string, selected:boolean) {
    ++selectedJobIdsVersion.current;
    const record=jobs.find(job=>job.id===id);
    setSelectedJobIds(current=>selected?(current.includes(id)?current:[...current,id]):current.filter(value=>value!==id));
    setSelectedJobsById(current=>{
      if(!selected){const next={...current};delete next[id];return next;}
      return record?{...current,[id]:{id:record.id,title:record.title,company:record.company,
        ...(record.search_evidence?{search_evidence:record.search_evidence}:{})}}:current;
    });
  }
  function resetSelectedJobIds() {
    ++selectedJobIdsVersion.current;
    setSelectedJobIds([]);setSelectedJobsById({});
  }
  function toggleSelectedApplication(id:string, selected:boolean) {
    setSelectedApplicationIds(current=>selected?(current.includes(id)?current:[...current,id]):current.filter(value=>value!==id));
  }
  async function performBulkAction(
    label:string,
    ids:readonly string[],
    selection:'jobs'|'applications',
    perform:(id:string, selectedProfile:string)=>Promise<void>,
  ) {
    const selectedProfile=profileId;
    if(!selectedProfile||!ids.length)return;
    const selectedQueryKey=JSON.stringify(queryRef.current);
    const selectionVersion=selectedJobIdsVersion.current;
    let jobSelectionRefresh:{profileId:string;queryKey:string;selectionVersion:number;cursor:string|null;pageNumber:number}|undefined;
    await action(label,async()=>{
      const outcomes=await runBulkAction(ids,async id=>{
        if(profileRef.current!==selectedProfile)throw new Error('The active profile changed before this item was processed.');
        await perform(id,selectedProfile);
      });
      if(profileRef.current!==selectedProfile)return;
      const succeededIds=new Set(outcomes.filter(outcome=>outcome.ok).map(outcome=>outcome.id));
      const succeeded=succeededIds.size;
      const failures=outcomes.filter((outcome):outcome is Extract<BulkActionOutcome,{ok:false}>=>!outcome.ok);
      if(selection==='jobs'&&failures.length&&selectedJobIdsVersion.current===selectionVersion&&
        JSON.stringify(queryRef.current)===selectedQueryKey){
        jobSelectionRefresh={profileId:selectedProfile,queryKey:selectedQueryKey,selectionVersion,
          cursor:jobsPageCursors.current[jobsPageNumberRef.current-1]??null,
          pageNumber:jobsPageNumberRef.current};
      }
      setNotice(`${succeeded} of ${outcomes.length} selected ${selection} completed ${label.toLowerCase()}.`);
      setError(failures.length?`${failures.length} item${failures.length===1?'':'s'} could not be completed: ${failures.slice(0,5).map(outcome=>`${outcome.id}: ${outcome.error}`).join('; ')}${failures.length>5?'; additional failures are not shown':''}`:'');
      if(selection==='jobs'){
        setSelectedJobIds(current=>current.filter(id=>!succeededIds.has(id)));
        setSelectedJobsById(current=>Object.fromEntries(Object.entries(current).filter(([id])=>!succeededIds.has(id))));
      }
      else {
        setSelectedApplicationIds(current=>current.filter(id=>!succeededIds.has(id)));
        if(!failures.length)setBulkApplicationStatus('');
      }
    },()=>jobSelectionRefresh);
  }
  function setBulkJobDisposition(ids:string[], disposition:JobTracking['disposition']) {
    void performBulkAction(`Setting ${disposition.toLowerCase()} status`,ids,'jobs',async(jobId,selectedProfile)=>{
      await api<JobTracking>(`/profiles/${encodeURIComponent(selectedProfile)}/jobs/${encodeURIComponent(jobId)}/tracking/disposition`,{
        method:'PUT',body:JSON.stringify({disposition,request_id:crypto.randomUUID()}),
      });
    });
  }
  function bulkQueueApplications(ids:string[]) {
    void performBulkAction('Queueing application preparation',ids,'jobs',async(jobId,selectedProfile)=>{
      if(!selectedProfile)throw new Error('Select a profile before queueing applications.');
      const job=await api<Job>(
        '/jobs/'+encodeURIComponent(jobId)+'?profile_id='+encodeURIComponent(selectedProfile));
      if(profileRef.current!==selectedProfile)throw new Error('The active profile changed before this job could be queued.');
      if(apps.some(application=>application.profile_id===profileId&&application.job_id===jobId))
        throw new Error('An application already exists for this job. Select it in Applications to regenerate documents.');
      let alignmentOverride: {profileId:string;jobId:string;profileVersion:string;jobFingerprint:string}|undefined;
      if(tailorResume){
        const currentProfile=await api<Profile>(`/profiles/${encodeURIComponent(selectedProfile)}`);
        if(profileRef.current!==selectedProfile)throw new Error('The active profile changed while reading approved facts.');
        const preview=await api<{profile_id:string;profile_version:string;job_id:string;job_fingerprint:string;read_only:boolean}>(
          `/profiles/${encodeURIComponent(selectedProfile)}/jobs/${encodeURIComponent(jobId)}/resume-alignment-preview`,{
            method:'POST',body:JSON.stringify({expected_profile_version:currentProfile.version,
              expected_job_fingerprint:job.alignment_fingerprint,selected_fact_ids:null}),
          });
        if(preview.read_only!==true||preview.profile_id!==selectedProfile
          ||preview.profile_version!==currentProfile.version||preview.job_id!==jobId
          ||preview.job_fingerprint!==job.alignment_fingerprint)
          throw new Error('The resume alignment preview did not match the selected profile and job. Reload them and retry.');
        alignmentOverride={profileId:selectedProfile,jobId,profileVersion:preview.profile_version,
          jobFingerprint:preview.job_fingerprint};
      }
      await prepareJobRoute(job,'DEFAULT',undefined,false,alignmentOverride);
    });
  }
  function bulkGenerateDocuments(ids:string[]) {
    void performBulkAction('Regenerating documents',ids,'applications',async(applicationId,selectedProfile)=>{
      const selected=apps.find(row=>row.id===applicationId&&row.profile_id===selectedProfile);
      if(!selected)throw new Error('This application is no longer available for the active profile.');
      if(!['PREPARED','DRY_RUN_COMPLETE','REVIEW_REQUIRED'].includes(selected.state))
        throw new Error('Documents can be regenerated only for prepared or review-required applications.');
      const currentProfile=await api<Profile>(`/profiles/${encodeURIComponent(selectedProfile)}`);
      if(profileRef.current!==selectedProfile)throw new Error('The active profile changed while reading its current version.');
      const refreshed=await api<Application>(`/profiles/${encodeURIComponent(selectedProfile)}/applications/${encodeURIComponent(applicationId)}/reprepare`,{
        method:'POST',body:JSON.stringify({
          expected_document_version:selected.document_version,
          expected_application_profile_version:selected.profile_version,
          expected_profile_version:currentProfile.version,
          expected_state:selected.state,
        }),
      });
      if(refreshed.id!==applicationId||refreshed.profile_id!==selectedProfile||refreshed.profile_version!==currentProfile.version)
        throw new Error('The server did not confirm regenerated documents for the active profile version.');
    });
  }
  function bulkChangeApplicationStatus(ids:string[], status:Exclude<BulkApplicationStatus,''>) {
    const value=status==='__CLEAR__'?null:status;
    void performBulkAction('Changing reported application status',ids,'applications',async(applicationId,selectedProfile)=>{
      const selected=apps.find(row=>row.id===applicationId&&row.profile_id===selectedProfile);
      if(!selected)throw new Error('This application is no longer available for the active profile.');
      if((selected.pipeline_status||null)===value)return;
      await api<ApplicationTracking>(`/profiles/${encodeURIComponent(selectedProfile)}/applications/${encodeURIComponent(applicationId)}/tracking/status`,{
        method:'PUT',body:JSON.stringify({status:value,request_id:crypto.randomUUID()}),
      });
    });
  }
  async function updateJobDisposition(disposition:JobTracking['disposition']) {
    if(!profileId||!detail)throw new Error('Select a profile and job before updating tracking.');
    await action('Saving job status',async()=>{
      const key=`${profileId}:${detail.id}:${disposition}`;
      const requestId=jobDispositionRequestIds.current.get(key)||crypto.randomUUID();
      jobDispositionRequestIds.current.set(key,requestId);
      const result=await api<JobTracking>(`/profiles/${encodeURIComponent(profileId)}/jobs/${encodeURIComponent(detail.id)}/tracking/disposition`,{method:'PUT',body:JSON.stringify({disposition,request_id:requestId})});
      jobDispositionRequestIds.current.delete(key);
      setDetail(current=>current?.id===detail.id?{...current,tracking:result}:current);
    });
  }
  async function addJobNote() {
    if(!profileId||!detail)throw new Error('Select a profile and job before adding a note.');
    const text=jobNoteDraft;
    await action('Saving job note',async()=>{
      const result=await api<JobTracking>(`/profiles/${encodeURIComponent(profileId)}/jobs/${encodeURIComponent(detail.id)}/tracking/notes`,{method:'POST',body:JSON.stringify({text,request_id:jobNoteRequestId})});
      setDetail(current=>current?.id===detail.id?{...current,tracking:result}:current);setJobNoteDraft('');setJobNoteRequestId(crypto.randomUUID());
    });
  }
  async function showApp(id:string,summary?:Pick<Application,'id'|'profile_id'|'title'|'company'>,navigate=true) {
    const sequence=++appSequence.current;const trackingSequence=++applicationTrackingSequence.current;const selected=profileRef.current;
    if(!selected)return;
    // A new readback invalidates advisory matches, even when the same application returns.
    setAnswerDrafts(rows=>rows.map(row=>({...row,matchRequestId:undefined,matchResponse:null,
      matchLoading:false,matchError:'',matchRetryable:false})));
    // Explicit selection wins over a still-pending restored selection.
    if(navigate)applicationRestoreProfile.current=selected;
    const readback={sequence,profileId:selected,applicationId:id};
    setRequestedApplicationReadback(readback);
    setApplicationLoading({sequence,profileId:selected,id});
    try {
    const listSummary=summary||apps.find(row=>row.id===id);
    const [application,documents,answerBank,tracking]=await Promise.all([api<Application>('/profiles/'+encodeURIComponent(selected)+'/applications/'+encodeURIComponent(id)),api<{documents:Doc[]}>('/profiles/'+encodeURIComponent(selected)+'/applications/'+encodeURIComponent(id)+'/documents'),api<{answers:Answer[]}>('/profiles/'+encodeURIComponent(selected)+'/applications/'+encodeURIComponent(id)+'/answers'),api<ApplicationTracking>('/profiles/'+encodeURIComponent(selected)+'/applications/'+encodeURIComponent(id)+'/tracking')]);
    if(sequence!==appSequence.current||selected!==profileRef.current||application.profile_id!==selected||application.id!==id)return;
    const answerExport=documents.documents.filter(document=>document.kind==='application-answer-export').sort((left,right)=>right.version-left.version)[0];
    let answerText:string|null=null;
    if(answerExport?.files.txt){try{answerText=await requestWithDeadline(`/profiles/${encodeURIComponent(selected)}/documents/${encodeURIComponent(answerExport.id)}/txt`,{},async response=>response.ok?await response.text():null);}catch{answerText=null;}}
    if(sequence!==appSequence.current||selected!==profileRef.current)return;
    localStorage.setItem(`mjobs-selected-application:${selected}`,id);applicationRestoreProfile.current=selected;
    const sameEditScope=selectedAppRef.current?.id===id&&selectedAppRef.current?.profile_id===selected;
    const previousStatus=applicationTrackingRef.current?.status||'';
    setSelectedApp({...listSummary,...application,title:application.title||listSummary?.title||'',company:application.company||listSummary?.company||'',answer_bank:answerBank.answers});
    // Readback refreshes saved data, but must not erase newer local edits.
    // A pristine status follows the server; a user-selected stage stays local.
    if(trackingSequence===applicationTrackingSequence.current){
      setApplicationTracking(tracking);
      setSuccessfulApplicationReadback(readback);
      setApplicationStatusDraft(current=>!sameEditScope||current===previousStatus?tracking.status||'':current);
    }
    if(!sameEditScope){setApplicationNoteDraft('');setApplicationNoteRequestId(crypto.randomUUID());setAnswerDrafts([]);}
    setDocs(documents.documents);setAnswerExportText(answerExport?{documentId:answerExport.id,text:answerText}:null);if(navigate)setTab('Applications');
    } finally {
      setApplicationLoading(current=>current?.sequence===sequence?null:current);
    }
  }
  async function openManualMockSignIn(applicationId:string) {
    if(operationMode!=='FIXTURE'||!profileId)throw new Error('MOCK sign-in is available only in the active fixture workspace.');
    const selectedProfile=profileId;
    const sequence=appSequence.current;
    await action('Opening MOCK sign-in',async()=>{
      const selected=selectedAppRef.current?.id===applicationId?selectedAppRef.current:null;
      const intervention=selected?.state==='USER_INTERVENTION_REQUIRED';
      const latestAttempt=selected?.attempts?.at(-1);
      if(intervention&&!latestAttempt?.id)throw new Error('The stopped attempt is unavailable. Reload the application before opening the challenge.');
      const result=await api<{status:'MANUAL_AUTH_WINDOW_CLOSED'|'MANUAL_INTERVENTION_WINDOW_CLOSED';application_id:string;attempt_id:string}>(
        `/profiles/${encodeURIComponent(selectedProfile)}/applications/${encodeURIComponent(applicationId)}/manual-auth`,
        intervention?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({expected_attempt_id:latestAttempt!.id})}:{method:'POST'});
      const expectedStatus=intervention?'MANUAL_INTERVENTION_WINDOW_CLOSED':'MANUAL_AUTH_WINDOW_CLOSED';
      if(result.application_id!==applicationId||result.status!==expectedStatus||(intervention&&result.attempt_id!==latestAttempt!.id))throw new Error('The saved application changed before the manual window completed.');
      if(profileRef.current===selectedProfile&&sequence===appSequence.current) {
        await showApp(applicationId);
        setNotice(intervention?'The challenge window closed. The original stopped attempt remains in history. Choose the separate fresh dry run to check whether the fixture challenge has cleared.':'The MOCK sign-in window closed. The application remains AUTH_REQUIRED; rerun it separately after signing in.');
      }
    });
  }
  async function recoverManualMockBrowser(applicationId:string,operationId:string) {
    if(operationMode!=='FIXTURE'||!profileId)throw new Error('Browser recovery is available only in the active fixture workspace.');
    const selectedProfile=profileId;
    const sequence=appSequence.current;
    await action('Recovering closed browser',async()=>{
      await api(`/profiles/${encodeURIComponent(selectedProfile)}/applications/${encodeURIComponent(applicationId)}/manual-auth/${encodeURIComponent(operationId)}/recover`,{method:'POST'});
      if(profileRef.current===selectedProfile&&sequence===appSequence.current){
        await showApp(applicationId,undefined,false);
        setNotice('Closed browser capacity recovered. Sign-in and application rerun remain separate actions.');
      }
    });
  }
  async function rerunAfterManualMockSignIn(applicationId:string) {
    if(operationMode!=='FIXTURE'||!profileId)throw new Error('MOCK rerun is available only in the active fixture workspace.');
    const selectedProfile=profileId;
    const sequence=appSequence.current;
    await action('Rerunning MOCK application',async()=>{
      const result=selectedAppRef.current?.id===applicationId&&selectedAppRef.current.state==='USER_INTERVENTION_REQUIRED'
        ?await resumeMockAfterIntervention({profileId:selectedProfile,applicationId},localStorage)
        :await resumeMockDryRun({profileId:selectedProfile,applicationId},localStorage);
      await waitForOperation(result);
      if(profileRef.current===selectedProfile&&sequence===appSequence.current)await showApp(applicationId);
    });
  }
  async function updateApplicationStatus() {
    const status=applicationStatusDraft||null;
    const previousStatus=applicationTrackingRef.current?.status||null;
    if(!selectedApp||!profileId||status===previousStatus)throw new Error('Choose a different manual application stage.');
    const applicationId=selectedApp.id;const selectedProfile=profileId;
    await action('Saving reported application status',async()=>{
      ++applicationTrackingSequence.current;
      const key=`${selectedProfile}:${applicationId}:${status??'CLEAR'}`;
      const requestId=applicationStatusRequestIds.current.get(key)||crypto.randomUUID();applicationStatusRequestIds.current.set(key,requestId);
      await api<ApplicationTracking>(`/profiles/${encodeURIComponent(selectedProfile)}/applications/${encodeURIComponent(applicationId)}/tracking/status`,{method:'PUT',body:JSON.stringify({status,request_id:requestId})});
      if(profileRef.current!==selectedProfile||selectedAppRef.current?.profile_id!==selectedProfile||selectedAppRef.current?.id!==applicationId)return;
      // A same-application selection read may have started before the write and
      // can finish with an older tracking projection. Re-read after the commit,
      // then apply only while the same application remains selected.
      const trackingSequence=++applicationTrackingSequence.current;
      const tracking=await api<ApplicationTracking>(`/profiles/${encodeURIComponent(selectedProfile)}/applications/${encodeURIComponent(applicationId)}/tracking`);
      if(trackingSequence!==applicationTrackingSequence.current||profileRef.current!==selectedProfile||selectedAppRef.current?.profile_id!==selectedProfile||selectedAppRef.current?.id!==applicationId)return;
      applicationStatusRequestIds.current.delete(key);
      const prefix=`${selectedProfile}:${applicationId}:`;
      for(const pendingKey of applicationStatusRequestIds.current.keys())if(pendingKey.startsWith(prefix))applicationStatusRequestIds.current.delete(pendingKey);
      setApps(rows=>rows.map(row=>row.id===applicationId?{...row,pipeline_status:tracking.status,pipeline_attribution:tracking.attribution}:row));
      setApplicationTracking(tracking);
      setApplicationStatusDraft(current=>(current||null)===previousStatus?tracking.status||'':current);
    });
  }
  async function addApplicationNote() {
    if(!selectedApp||!profileId)throw new Error('Select an application and profile before adding a note.');
    const text=applicationNoteDraft;const requestId=applicationNoteRequestId;const applicationId=selectedApp.id;const selectedProfile=profileId;const selectionSequence=appSequence.current;
    await action('Saving application note',async()=>{
      const result=await api<ApplicationTracking>(`/profiles/${encodeURIComponent(selectedProfile)}/applications/${encodeURIComponent(applicationId)}/tracking/notes`,{method:'POST',body:JSON.stringify({text,request_id:requestId})});
      if(selectionSequence!==appSequence.current)return;
      setApplicationTracking(result);setApplicationNoteDraft('');setApplicationNoteRequestId(crypto.randomUUID());
    });
  }
  async function recordExternalApplication() {
    if(!profileId)throw new Error('Select a profile before recording an application.');
    const appliedAt=new Date(externalAppliedAt);
    if(Number.isNaN(appliedAt.getTime()))throw new Error('Enter a valid application date and time.');
    const selectedProfile=profileId;
    const result=await api<{application_id:string;created:boolean}>('/applications/external',{method:'POST',body:JSON.stringify({
      profile_id:selectedProfile,request_id:externalCaptureRequestId.current,
      company:externalCompany,title:externalTitle,source:externalSource,
      applied_at:appliedAt.toISOString(),application_url:externalUrl||null,
      source_url:externalSourceUrl.trim()||null,discovery_origin:externalOrigin.trim()||null,
      job_description:externalDescription||null,
    })});
    if(selectedProfile!==profileRef.current)return;
    await refresh(selectedProfile);
    await showApp(result.application_id);
    externalCaptureRequestId.current=crypto.randomUUID();
    setExternalCompany('');setExternalTitle('');setExternalUrl('');setExternalSourceUrl('');setExternalOrigin('');setExternalDescription('');
    setExternalAppliedAt(localDateTimeInput());
    setNotice(result.created?'External application report recorded. This is your report, not confirmation from the employer.':'This external application report was already recorded.');
  }
  async function reportSourceCandidate() {
    if(!profileId)throw new Error('Select a profile before recording a source URL.');
    if(!sourceReportUrl.trim())throw new Error('Enter the source or application URL you want to catalogue.');
    const selectedProfile=profileId;
    const sourceUrl=sourceReportUrl.trim();
    const origin=sourceReportOrigin.trim();
    const pending=sourceReportRequest.current;
    const requestId=pending&&pending.profileId===selectedProfile&&pending.sourceUrl===sourceUrl&&pending.origin===origin
      ?pending.requestId:crypto.randomUUID();
    sourceReportRequest.current={profileId:selectedProfile,sourceUrl,origin,requestId};
    await action('Recording source URL',async()=>{
      const result=await api<{created:boolean}>('/source-candidates',{method:'POST',body:JSON.stringify({
        profile_id:selectedProfile,request_id:requestId,
        application_url:null,discovery_origin:origin||null,
        source_url:sourceUrl,observed_hops:[],
      })});
      if(selectedProfile!==profileRef.current)return;
      await refresh(selectedProfile);
      if(sourceReportRequest.current?.requestId===requestId)sourceReportRequest.current=null;
      setSourceReportUrl('');setSourceReportOrigin('');
      setNotice(result.created?'Source URL recorded for review. No site was opened and collection remains disabled.':'Source URL report already exists. No site was opened.');
    });
  }
  function switchProfile(id:string) {
    setJobsCollectionReceipt(null);
    if(id===profileId)return;
    setHistoryReopen(null);
    initialSearchSelection.current=false;
    profileRef.current=id;sourceReportRequest.current=null;
    setShowDismissed(false);setShowBlacklisted(false);
    ++automationCountsSequence.current;setAutomationCounts(null);
    ++companySourcesSequence.current;++jobsSequence.current;++detailSequence.current;
    ++appSequence.current;++editorSequence.current;
    setApplicationLoading(null);setCompanyRequestsLoading(false);
    profileBaselineRef.current=null;
    pendingApplicationRestore.current=null;
    setDetail(null);resetJobsListState();setJobNoteDraft('');setJobNoteRequestId(crypto.randomUUID());setAIDocumentPreparation(null);setAIDocumentReviewConsent({});setSourceCandidates([]);setSourceReportUrl('');setSourceReportOrigin('');
    jobDispositionRequestIds.current.clear();applicationStatusRequestIds.current.clear();setSelectedApp(null);setRequestedApplicationReadback(null);setSuccessfulApplicationReadback(null);setAnswerExportText(null);applicationRestoreProfile.current='';setApplicationTracking(null);setApplicationStatusDraft('');setApplicationNoteDraft('');setApplicationNoteRequestId(crypto.randomUUID());externalCaptureRequestId.current=crypto.randomUUID();setExternalCompany('');setExternalTitle('');setExternalUrl('');setExternalSourceUrl('');setExternalOrigin('');setExternalDescription('');setExternalAppliedAt(localDateTimeInput());setAnswerDrafts([]);
    setApps([]);setDocs([]);setResumes([]);setOps([]);resetCompanySourcesPagination();
    setDiscoveryRequests([]);setSearchProfiles([]);clearSearchScheduleDrafts();setActiveOp('');
    setSearchName('');setSearchTitles('');setSearchRemote('ANY');setSearchEmployment('FULL_TIME');setSearchSource('all');setSearchOptionalSkills([]);setSearchRemoteResidenceState('');setSearchStates('');setSearchCities('');setSearchWorkArrangements([]);setEditingSearchId('');
    setCampaignOverride(null);
    setEditor(newProfile());setError('');setNotice('');setProfileId(id);
  }
  async function prepareJobRoute(job:Job, routeMode:JobApplicationRouteMode='DEFAULT', routeId?:string, selectApplication=true,
    alignmentOverride?:{profileId:string;jobId:string;profileVersion:string;jobFingerprint:string}) {
    const activeResumeSelection=alignmentOverride?null:resumeSelection;
    const activeAlignmentPreview=alignmentOverride||resumeAlignmentPreview;
    const activeProfileVersion=alignmentOverride?.profileVersion||editor.version;
    if(editor.preferences?.application_route_preference==='USER_CHOICE'&&(routeMode!=='THIS_ROUTE'||!routeId))
      throw new Error('Choose the application route for this job before preparing documents.');
    if(tailorResume&&activeResumeSelection&&(!activeResumeSelection.version||!activeResumeSelection.ids.length||activeResumeSelection.profileId!==profileId||activeResumeSelection.jobId!==job.id))throw new Error('Reload approved facts and select at least one fact for this resume.');
    if(tailorResume&&(!activeAlignmentPreview||activeAlignmentPreview.profileId!==profileId||activeAlignmentPreview.jobId!==job.id||activeAlignmentPreview.profileVersion!==activeProfileVersion||activeAlignmentPreview.jobFingerprint!==job.alignment_fingerprint||(activeResumeSelection&&activeAlignmentPreview.profileVersion!==activeResumeSelection.version)))throw new Error('Preview resume keyword alignment for the current saved job and profile before preparing documents.');
    if(tailorResume&&activeResumeSelection&&(!activeResumeSelection.version||!activeResumeSelection.ids.length))throw new Error('Reload approved facts and select at least one fact for this resume.');
    if(tailorResume&&activeResumeSelection?.rewrites.some(item=>!item.reviewed))throw new Error('Review each rewritten resume fact before preparing documents.');
    const confirmedRoleLens = roleLensSelection?.profileId===profileId&&roleLensSelection.jobId===job.id
      ? roleLensSelection
      : null;
    const selectedStoryIds = coverLetterStorySelection?.profileId===profileId
      &&coverLetterStorySelection.jobId===job.id
      &&coverLetterStorySelection.profileVersion===editor.version
      &&coverLetterStorySelection.jobFingerprint===job.alignment_fingerprint
      ? coverLetterStorySelection.storyIds
      : [];
    const selectedResumeStoryIds = resumeStorySelection?.profileId===profileId
      &&resumeStorySelection.jobId===job.id
      &&resumeStorySelection.profileVersion===editor.version
      &&resumeStorySelection.jobFingerprint===job.alignment_fingerprint
      ? resumeStorySelection.storyIds
      : [];
    if(coverLetterStorySelection?.storyIds.length&&!selectedStoryIds.length)throw new Error('Profile or job details changed. Reload and review the selected career stories before preparing documents.');
    if(resumeStorySelection?.storyIds.length&&!selectedResumeStoryIds.length)throw new Error('Profile or job details changed. Reload and review the selected resume stories before preparing documents.');
    if(selectedStoryIds.length&&(!editor.version||!job.alignment_fingerprint))throw new Error('Reload the profile and saved job before preparing with selected career stories.');
    if(selectedResumeStoryIds.length&&(!editor.version||!job.alignment_fingerprint))throw new Error('Reload the profile and saved job before preparing with selected resume stories.');
    const op=await queue('/applications',{profile_id:profileId,job_id:job.id,request_id:crypto.randomUUID(),route_mode:routeMode,tailor_resume:tailorResume,include_resume_contact:includeResumeContact,
      cover_letter_length:coverLetterLength,cover_letter_style:coverLetterStyle,
      ...(confirmedRoleLens?{role_lens_id:confirmedRoleLens.id,expected_role_lens_version:confirmedRoleLens.version}:{}),
      ...(tailorResume&&activeAlignmentPreview?{expected_profile_version:activeResumeSelection?.version||activeAlignmentPreview.profileVersion,expected_job_fingerprint:activeAlignmentPreview.jobFingerprint}:{}),
      ...(tailorResume&&activeResumeSelection?{tailor_fact_ids:activeResumeSelection.ids}:{}),
      ...(tailorResume&&activeResumeSelection?.rewrites.length?{tailor_fact_rewrites:activeResumeSelection.rewrites}:{}),...(routeId?{route_id:routeId}:{}),
      ...(selectedStoryIds.length?{cover_letter_story_ids:selectedStoryIds,expected_profile_version:editor.version,expected_job_fingerprint:job.alignment_fingerprint}:{}),
      ...(selectedResumeStoryIds.length?{resume_story_ids:selectedResumeStoryIds,expected_profile_version:editor.version,expected_job_fingerprint:job.alignment_fingerprint}:{}),
      ...(aiDocumentPreparation?.jobId===job.id?{ai_evaluation_run_id:aiDocumentPreparation.runId}:{})});
    if(op.application_id&&selectApplication)await showApp(op.application_id);
    if(aiDocumentPreparation?.jobId===job.id)setAIDocumentPreparation(null);
  }
  async function collectLocalFixtureJobs() {
    if(operationMode!=='FIXTURE'||!profileId)throw new Error('Select a saved profile in fixture mode first.');
    if(isJobsFilterSnapshot(activeSavedSearch))return;
    const activeProfile=profileId;
    await queue('/discovery',{profile_id:activeProfile,request_id:crypto.randomUUID(),...(selectedSearchProfileId?{search_profile_id:selectedSearchProfileId}:{})});
    await refresh(activeProfile);await loadJobs(activeProfile);setTab('Jobs');
    setNotice('Local fixture jobs collected for your saved profile. No employer was contacted.');
  }
  async function demo() {
    const navigation=navigationSequence.current;
    const id='demo-'+crypto.randomUUID();
    const profile:Profile={id,name:'Fictional Test Applicant',email:'fixture@example.invalid',facts:[{id:'python',kind:'skill',text:'Python',source:'Fictional test fixture',verified:true,user_approved:true,confidence:100},{id:'sql',kind:'skill',text:'SQL',source:'Fictional test fixture',verified:true,user_approved:true,confidence:100}],answers:[{id:'country',text:'United States',source:'Fictional test fixture',verified:true,user_approved:true,confidence:100},{id:'remote',text:'yes',source:'Fictional test fixture',verified:true,user_approved:true,confidence:100},{id:'fixture_question',text:'Controlled fictional test application.',source:'Fictional test fixture',verified:true,user_approved:true,confidence:100}]};
    await api('/profiles',{method:'PUT',body:JSON.stringify(profile)});switchProfile(id);setEditor({...profile,id:''});
    await queue('/discovery',{profile_id:id,request_id:crypto.randomUUID()});await refresh(id);await loadJobs(id);
    if(profileRef.current!==id)return;
    if(navigation===navigationSequence.current)setTab('Jobs');
    setNotice('Fictional demo loaded. Mock applications stay inside this local test system.');
  }
  function editFact(index:number,change:Partial<Fact>) {setEditor(current=>({...current,facts:current.facts.map((fact,i)=>i===index?updateReviewedFact(fact,change):fact)}));}
  function editAnswer(index:number,change:Partial<Answer>) {setEditor(current=>({...current,answers:current.answers.map((answer,i)=>i===index?({...answer,...change,...(('question'in change||'text'in change||'source'in change||'confidence'in change)?{verified:false,user_approved:false}:{})}):answer)}));}
  function needsMatchRefresh(clean:{facts:Fact[];preferences:Partial<Preferences>}) {
    const baseline=profileBaselineRef.current;
    if(!baseline)return true;
    const factProjection=(rows:Fact[])=>rows.map(f=>({id:f.fact_id||f.id,kind:f.kind||'skill',text:f.text,source:f.source,confidence:f.confidence,verified:f.verified,user_approved:f.user_approved}));
    const stable=(value:object)=>JSON.stringify(Object.fromEntries(Object.entries(value).sort(([a],[b])=>a.localeCompare(b))));
    const nonMatchingPreferences = new Set([
      'avoid_terms', 'sensitive_answer_policies', 'company_discovery',
      'application_route_preference', 'form_preparation_enabled',
    ]);
    const matchingPreferences=(preferences:Partial<Preferences>)=>Object.fromEntries(
      Object.entries(preferences).filter(([key])=>!nonMatchingPreferences.has(key)));
    return JSON.stringify(factProjection(clean.facts))!==JSON.stringify(factProjection(baseline.facts))||stable(matchingPreferences(clean.preferences))!==stable(matchingPreferences(baseline.preferences||{}));
  }
  async function findApplicationAnswerMatches(index:number) {
    const draft=answerDraftsRef.current[index];
    const application=selectedAppRef.current;
    const selectedProfile=profileRef.current;
    if(!draft||!application||!selectedProfile||!draft.question.trim()||isSensitiveAnswerQuestion(draft.question)||
      !hasCurrentApplicationReadback(selectedProfile,application.id))return;
    if(answerConfidencePolicyProfileId!==selectedProfile){
      setAnswerDrafts(rows=>rows.map((row,rowIndex)=>rowIndex===index?{...row,matchError:'Load the active profile answer thresholds before looking up reusable answers.',matchRetryable:false}:row));
      return;
    }
    const requestScope={profileId:selectedProfile,applicationId:application.id,question:draft.question};
    const requestId=crypto.randomUUID();
    // Readback identity changes on application refresh; ordinary tab navigation
    // keeps the same context and must still let a pending lookup settle.
    const requestReadback=requestedApplicationReadbackRef.current;
    const isCurrentApplication=()=>requestedApplicationReadbackRef.current===requestReadback&&
      profileRef.current===selectedProfile&&selectedAppRef.current?.id===application.id&&
      hasCurrentApplicationReadback(selectedProfile,application.id);
    // An edit, removal or newer request retires this row identity. Comparing the
    // question alone would accept an older response after an A -> B -> A edit.
    const updateRequest=(change:Partial<AnswerDraft>)=>{
      if(!isCurrentApplication())return;
      setAnswerDrafts(rows=>!isCurrentApplication()?rows:rows.map(row=>
        row.matchRequestId===requestId?{...row,...change}:row));
    };
    setAnswerDrafts(rows=>rows.map((row,rowIndex)=>rowIndex===index&&row.question===draft.question?
      {...row,matchRequestId:requestId,matchResponse:null,matchLoading:true,matchError:'',matchRetryable:false}:row));
    const getActiveScope=()=>({
      profileId:profileRef.current,
      applicationId:selectedAppRef.current?.id||'',
      question:answerDraftsRef.current[index]?.question||'',
    });
    try {
      const response=await matchApplicationAnswers(requestScope,getActiveScope);
      updateRequest({matchResponse:response});
    } catch (failure) {
      updateRequest({matchResponse:null,matchError:failure instanceof Error?failure.message:'Could not load saved answer matches.',
        matchRetryable:isRetryableAnswerMatchError(failure)});
    } finally {
      updateRequest({matchLoading:false});
    }
  }
  function applyApplicationAnswerSuggestion(index:number,suggestion:ApplicationAnswerSuggestionDraft) {
    const draft=answerDraftsRef.current[index];
    if(!draft||!hasCurrentApplicationReadback(suggestion.profile_id,suggestion.application_id)||
      profileRef.current!==suggestion.profile_id||selectedAppRef.current?.id!==suggestion.application_id||
      draft.question!==suggestion.question||isSensitiveAnswerQuestion(draft.question)||!suggestion.verified||!suggestion.user_approved||
      suggestion.confidence<answerConfidencePolicy.minimum_saved_answer_confidence||
      suggestion.score<answerConfidencePolicy.minimum_question_match_confidence)return;
    setAnswerDrafts(rows=>rows.map((row,rowIndex)=>rowIndex===index&&row.question===suggestion.question?{
      ...row,text:suggestion.text,answer_id:suggestion.answer_id,savedReadback:undefined,reviewed:false,bankConsent:false,bankConfidence:undefined,
    }:row));
  }
  async function exportAnswers() {
    if(!selectedApp||!profileId)throw new Error('Select an application and profile before exporting answers');
    const items=answerDrafts.map(({question,text,answer_id,reviewed})=>({question,text,...(answer_id?{answer_id}:{}),reviewed}));
    const citations=answerDrafts.flatMap((draft,item_index)=>draft.storyCitation? [{
      item_index,story_id:draft.storyCitation.story_id,revision:draft.storyCitation.revision,
      fact_provenance:draft.storyCitation.fact_provenance,
    }]:[]);
    const result=await api<{document_id:string;story_citation_count:number}>(`/profiles/${encodeURIComponent(profileId)}/applications/${encodeURIComponent(selectedApp.id)}/answers/export`,{method:'POST',body:JSON.stringify({profile_id:profileId,items,citations})});
    await showApp(selectedApp.id);setNotice(`Reviewed answer export saved as document ${result.document_id.slice(0,10)}.`);
  }
  function hasCurrentApplicationReadback(selectedProfile:string,applicationId:string) {
    const requested=requestedApplicationReadbackRef.current;
    const successful=successfulApplicationReadbackRef.current;
    return profileRef.current===selectedProfile&&selectedAppRef.current?.id===applicationId
      &&selectedAppRef.current.profile_id===selectedProfile
      &&requested?.profileId===selectedProfile&&requested.applicationId===applicationId
      &&successful?.profileId===selectedProfile&&successful.applicationId===applicationId
      &&requested.sequence===successful.sequence;
  }
  async function refreshReviewedCoverLetter(outcome:'APPROVED'|'PREPARED',applicationId:string,version:number,selectionSequence:number) {
    const selectedProfile=profileRef.current;
    if(!selectedProfile||!hasCurrentApplicationReadback(selectedProfile,applicationId)||appSequence.current!==selectionSequence)return;
    if(outcome==='PREPARED')setAnswerDrafts(rows=>rows.map(row=>({...row,answer_id:undefined,reviewed:false,
      bankConsent:false,bankConfidence:undefined,storyCitation:undefined,
      matchRequestId:undefined,matchResponse:null,matchError:'',matchLoading:false,matchRetryable:false})));
    const refresh=showApp(applicationId,undefined,false);const refreshSequence=appSequence.current;
    await refresh;
    if(profileRef.current!==selectedProfile||selectedAppRef.current?.id!==applicationId||appSequence.current!==refreshSequence)return;
    setNotice(outcome==='PREPARED'
      ?`The reviewed cover letter is in current document revision ${version}. Earlier revisions remain available. Run a local dry run for a fresh form preflight. Nothing was submitted.`
      :`Reviewed cover letter revision ${version} was saved and verified. Prepare remains a separate action. Nothing was submitted.`);
  }
  async function reprepareSelectedApplication() {
    if(!selectedApp||!profileId||selectedApp.profile_id!==profileId)throw new Error('Select an application owned by the active profile before resuming it.');
    const selectedProfile=profileId;const selectedApplication=selectedApp.id;const sequence=appSequence.current;
    const current=await api<Profile>(`/profiles/${encodeURIComponent(selectedProfile)}`);
    if(profileRef.current!==selectedProfile||appSequence.current!==sequence||selectedAppRef.current?.id!==selectedApplication)
      throw new Error('The active profile or application changed. Reload it before resuming.');
    const refreshed=await api<Application>(`/profiles/${encodeURIComponent(selectedProfile)}/applications/${encodeURIComponent(selectedApplication)}/reprepare`,{
      method:'POST',body:JSON.stringify({expected_document_version:selectedApp.document_version,
        expected_application_profile_version:selectedApp.profile_version,
        expected_profile_version:current.version,expected_state:selectedApp.state}),
    });
    if(refreshed.id!==selectedApplication||refreshed.profile_id!==selectedProfile||refreshed.profile_version!==current.version)
      throw new Error('The server did not confirm the current profile revision. Reload the application before continuing.');
    if(profileRef.current!==selectedProfile||appSequence.current!==sequence)return;
    // Keep draft text visible, but require a fresh acknowledgement for the new
    // immutable preparation snapshot and its current answer bank.
    setAnswerDrafts(rows=>rows.map(row=>({...row,answer_id:undefined,reviewed:false,
      bankConsent:false,bankConfidence:undefined,storyCitation:undefined,
      matchRequestId:undefined,matchResponse:null,matchError:'',matchLoading:false,matchRetryable:false})));
    await showApp(selectedApplication,undefined,false);
    setNotice(`Current application documents are revision ${refreshed.document_version} for the saved profile. Earlier document revisions and audit history remain available. Run a local dry run to create a fresh ATS question preflight for this revision. Nothing was submitted.`);
  }
  function editAnswerQuestion(index:number,question:string) {
    setAnswerDrafts(rows=>rows.map((row,i)=>i===index?{...row,question,text:row.answer_id?'':row.text,answer_id:undefined,resumeReview:undefined,savedReadback:undefined,reviewed:false,storyCitation:undefined,bankConsent:false,bankConfidence:undefined,sensitivePolicySuggestion:undefined,matchRequestId:undefined,matchResponse:null,matchError:'',matchLoading:false,matchRetryable:false}:row));
    const pending=sensitiveSuggestionTimers.current.get(index);
    if(pending!==undefined)window.clearTimeout(pending);
    if(!profileId||!selectedApp||!isSensitiveAnswerQuestion(question))return;
    const selectedProfile=profileId;
    const selectedApplication=selectedApp.id;
    const selectionSequence=appSequence.current;
    const timer=window.setTimeout(()=>{
      sensitiveSuggestionTimers.current.delete(index);
      void api<SensitiveAnswerSuggestion>(`/profiles/${encodeURIComponent(selectedProfile)}/applications/${encodeURIComponent(selectedApplication)}/sensitive-answer-suggestion`,{method:'POST',body:JSON.stringify({question})}).then(suggestion=>{
        if(profileRef.current!==selectedProfile||appSequence.current!==selectionSequence)return;
        setAnswerDrafts(rows=>rows.map((row,i)=>i===index&&row.question===question?{...row,sensitivePolicySuggestion:suggestion}:row));
      }).catch(error=>{
        if(profileRef.current===selectedProfile&&appSequence.current===selectionSequence)setError(String(error));
      });
    },250);
    sensitiveSuggestionTimers.current.set(index,timer);
  }
  async function reviewPreflightQuestion(item:{question_id:string;question:string}) {
    if(!selectedApp||!profileId)throw new Error('Select an application and profile before reviewing a required question.');
    const selectedProfile=profileId;const selectedApplication=selectedApp.id;const selectionSequence=appSequence.current;
    const review=await api<ApplicationAnswerReview>(`/profiles/${encodeURIComponent(selectedProfile)}/applications/${encodeURIComponent(selectedApplication)}/answer-review-resumes/questions/${encodeURIComponent(item.question_id)}`);
    if(profileRef.current!==selectedProfile||selectionSequence!==appSequence.current||selectedAppRef.current?.id!==selectedApplication)return;
    if(!hasBoundReviewScope(review,selectedProfile,selectedApplication,item.question_id)||review.question.text!==item.question)
      throw new Error('The required question changed while its review was loading. Reload the application before continuing.');
    const normalized=item.question.toLocaleLowerCase().match(/[a-z0-9]+/g)?.join(' ')||'';
    const existing=answerDrafts.findIndex(row=>(row.question.toLocaleLowerCase().match(/[a-z0-9]+/g)?.join(' ')||'')===normalized);
    if(existing>=0){setAnswerDrafts(rows=>rows.map((row,index)=>index===existing?{...row,resumeReview:review,savedReadback:undefined}:row));document.getElementById(`application-answer-question-${existing}`)?.focus();return;}
    setAnswerDrafts(rows=>rows.some(row=>(row.question.toLocaleLowerCase().match(/[a-z0-9]+/g)?.join(' ')||'')===normalized)?rows:[...rows,{question:item.question,text:'',reviewed:false,resumeReview:review}]);
    setNotice('Required question added to this application’s answer review.');
  }
  async function saveReviewedAnswerToBank(index:number) {
    const draft=answerDrafts[index];
    if(!draft||!selectedApp||!profileId)throw new Error('Select an application and profile before saving an answer.');
    if(isSensitiveAnswerQuestion(draft.question))throw new Error('Sensitive or legal answers stay application-only and cannot be saved to the Answer Bank.');
    if(!draft.question.trim()||!draft.text.trim()||!draft.reviewed)throw new Error('Review the exact question and answer for this application first.');
    if(!draft.bankConsent||!Number.isInteger(draft.bankConfidence)||draft.bankConfidence!<0||draft.bankConfidence!>100)throw new Error('Confirm accuracy and future reuse, then choose a confidence from 0 to 100.');
    const selectedProfile=profileId;const selectedApplication=selectedApp.id;const selectionSequence=appSequence.current;
    const current=await api<Profile>('/profiles/'+encodeURIComponent(selectedProfile));
    if(profileRef.current!==selectedProfile||selectionSequence!==appSequence.current||selectedApp?.id!==selectedApplication)return;
    const normalize=(value:string)=>value.toLocaleLowerCase().match(/[a-z0-9]+/g)?.join(' ')||'';
    const summary=apps.find(row=>row.id===selectedApplication);
    const answer:Answer={id:crypto.randomUUID(),question:draft.question.trim(),text:draft.text.trim(),source:`Reviewed for ${summary?.company||selectedApp.company||'application'} — ${summary?.title||selectedApp.title||selectedApplication}`,confidence:draft.bankConfidence!,verified:true,user_approved:true};
    // Replace an exact normalized bank question with a new version identity. The profile store
    // deliberately revokes approval when an existing answer is substantively edited.
    const answers=[...current.answers.filter(row=>!row.question||normalize(row.question)!==normalize(draft.question)),answer];
    const payload={id:current.id,name:current.name,email:current.email,...(current.version?{expected_version:current.version}:{}),contact:current.contact||{},preferences:current.preferences||{},facts:(current.facts||[]).map(({id,fact_id,kind,text,source,confidence,verified,user_approved})=>({id:fact_id||id,kind,text,source,confidence,verified,user_approved})),answers:answers.map(({id,question,text,source,confidence,verified,user_approved})=>({id,question,text,source,confidence,verified,user_approved}))};
    try{await api('/profiles',{method:'PUT',body:JSON.stringify(payload)});}catch(error){if(error instanceof Error&&/409|conflict|profile changed/i.test(error.message))throw new Error('Profile changed while this answer was being saved. Your answer was not added; confirm the current profile, then review and save again.');throw error;}
    const saved=await api<Profile>('/profiles/'+encodeURIComponent(selectedProfile));
    if(profileRef.current!==selectedProfile||selectionSequence!==appSequence.current||selectedApp?.id!==selectedApplication)return;
    const persisted=saved.answers.find(row=>row.id===answer.id&&row.user_approved===true&&row.verified===true&&row.question===answer.question&&row.text===answer.text);
    if(!persisted||!saved.version)throw new Error('The saved answer was not confirmed by the durable Answer Bank readback. Review and save it again.');
    const savedReadback:AnswerSaveReadback={answer:persisted as ReviewedAnswer,profile_version:saved.version,external_submission:'OFF'};
    setSelectedApp(currentApp=>currentApp?.id===selectedApplication?{...currentApp,answer_bank:saved.answers||[]}:currentApp);
    setAnswerDrafts(rows=>rows.map((row,rowIndex)=>rowIndex===index?{...row,answer_id:answer.id,savedReadback,bankConsent:false}:row));
    setNotice(`Reviewed answer saved to this profile's Answer Bank at ${answer.confidence}% confidence. It still requires review for each application.`);
  }
  async function resumeReviewedAnswer(index:number) {
    const draft=answerDrafts[index];
    if(!draft||!selectedApp||!profileId||!draft.resumeReview||!draft.savedReadback)
      throw new Error('Save and read back the exact reviewed answer before resuming this application.');
    if(selectedApp.profile_id!==profileId||selectedApp.profile_version!==draft.savedReadback.profile_version)
      throw new Error('Resume and prepare the current saved profile revision before continuing.');
    if(selectedApp.question_preflight?.is_current!==true)
      throw new Error('Run a local dry run to create a fresh ATS question preflight for this revision before resuming.');
    // Obtain current form evidence from the scoped review endpoint before
    // submitting. A changed question/form requires explicit new review.
    const selectedProfile=profileId;const selectedApplication=selectedApp.id;const selectionSequence=appSequence.current;
    const currentReview=await api<ApplicationAnswerReview>( '/profiles/'+encodeURIComponent(profileId)+'/applications/'+encodeURIComponent(selectedApp.id)+'/answer-review-resumes/questions/'+encodeURIComponent(draft.resumeReview.question.question_id));
    if(!hasBoundReviewScope(currentReview,profileId,selectedApp.id,draft.resumeReview.question.question_id)||
      currentReview.profile_version!==draft.savedReadback.profile_version||
      currentReview.form_fingerprint!==draft.resumeReview.form_fingerprint||
      currentReview.question.fingerprint!==draft.resumeReview.question.fingerprint||
      currentReview.question.text!==draft.resumeReview.question.text)
      throw new Error('The form or reviewed question changed. Review the current question again before resuming.');
    if(profileRef.current!==selectedProfile||appSequence.current!==selectionSequence||selectedAppRef.current?.id!==selectedApplication)
      throw new Error('The active profile or application changed. Reload it before continuing.');
    const activeDraft=answerDraftsRef.current[index];
    if(activeDraft?.resumeReview!==draft.resumeReview||activeDraft?.savedReadback!==draft.savedReadback||
      activeDraft.question!==draft.question||activeDraft.text!==draft.text)
      throw new Error('The reviewed answer changed. Review and save it again before resuming.');
    await resumeAndRevalidateAnswer(applicationAnswerResumeClient,selectedProfile,selectedApplication,currentReview,draft.savedReadback,crypto.randomUUID());
    if(profileRef.current!==selectedProfile||selectionSequence!==appSequence.current||selectedAppRef.current?.id!==selectedApplication)return;
    await showApp(selectedApplication,undefined,false);
    await refresh(selectedProfile);
    setNotice('Fresh application validation passed for the exact approved answer and current form. The paused mock application resumed locally. Nothing was submitted.');
  }
  async function saveAnswerConfidencePolicy() {
    if(!profileId||answerConfidencePolicyProfileId!==profileId)throw new Error('Load the active profile confidence settings before saving.');
    const selected=profileId;
    const result=await api<{policy:AnswerConfidencePolicy}>(`/profiles/${encodeURIComponent(selected)}/application-answer-confidence-thresholds`,{
      method:'PUT',body:JSON.stringify(answerConfidencePolicyDraft),
    });
    if(profileRef.current!==selected)return;
    setAnswerConfidencePolicy(result.policy);setAnswerConfidencePolicyDraft(result.policy);
    setNotice('Application answer thresholds saved for this profile. Existing answer approval and per-application review requirements remain in effect.');
  }
  function setContact(key:keyof Contact,value:string) { setEditor(current=>({...current,contact:{...current.contact,[key]:value}})); }
  function setPreference(key:keyof Preferences,value:unknown) { setEditor(current=>({...current,preferences:{...current.preferences,[key]:value}})); }
  function setAITaskProvider(task:AITaskKey,value:AIProviderChoice) {
    setAITaskSettings(current=>({...current,[task]:{
      provider:value,model:value==='disabled'||value!==current[task].provider?null:current[task].model,
    }}));
  }
  function setAITaskModel(task:AITaskKey,value:string) {
    setAITaskSettings(current=>({...current,[task]:{...current[task],model:value||null}}));
  }
  async function saveAITaskSettings() {
    if(!profileId)throw new Error('Select an active profile before saving AI task settings.');
    if(aiSettingsLoading||aiSettingsProfileId!==profileId||profileRef.current!==profileId)
      throw new Error('Reload AI task settings before saving this profile.');
    const selected=profileId;
    const sequence=editorSequence.current;
    const result=await api<{tasks:AITaskSettings;fallback_capabilities:AITaskFallbacks}>(`/profiles/${encodeURIComponent(selected)}/ai-task-settings`,{
      method:'PUT',body:JSON.stringify({tasks:aiTaskSettings}),
    });
    if(profileRef.current!==selected||editorSequence.current!==sequence)return;
    setAITaskSettings(result.tasks);
    setAITaskFallbacks(result.fallback_capabilities);
    setAICostPlan(null);setNotice('AI task settings saved for this profile.');
  }
  async function saveProviderCredential(provider:CredentialProvider) {
    const secret=credentialDrafts[provider];
    if(!profileId||!secret)throw new Error('Enter a provider credential before saving.');
    const result=await api<ProviderCredential & {profile_id:string}>(`/profiles/${encodeURIComponent(profileId)}/provider-credentials/${provider}`,{method:'PUT',body:JSON.stringify({secret})});
    setProviderCredentials(current=>[...current.filter(item=>item.provider!==provider),result].sort((a,b)=>a.provider.localeCompare(b.provider)));
    setProviderCredentialFeedback(current=>({...current,[provider]:null}));
    setCredentialDrafts(current=>({...current,[provider]:''}));
    setAICostPlan(null);setNotice(`${provider==='openai'?'OpenAI':'Anthropic'} credential saved encrypted. The secret is not shown again.`);
  }
  async function testProviderCredential(provider:CredentialProvider) {
    if(!profileId)throw new Error('Select a profile before testing a provider credential.');
    const result=await api<{status:'CONNECTED'|'FAILED';code:string|null}>(`/profiles/${encodeURIComponent(profileId)}/provider-credentials/${provider}/test`,{method:'POST'});
    setProviderCredentialFeedback(current=>({...current,[provider]:result}));
    const metadata=await api<{credentials:ProviderCredential[]}>(`/profiles/${encodeURIComponent(profileId)}/provider-credentials`);
    setProviderCredentials(metadata.credentials);
    setNotice('Provider connection check complete. Review its result below.');
  }
  async function deleteProviderCredential(provider:CredentialProvider) {
    if(!profileId)throw new Error('Select a profile before deleting a provider credential.');
    if(!window.confirm(`Delete the saved ${provider==='openai'?'OpenAI':'Anthropic'} credential for this profile?`))return;
    await api(`/profiles/${encodeURIComponent(profileId)}/provider-credentials/${provider}`,{method:'DELETE'});
    setProviderCredentials(current=>current.filter(item=>item.provider!==provider));
    setProviderCredentialFeedback(current=>({...current,[provider]:null}));
    setCredentialDrafts(current=>({...current,[provider]:''}));
    setAICostPlan(null);setNotice('Provider credential deleted.');
  }
  function setAICostValue<K extends keyof AICostPolicy>(key:K,value:number) {
    setAICostPolicy(current=>{const next={...current,[key]:value};if(key==='max_ai_candidates'&&next.max_document_candidates>value)next.max_document_candidates=value;return next;});setAICostPlan(null);
  }
  async function saveAICostPolicy() {
    if(!profileId)throw new Error('Select an active profile before saving AI cost controls.');
    const result=await api<{policy:AICostPolicy}>(`/profiles/${encodeURIComponent(profileId)}/ai-cost-policy`,{method:'PUT',body:JSON.stringify(aiCostPolicy)});
    setAICostPolicy(result.policy);setAICostPlan(null);setNotice('AI cost policy saved for this profile.');
  }
  async function previewAICostPlan() {
    if(!profileId)throw new Error('Select an active profile before previewing AI work.');
    const search=selectedSearchProfileId;
    const result=await api<{plan:AICostPlan;provider_access?:AIProviderAccessInfo|null;scoring_basis?:string|null;fingerprint:string;search_scope:AISearchScope|null;candidates:AICandidate[]}>(
      `/profiles/${encodeURIComponent(profileId)}/ai-cost-plan${search?'?search_profile_id='+encodeURIComponent(search):''}`);
    if(profileRef.current===profileId&&queryRef.current.searchProfileId===search)
      setAICostPlan({...result.plan,provider_access:result.provider_access,scoring_basis:result.scoring_basis,fingerprint:result.fingerprint,search_scope:result.search_scope,candidates:result.candidates});
  }
  function aiReviewKey(runId:string,jobId:string) {return `${runId}:${jobId}`;}
  async function confirmAIDocumentReview(run:AICostEvaluationResult,item:AICostEvaluation) {
    if(!profileId)throw new Error('Select a profile before reviewing document candidates.');
    const selected=profileId;
    await api(`/profiles/${encodeURIComponent(selected)}/ai-cost-plan/evaluations/${encodeURIComponent(run.run_id)}/review-documents`,{
      method:'POST',body:JSON.stringify({job_ids:[item.job_id]}),
    });
    if(profileRef.current!==selected)return;
    setAICostHistory(rows=>rows.map(current=>current.run_id===run.run_id?{
      ...current,evaluations:current.evaluations.map(candidate=>candidate.job_id===item.job_id?{...candidate,document_reviewed:true}:candidate),
    }:current));
    setAIDocumentReviewConsent(current=>({...current,[aiReviewKey(run.run_id,item.job_id)]:false}));
    setAIDocumentPreparation({runId:run.run_id,jobId:item.job_id});
    await showJob(item.job_id);
    setTab('Jobs');
    setNotice('Review saved. Confirm document preparation on the job page; nothing has been submitted to an employer.');
  }
  async function openReviewedAIDocumentCandidate(run:AICostEvaluationResult,item:AICostEvaluation) {
    setAIDocumentPreparation({runId:run.run_id,jobId:item.job_id});
    await showJob(item.job_id);
    setTab('Jobs');
  }
  function addExtraction(extraction:Extraction, selectedFacts:Set<string>, selectedContact:Set<string>) {
    const result = addSelectedExtraction({name:editor.name,email:editor.email,contact:editor.contact as Record<string,unknown>,facts:editor.facts.filter(f=>f.text.trim())}, extraction, selectedFacts, selectedContact);
    setEditor(current=>({...current,name:result.profile.name,email:result.profile.email,contact:result.profile.contact as Partial<Contact>,facts:result.profile.facts as Fact[]}));
    setNotice(result.truncated?'Profile has reached 200 facts. Some suggestions were not added. Review existing facts before importing more.':`${result.added} pending facts added; ${result.skipped} existing suggestions skipped. Review, verify and approve before saving.`);
  }
  const latestApplicationDocument=(kind:string)=>docs.filter(document=>document.kind===kind).sort((left,right)=>right.version-left.version)[0];
  const reviewResume=latestApplicationDocument('resume');
  const reviewCoverLetter=latestApplicationDocument('cover-letter');
  const reviewAnswerExports=docs.filter(document=>document.kind==='application-answer-export').sort((left,right)=>right.version-left.version);
  const reviewRoute=selectedApp?.route_choices?.find(choice=>choice.route_id===selectedApp.route_id);
  const applicationRoutePreference=editor.preferences?.application_route_preference||'PREFER_VERIFIED';
  const selectedApplicationRouteId=applicationRouteSelection?.profileId===profileId&&applicationRouteSelection.jobId===detail?.id
    ? applicationRouteSelection.routeId : (detail?.routes||[]).find(route=>route.preferred_by_profile)?.id||'';
  const activeApplicationRoutePlan=applicationRoutePlan?.scope===`${profileId}\u0000${detail?.id}`
    ? applicationRoutePlan.plan : null;
  const directRouteAvailable=Boolean(activeApplicationRoutePlan?.all_options.some(option=>
    ['VERIFIED_EMPLOYER','VERIFIED_ATS','DIRECT_EMPLOYER'].includes(option.preferred_route.authority)));
  const currentResumeSelection=resumeSelection?.profileId===profileId&&resumeSelection.jobId===detail?.id?resumeSelection:null;
  const resumeRewriteReviewBlocked=!!currentResumeSelection?.rewrites.some(item=>!item.reviewed);
  const resumePreparationBlocked=tailorResume&&(!resumeAlignmentPreview||resumeAlignmentPreview.profileId!==profileId||resumeAlignmentPreview.jobId!==detail?.id||resumeAlignmentPreview.profileVersion!==editor.version||resumeAlignmentPreview.jobFingerprint!==detail?.alignment_fingerprint||(currentResumeSelection&&(!currentResumeSelection.version||!currentResumeSelection.ids.length||resumeAlignmentPreview.profileVersion!==currentResumeSelection.version))||resumeRewriteReviewBlocked);
  const manualApplicationUrlMissing=detail?.attributes.source_type==='MANUAL_USER_ENTRY'&&!detail.postings?.some(posting=>posting.source==='manual'&&posting.raw?.submitted_fields?.application_url);
  const applicationActionsDisabled=!!busy||!profileId||!!resumePreparationBlocked||!!manualApplicationUrlMissing;
  const applicationReviewIssues:string[]=[];
  if(selectedApp&&!reviewRoute)applicationReviewIssues.push('Selected application route: UNKNOWN.');
  if(selectedApp&&!reviewResume)applicationReviewIssues.push('Resume is missing from this application.');
  else if(reviewResume?.missing_fact_ids?.length)applicationReviewIssues.push(`Resume has unavailable source facts: ${reviewResume.missing_fact_ids.join(', ')}.`);
  if(reviewResume?.avoid_list_error)applicationReviewIssues.push('Resume is blocked by the current avoid-list: '+reviewResume.avoid_list_error);
  if(selectedApp&&!reviewCoverLetter)applicationReviewIssues.push('Cover letter is missing from this application.');
  else if(reviewCoverLetter?.preview_error)applicationReviewIssues.push('Cover letter preview is blocked: '+reviewCoverLetter.preview_error);
  else if(reviewCoverLetter?.avoid_list_error)applicationReviewIssues.push('Cover letter is blocked by the current avoid-list: '+reviewCoverLetter.avoid_list_error);
  if(selectedApp?.question_preflight?.is_current===false)applicationReviewIssues.push('Saved question preflight is from an older profile or document revision; run a new local dry run before review.');
  else if(selectedApp&&(!selectedApp.question_preflight||selectedApp.question_preflight.result==='UNKNOWN'))applicationReviewIssues.push('Required questions: UNKNOWN because no supported preflight result is saved.');
  else if(selectedApp?.question_preflight?.result==='FAIL'){
    if(selectedApp.question_preflight.missing.length)applicationReviewIssues.push(...selectedApp.question_preflight.missing.map(item=>`Unresolved required question: ${item.question}`));
    else applicationReviewIssues.push('Required question preflight failed: '+(selectedApp.question_preflight.reason||'reason unavailable'));
  }
  if(selectedApp&&reviewAnswerExports.length&&!answerExportText?.text)applicationReviewIssues.push('Latest reviewed answer export could not be read back.');
  if(selectedApp&&!applicationReviewIssues.length)applicationReviewIssues.push('No blockers were returned by the saved application and document records.');
  useEffect(()=>{
    if(!firstRunAnchor)return;
    const frame=window.requestAnimationFrame(()=>{
      document.querySelector(`[data-first-run-anchor="${firstRunAnchor}"]`)?.scrollIntoView({behavior:'smooth',block:'start'});
      setFirstRunAnchor('');
    });
    return ()=>window.cancelAnimationFrame(frame);
  },[firstRunAnchor,tab]);
  const setupProfile=profileBaselineRef.current?.id===profileId?profileBaselineRef.current:null;
  const setupFacts=setupProfile?.facts||[];
  const setupAcks=new Set(firstRunAcknowledgements[profileId||'new-profile']||[]);
  const enabledFirstRunSources=sources.filter(source=>source.enabled);
  const selectedFirstRunSource=enabledFirstRunSources.find(source=>source.id===firstRunSourceId);
  const enabledFirstRunSearches=searchProfiles.filter(search=>search.profile_id===profileId&&search.enabled&&Array.isArray(search.criteria.include_titles)&&search.criteria.include_titles.some(title=>title.trim()));
  const hasConfiguredSearch=enabledFirstRunSearches.length>0;
  const compatibleFirstRunSearches=enabledFirstRunSearches.filter(search=>!selectedFirstRunSource||!search.source_ids.length||search.source_ids.includes(selectedFirstRunSource.id));
  const selectedFirstRunSearch=compatibleFirstRunSearches.find(search=>search.id===firstRunSearchId);
  const hasLocationPreference=!!(setupProfile?.contact?.city?.trim()||setupProfile?.contact?.state?.trim()||setupProfile?.preferences?.work_arrangements?.length);
  const hasEnabledAI=Object.values(aiTaskSettings).some(selection=>selection.provider!=='disabled');
  const profileExists=!!profileId&&profiles.some(profile=>profile.id===profileId);
  const firstRunSteps:FirstRunWizardStep[]=[
    {id:'create-profile',label:'Create profile',description:'Save a profile so search and matching can use only the career facts you approve.',complete:profileExists,action:'navigate',actionLabel:'Open profile'},
    {id:'upload-resume',label:'Upload resume',description:'Store a resume locally, or explicitly continue without one.',complete:resumes.length>0||setupAcks.has('upload-resume'),action:'navigate',actionLabel:'Open resume library',skipLabel:'Continue without a resume'},
    {id:'review-extracted-facts',label:'Review extracted facts',description:'Approve accurate facts or explicitly reject incorrect extractions. Rejected facts stay unapproved and excluded from documents.',complete:(setupFacts.length>0&&setupFacts.every(fact=>(fact.user_approved&&fact.verified)||currentFactReview(fact)?.review_status==='REJECTED'))||(!!setupProfile&&setupFacts.length===0&&setupAcks.has('review-extracted-facts')),action:setupProfile&&setupFacts.length===0?'acknowledge':'navigate',actionLabel:setupProfile&&setupFacts.length===0?'No facts to review yet':'Review facts'},
    {id:'configure-desired-jobs',label:'Configure desired jobs',description:'Save job titles in a search profile. Profile role notes alone do not filter discovery.',complete:hasConfiguredSearch,action:'navigate',actionLabel:'Open saved searches'},
    {id:'configure-location',label:'Configure location and remote preferences',description:'Add a location or choose the work arrangements that fit your search.',complete:hasLocationPreference,action:'navigate',actionLabel:'Open profile preferences'},
    {id:'configure-application-preferences',label:'Configure application preferences',description:'Choose how MJobs prefers verified application routes, or keep the current default.',complete:!!setupProfile?.preferences?.application_route_preference||setupAcks.has('configure-application-preferences'),action:'navigate',actionLabel:'Open application preferences',skipLabel:'Keep current default'},
    {id:'configure-ai',label:'Configure AI',description:'AI tasks are disabled by default. Enable only the tasks and local provider you choose.',complete:hasEnabledAI||setupAcks.has('configure-ai'),action:'navigate',actionLabel:'Open AI settings',skipLabel:'Keep AI disabled'},
    {id:'enable-sources',label:'Enable sources',description:'Choose and enable an authorized source before collecting jobs. No source is enabled automatically.',complete:enabledFirstRunSources.length>0||setupAcks.has('enable-sources'),action:'navigate',actionLabel:'Choose sources',skipLabel:'Skip source setup for now'},
    {id:'choose-automation-level',label:'Choose automation level',description:'The available level is manual review only; automatic external submission is unavailable.',complete:setupAcks.has('choose-automation-level'),action:'acknowledge',actionLabel:'Keep manual review only'},
    {id:'run-first-search',label:'Run first search',description:'Run your saved search on one enabled source. Results are filtered and matched using your profile.',complete:firstRunSearchComplete,action:'search',actionLabel:'Run saved search'},
  ];
  const activeSavedSearch=searchProfiles.find(search=>search.id===selectedSearchProfileId&&search.profile_id===profileId);
  const currentJobsQueryKey=JSON.stringify(queryRef.current);
  const comparisonJobsScope=jobsSearchScope?.profileId===profileId&&
    jobsSearchScope.searchProfileId===selectedSearchProfileId&&jobsSearchScope.sequence===jobsSequence.current&&
    jobsSearchScope.queryKey===currentJobsQueryKey
    ?jobsSearchScope:null;
  const canRefreshComparisonJobs=comparisonRefreshScope?.profileId===profileId&&
    comparisonRefreshScope.queryKey===currentJobsQueryKey;
  const showScopedSearchEvidence=jobsSearchScope?.profileId===profileId&&jobsSearchScope.searchProfileId===activeSavedSearch?.id;
  const detailSearchEvidence=detail&&showScopedSearchEvidence
    ?jobs.find(job=>job.id===detail.id)?.search_evidence
      ||selectedJobsById[detail.id]?.search_evidence
      ||(focusedJobListEvidence?.jobId===detail.id?focusedJobListEvidence.evidence:undefined)
    :undefined;
  const activeSearchViewOnly=isJobsFilterSnapshot(activeSavedSearch);
  const hasRemoteSearchArrangement=searchWorkArrangements.includes('REMOTE');
  const canUseSearchResidenceState=searchRemote!=='EXCLUDED'
    && (!searchWorkArrangements.length||hasRemoteSearchArrangement)
    && (searchRemote==='REQUIRED'||hasRemoteSearchArrangement||!!searchRemoteResidenceState);
  const currentSearchReceiptLookup:SearchReceiptLookup=searchReceiptLookupState?.profileId===profileId&&searchReceiptLookupState.searchProfileId===selectedSearchProfileId
    ?searchReceiptLookupState.lookup:{status:'loading'};
  const reopenedSearchReceipt=historyReopen?.profileId===profileId&&historyReopen.searchId===selectedSearchProfileId
    ?currentSearchReceiptLookup:null;
  const currentReviewQueueCount=selectApplicationReviewItems(reviewQueueApplications,profileId,operationMode).length;
  const activeProfileName=profiles.find(profile=>profile.id===profileId)?.name||'';
  const activeAdvancedFilterCount=[
    title,company,locationText,salaryMin,salaryMax,
    salaryPolicy!=='DEFAULT'?salaryPolicy:'',
    minMatchScore,experienceLevel,employmentType,skillId,
    educationRequirement,clearanceLevel,dateWindow,dateStart,dateEnd,
    provider,jobSourceId,atsProvider,applicationLinkStatus,
    applicationPipelineStatus,applicationCapability,
    showDismissed?'dismissed':'',showBlacklisted?'blacklisted':'',
  ].filter(Boolean).length;
  const totalActiveFilterCount=activeAdvancedFilterCount+[
    selectedSearchProfileId,q,remote,
  ].filter(Boolean).length;
  function clearJobFilters() {
    selectSearchProfile('');
    setQ('');setTitle('');setCompany('');setLocationText('');
    setSalaryMin('');setSalaryMax('');setSalaryPeriod('YEAR');setSalaryPolicy('DEFAULT');
    setMinMatchScore('');setExperienceLevel('');setEmploymentType('');setSkillId('');
    setEducationRequirement('');setClearanceLevel('');
    setDateWindow('');setDateStart('');setDateEnd('');
    setRemote('');setProvider('');setJobSourceId('');setAtsProvider('');
    setApplicationLinkStatus('');setApplicationPipelineStatus('');setApplicationCapability('');
    setShowDismissed(false);setShowBlacklisted(false);
    setSort('score');
  }
  function handleJobsListKeyDown(event:React.KeyboardEvent<HTMLDivElement>) {
    if(!['ArrowDown','ArrowUp','Home','End'].includes(event.key))return;
    const rows=Array.from(event.currentTarget.querySelectorAll<HTMLButtonElement>('.job-card'));
    if(!rows.length)return;
    const currentIndex=rows.findIndex(row=>row===document.activeElement);
    if(currentIndex<0)return;
    let nextIndex=currentIndex;
    if(event.key==='ArrowDown')nextIndex=Math.min(rows.length-1,currentIndex+1);
    else if(event.key==='ArrowUp')nextIndex=Math.max(0,currentIndex-1);
    else if(event.key==='Home')nextIndex=0;
    else if(event.key==='End')nextIndex=rows.length-1;
    if(nextIndex!==currentIndex){event.preventDefault();rows[nextIndex].focus();}
  }
  return <div className="layout" data-operation-mode={operationMode||'LOADING'}>
    <a className="skip-link" href="#main-content">Skip to main content</a>
    <MainNavigation
      tab={tab}
      jobsCount={jobs.length}
      applicationsCount={apps.length}
      reviewQueueCount={currentReviewQueueCount}
      servicesStatus={ready?.status||'checking'}
      onNavigate={(next,anchor)=>{pendingNavigationAnchor.current=anchor||'';setTab(next);}}
    />
    <main id="main-content" tabIndex={-1}><header className="app-topbar"><div className="topbar-page"><h1>{tabTitle(tab)}</h1><div className="service-state"><span className={'status '+(ready?.status==='ready'?'good':'warn')}><Icon name="service" size={14}/>{ready?.status==='ready'?'Services ready':'Services '+(ready?.status||'checking')}</span></div></div><div className="profile-switch"><label htmlFor="active-profile">Active profile</label><select id="active-profile" disabled={!!busy} value={profileId} onChange={e=>switchProfile(e.target.value)}><option value="">Select a profile</option>{profiles.map(p=><option key={p.id} value={p.id}>{p.name}</option>)}</select><button className="quiet" disabled={!!busy} onClick={()=>{++editorSequence.current;switchProfile('');profileBaselineRef.current=null;setEditor(newProfile());setTab('Profile');}}>New profile</button><ResponsiveThemeControl servicesStatus={ready?.status||'checking'}/><div className="persistent-safety"><Icon name="shield" size={16}/><span><strong>Manual review only</strong><small>External submission OFF</small></span></div></div></header>
      <FirstRunWizard
        key={profileId||'new-profile'}
        profileId={profileId}
        steps={firstRunSteps}
        sources={enabledFirstRunSources.map(source=>({id:source.id,name:source.name,provider:source.provider}))}
        searches={compatibleFirstRunSearches.map(search=>({id:search.id,name:search.name}))}
        selectedSourceId={selectedFirstRunSource?.id||''}
        selectedSearchId={selectedFirstRunSearch?.id||''}
        canRunSearch={!!profileId&&!!selectedFirstRunSource&&!!selectedFirstRunSearch}
        busy={!!busy}
        onNavigate={stepId=>{
          const target=firstRunNavigationTarget(stepId);
          if(!target)return;
          setFirstRunAnchor(target.anchor);
          setTab(target.tab);
        }}
        onAcknowledge={acknowledgeFirstRunStep}
        onSelectSource={sourceId=>{setFirstRunSourceId(sourceId);setFirstRunSearchId('');}}
        onSelectSearch={setFirstRunSearchId}
        onRunSearch={()=>{
          const source=selectedFirstRunSource;
          const savedSearch=selectedFirstRunSearch;
          if(!profileId||!source||!savedSearch)return;
          void action('Running first search',async()=>{
            await queue(`/sources/${encodeURIComponent(source.id)}/collect`,{...request(),search_profile_id:savedSearch.id});
            const history=await searchHistoryClient.loadHistory(profileId,{limit:1});
            if(history.profile_id===profileId&&history.items.some(item=>item.status==='COMPLETED'))setFirstRunSearchComplete(true);
          });
        }}
      />
      {contentTab!=='Dashboard'&&<div className="safety">Real applications require your own manual review and submission. This workspace cannot submit to an external employer.</div>}
      {error&&<div role="alert" className="alert"><strong>Action needs attention</strong><p>{error}</p></div>}
      {notice&&<div role="status" className="notice">{notice}</div>}
      {profileId&&opsProfileId===profileId&&<OperationNotifications key={`activity:${profileId}`} profileId={profileId} enabled={notificationsEnabled} operations={ops} loadError={notificationReadError}/>}
      {profileId&&desktopNotificationSnapshot?.profileId===profileId&&<DesktopNotifications key={`desktop:${profileId}`} profileId={profileId} enabled={notificationsEnabled} operations={desktopNotificationSnapshot.operations} loadError={notificationReadError}/>}
      {busy&&<div role="status" className="notice">{busy}… {activeOp&&<button className="quiet" onClick={()=>void api('/operations/'+activeOp+'/cancel',{method:'POST'}).then(()=>setNotice('Cancellation requested.')).catch(e=>setError(String(e)))}>Cancel operation</button>}</div>}
      {contentTab==='Dashboard'&&<div id="dashboard"><DashboardOverview
        profileId={profileId}
        profileName={activeProfileName}
        jobs={jobs}
        applicationsCount={apps.length}
        reviewQueueCount={currentReviewQueueCount}
        sources={sources}
        onOpenJobs={()=>setTab('Jobs')}
        onOpenJob={jobId=>{setTab('Jobs');void showJob(jobId).catch(e=>setError(String(e)));}}
        onOpenReviewQueue={()=>setTab('Review Queue')}
        onOpenSources={()=>setTab('Sources')}
        onOpenProfile={()=>setTab('Profile')}
      /></div>}
      {contentTab==='Review Queue'&&<>
        <ApplicationReviewQueue applications={reviewQueueApplications} profileId={profileId} operationMode={operationMode} loading={reviewQueueLoading} loadError={reviewQueueLoadError} onReview={applicationId=>void showApp(applicationId).catch(e=>setError(String(e)))}/>
        {profileId&&<DailyReviewInboxConnected profileId={profileId}/>}
      </>}
      {contentTab==='Pipeline'&&<><PipelineWorkbench profileId={profileId} onOpenApplication={id=>void showApp(id).catch(e=>setError(String(e)))}/><ApplicationHistory profileId={profileId} onOpenApplication={(id,row:ApplicationHistoryRow)=>void showApp(id,row).catch(e=>setError(String(e)))}/></>}
      {contentTab==='Learning'&&<>
        {!profileId?<section className="panel"><h2>Learning and match insights</h2><p>Select a profile to view profile-scoped match evidence.</p></section>:<SkillGapHeatmap status={skillGapStatus} data={skillGapData} error={skillGapError} onRetry={()=>void loadSkillGapHeatmap(profileId)} learningPlanStatus={skillGapLearningPlan.status==='idle'?undefined:skillGapLearningPlan.status} learningPlan={skillGapLearningPlan.plan} onGenerateLearningPlan={learningPlanProfileVersion?()=>void skillGapLearningPlan.requestLearningPlan():undefined}/>}
      </>}
      {contentTab==='Analytics'&&<div id="analytics"><AnalyticsConnected key={`analytics:${profileId}`} profileId={profileId}/><SourceAttributionAnalytics profileId={profileId}/><ResumeOutcomeAnalytics profileId={profileId}/></div>}
      {contentTab==='AI Settings'&&<section className="panel" aria-label="AI task settings"><div className="toolbar"><div><h2>AI task configuration</h2><p>Choose a provider and model independently for each task and profile.</p></div></div><p className="muted">All tasks start disabled. Ollama uses the configured loopback-only local service. Saving a selection does not make a model call. OpenAI job scoring uses this profile's saved key when available; preview the credential source before requesting evaluation.</p><section className="fact" aria-label="No-AI fallback modes"><h3>No-AI fallback modes</h3><p className="muted">These are the explicit behaviors when a task has no usable AI provider. Deterministic paths do not generate unsupported career claims; unavailable tasks stay unavailable.</p><ul>{aiTaskRows.map(({key,label})=>{const fallback=aiTaskFallbacks[key];return <li key={key} aria-label={`${label} no-AI behavior`}>{label}: {fallback?fallback.mode.replaceAll('_',' '):'Loading'}{fallback?` — ${fallback.description}`:''}</li>;})}</ul></section>{!profileId&&<p className="muted">Select a profile to view and save its AI settings.</p>}{aiSettingsLoading&&<p role="status">Loading AI task settings…</p>}{aiSettingsReadError?.profileId===profileId&&<p role="alert">{aiSettingsReadError.message}</p>}<div className="ai-task-settings">{aiTaskRows.map(({key,label})=><fieldset className="fact" key={key}><legend>{label}</legend><div className="two-col"><label>{label} provider<select aria-label={`${label} provider`} disabled={!!busy||!profileId||aiSettingsLoading||aiSettingsProfileId!==profileId} value={aiTaskSettings[key].provider} onChange={event=>setAITaskProvider(key,event.target.value as AIProviderChoice)}><option value="disabled">Disabled</option><option value="ollama">Ollama (local)</option>{(key==='job_scoring'||aiTaskSettings[key].provider==='openai')&&<option value="openai">OpenAI</option>}</select></label><label>{label} model<input aria-label={`${label} model`} maxLength={128} disabled={!!busy||!profileId||aiSettingsLoading||aiSettingsProfileId!==profileId||aiTaskSettings[key].provider==='disabled'} value={aiTaskSettings[key].model||''} onChange={event=>setAITaskModel(key,event.target.value)} placeholder={aiTaskSettings[key].provider==='openai'?'Enter the OpenAI model ID':'For example, llama3.2:3b'}/></label></div></fieldset>)}</div><button className="primary" type="button" disabled={!!busy||!profileId||aiSettingsLoading||aiSettingsProfileId!==profileId} onClick={()=>void action('Saving AI task settings',saveAITaskSettings)}>Save AI task settings</button></section>}
      {contentTab==='AI Settings'&&<section className="panel" aria-label="Provider credentials"><div className="toolbar"><div><h2>Provider credentials</h2><p>Store optional OpenAI or Anthropic keys for this profile.</p></div></div><p className="muted">Credentials are encrypted in the database with the server-only key from the private project .env file. MJobs returns masked metadata only. Saving a key does not enable model inference. Test connection sends one bounded authentication GET to the provider after you click; it sends no prompt, job, or profile data.</p>{!profileId&&<p className="muted">Select a profile before managing provider credentials.</p>}{(['openai','anthropic'] as CredentialProvider[]).map(provider=>{const credential=providerCredentials.find(item=>item.provider===provider);const label=provider==='openai'?'OpenAI':'Anthropic';return <fieldset className="fact" key={provider}><legend>{label}</legend><p aria-live="polite">{credential?`Configured · ${credential.masked} · rotated ${credential.rotation_count} time${credential.rotation_count===1?'':'s'} · last check: ${credential.last_test_status==='NOT_TESTED'?'not tested':credential.last_test_status.toLowerCase()} (${stamp(credential.last_tested_at)})`:'No credential saved for this profile.'}</p>{providerCredentialFeedback[provider]&&<CredentialConnectionFeedback {...providerCredentialFeedback[provider]!}/>}<label>{credential?'Replace or rotate credential':'Provider credential'}<input aria-label={`${label} credential`} type="password" autoComplete="new-password" spellCheck={false} maxLength={16384} disabled={!!busy||!profileId} value={credentialDrafts[provider]} onChange={event=>setCredentialDrafts(current=>({...current,[provider]:event.target.value}))}/></label><div className="toolbar"><button className="primary" type="button" disabled={!!busy||!profileId||!credentialDrafts[provider]} onClick={()=>void action(`Saving ${label} credential`,()=>saveProviderCredential(provider))}>{credential?'Rotate credential':'Save credential'}</button><button type="button" disabled={!!busy||!profileId||!credential} onClick={()=>void action(`Testing ${label} credential`,()=>testProviderCredential(provider))}>Test connection</button><button type="button" disabled={!!busy||!profileId||!credential} onClick={()=>void action(`Deleting ${label} credential`,()=>deleteProviderCredential(provider))}>Delete credential</button></div></fieldset>;})}</section>}
      {contentTab==='AI Settings'&&<section className="panel" aria-label="AI cost controls"><div className="toolbar"><div><h2>AI cost controls</h2><p>Bound the deterministic funnel before any model or document work.</p></div></div><p className="muted">Defaults scan up to 5,000 jobs, require a score of 75, cap AI candidates at 75 and cap reviewed-document candidates at 20. Lower the limits to fit your workflow. Preview uses the selected saved search and its scoring weights, or this profile’s stored scores when no search is selected. Saved filters, hidden jobs and blacklisted employers are respected for a selected search. Preview makes no model calls. Evaluation runs only after you request it, uses the saved job-scoring provider, and creates no documents.</p>{aiCostLoading&&<p role="status">Loading AI cost policy…</p>}<label>AI candidate search<select aria-label="AI candidate search" value={selectedSearchProfileId} disabled={!!busy||!profileId} onChange={event=>selectSearchProfile(event.currentTarget.value)}><option value="">All profile candidates</option>{searchProfiles.filter(search=>search.profile_id===profileId).map(search=><option key={search.id} value={search.id}>{search.name}</option>)}</select></label><div className="two-col"><label>Minimum deterministic score<input aria-label="Minimum deterministic score" type="number" min="0" max="100" step="1" disabled={!!busy||!profileId||aiCostLoading||!aiCostReady} value={aiCostPolicy.minimum_score} onChange={event=>setAICostValue('minimum_score',Number(event.target.value))}/></label><label>Maximum jobs scanned<input aria-label="Maximum jobs scanned" type="number" min="1" max="100000" step="1" disabled={!!busy||!profileId||aiCostLoading||!aiCostReady} value={aiCostPolicy.max_input_candidates} onChange={event=>setAICostValue('max_input_candidates',Number(event.target.value))}/></label><label>Maximum AI candidates<input aria-label="Maximum AI candidates" type="number" min="0" max="75" step="1" disabled={!!busy||!profileId||aiCostLoading||!aiCostReady} value={aiCostPolicy.max_ai_candidates} onChange={event=>setAICostValue('max_ai_candidates',Number(event.target.value))}/></label><label>Maximum document candidates<input aria-label="Maximum document candidates" type="number" min="0" max={Math.min(20,aiCostPolicy.max_ai_candidates)} step="1" disabled={!!busy||!profileId||aiCostLoading||!aiCostReady} value={aiCostPolicy.max_document_candidates} onChange={event=>setAICostValue('max_document_candidates',Number(event.target.value))}/></label></div><div className="toolbar"><button className="primary" type="button" disabled={!!busy||!profileId||aiCostLoading||!aiCostReady} onClick={()=>void action('Saving AI cost policy',saveAICostPolicy)}>Save AI cost policy</button><button type="button" disabled={!!busy||!profileId||aiCostLoading||!aiCostReady} onClick={()=>void action('Previewing AI work plan',previewAICostPlan)}>Preview AI work plan</button></div>{aiCostPlan&&<p aria-live="polite">{aiCostPlan.scanned_job_count} jobs scanned · {aiCostPlan.eligible_count} eligible · {aiCostPlan.ai_candidate_count} AI {aiCostPlan.ai_candidate_count===1?'candidate':'candidates'} · {aiCostPlan.document_candidate_count} reviewed-document candidates</p>}{aiCostPlan&&<AICandidatePreview providerAccess={aiCostPlan.provider_access} scope={aiCostPlan.search_scope} basis={aiCostPlan.scoring_basis} unscoredCount={aiCostPlan.unscored_job_count} candidates={aiCostPlan.candidates}/>}<DurableAIEvaluation key={`${profileId}:${selectedSearchProfileId}:${aiCostPlan?.fingerprint||''}`} profileId={profileId} searchProfileId={selectedSearchProfileId||undefined} previewFingerprint={aiCostPlan?.fingerprint} canEvaluate={!busy&&!!profileId&&!!aiCostPlan?.ai_candidate_count} onCompleted={()=>{setAIUsageRefresh(value=>value+1);const selected=profileId;void api<{runs:AICostEvaluationResult[]}>(`/profiles/${encodeURIComponent(selected)}/ai-cost-plan/evaluations`).then(result=>{if(profileRef.current===selected)setAICostHistory(result.runs.map(run=>({...run,document_candidate_ids:[],documents_created:0,deterministic_matches_unchanged:true})));}).catch(error=>{if(profileRef.current===selected)setError(String(error));});}}/><ProfileAIEvaluationUsage profileId={profileId} refreshToken={aiUsageRefresh}/><section aria-label="AI evaluation history">{!aiCostHistory.length?<p>No saved AI evaluations for this profile.</p>:aiCostHistory.map(run=><section aria-label="AI evaluation results" key={run.run_id}><h3>AI evaluations for review</h3><AISearchProvenance scope={run.search_scope} basis={run.scoring_basis}/><AIProviderAccess value={run.provider_access}/><p role="status">{run.evaluated_candidate_count} candidates evaluated. These advisory results do not change deterministic matches. {run.documents_created} documents created.</p><AIEvaluationUsageSummary usage={run.usage}/><p className="muted">Saved {stamp(run.created_at)} · profile version {run.profile_version.slice(0,12)} · {run.task_provider}/{run.task_model} · score threshold {run.policy.minimum_score}</p>{run.evaluations.map(item=><article className="fact ai-evaluation" key={item.job_id}><h4>{item.title} · {item.company}</h4><AIScoreDetails value={item.score_evidence}/><p><strong>{item.category}</strong> — {item.rationale}</p><AIJobSourceEvidence value={item.job_evidence}/><p className="muted">Deterministic score: {item.deterministic_score} · Job ID: {item.job_id}</p>{item.input_status!=='CURRENT'?<AIEvaluationFreshness status={item.input_status}/>:item.document_reviewed?<button type="button" disabled={!!busy||!profileId} onClick={()=>void action('Opening reviewed job',()=>openReviewedAIDocumentCandidate(run,item))}>Prepare reviewed documents</button>:<><label className="consent"><input aria-label="I reviewed this AI result and approve document preparation" type="checkbox" disabled={!!busy||!profileId||run.policy.max_document_candidates===0||run.evaluations.filter(candidate=>candidate.document_reviewed).length>=run.policy.max_document_candidates} checked={!!aiDocumentReviewConsent[aiReviewKey(run.run_id,item.job_id)]} onChange={event=>setAIDocumentReviewConsent(current=>({...current,[aiReviewKey(run.run_id,item.job_id)]:event.target.checked}))}/> I reviewed this AI result and approve document preparation</label><button type="button" disabled={!!busy||!profileId||!aiDocumentReviewConsent[aiReviewKey(run.run_id,item.job_id)]||run.policy.max_document_candidates===0||run.evaluations.filter(candidate=>candidate.document_reviewed).length>=run.policy.max_document_candidates} onClick={()=>void action('Confirming document review',()=>confirmAIDocumentReview(run,item))}>Confirm review and open job</button></>}</article>)}</section>)}</section><p className="muted">Provider calls can incur cost. Evaluation is an explicit action, follows the saved per-profile threshold and candidate limits, and creates no documents. Document preparation requires a separate review and confirm action; it uses the existing factual workflow and never submits an application.</p></section>}
      {contentTab==='Jobs'&&<div className="jobs-screen">
        <PageHeader
          headingLevel={2}
          title="Jobs"
          description={`Showing ${jobs.length} job${jobs.length===1?'':'s'} on page ${jobsPageNumber} · matching uses approved facts`}
          action={<div className="jobs-header-actions">
            <Button type="button" variant="secondary" disabled={!!busy} onClick={()=>setManualCaptureOpen(value=>!value)}>{manualCaptureOpen?'Close capture':'Capture a job'}</Button>
            <Button type="button" variant={profileId?'primary':'secondary'} disabled={!!busy||!profileId} onClick={()=>void action('Refreshing matches',async()=>{await queue('/matches',request());})}>Refresh matches</Button>
          </div>}
        />
        {reopenedSearchReceipt&&<section className="jobs-receipt-strip" aria-label="Latest saved-search run">
          <strong>Latest saved-search run</strong>
          <p role="status">{reopenedSearchReceipt.status==='loading'
            ?'Loading search history…':reopenedSearchReceipt.status==='unavailable'
            ?'Could not load the latest saved-search run.':reopenedSearchReceipt.receipt
            ?<>{reopenedSearchReceipt.receipt.query||reopenedSearchReceipt.receipt.source} · {reopenedSearchReceipt.receipt.status}
              {' · '}{reopenedSearchReceipt.receipt.results??'Unknown'} results
              {' · '}{stamp(reopenedSearchReceipt.receipt.finished_at)}</>:'No runs recorded for this saved search.'}</p>
        </section>}
        {!profileId&&<EmptyState
          title="Start with a profile."
          reason={operationMode==='FIXTURE'?'Add your own sourced career facts, or explore the flow with fictional demo data.':'Add your own sourced career facts to begin.'}
          action={<div className="empty-state-actions">
            <Button type="button" variant="primary" onClick={()=>setTab('Profile')}>Set up my profile</Button>
            {operationMode==='FIXTURE'&&<Button type="button" variant="secondary" disabled={!!busy} onClick={()=>void action('Loading fictional demo',demo)}>Load fictional demo</Button>}
          </div>}
        />}
        {manualCaptureOpen&&<form className="jobs-capture-panel" aria-label="Manual job capture" onSubmit={event=>{event.preventDefault();void saveManualCapture();}}>
          <div className="jobs-capture-head">
            <div><h3>Capture a job manually</h3><p className="muted">Enter what the posting says. MJobs stores these links as references and does not visit them.</p></div>
          </div>
          <div className="two-col"><label>Job title<input required maxLength={500} value={manualCapture.title} onChange={event=>editManualCapture('title',event.target.value)}/></label><label>Company<input required maxLength={200} value={manualCapture.company} onChange={event=>editManualCapture('company',event.target.value)}/></label></div>
          <label>Job description<textarea required maxLength={50000} value={manualCapture.description} onChange={event=>editManualCapture('description',event.target.value)}/></label>
          <div className="two-col"><label>Location<input maxLength={1000} value={manualCapture.location} onChange={event=>editManualCapture('location',event.target.value)}/></label><label>Work arrangement<select value={manualCapture.remote_type} onChange={event=>editManualCapture('remote_type',event.target.value)}><option value="UNKNOWN">Unknown</option><option value="REMOTE_US">Remote — US</option><option value="REMOTE_WORLDWIDE">Remote — worldwide</option><option value="REMOTE_COUNTRY">Remote — country restricted</option><option value="REMOTE_SPECIFIC_STATES">Remote — state restricted</option><option value="HYBRID">Hybrid</option><option value="ONSITE">On site</option></select></label></div>
          <div className="two-col"><label>Job reference URL<input type="url" maxLength={2000} value={manualCapture.reference_url} onChange={event=>editManualCapture('reference_url',event.target.value)} placeholder="https://…"/></label><label>Application URL<input type="url" maxLength={2000} value={manualCapture.application_url} onChange={event=>editManualCapture('application_url',event.target.value)} placeholder="https://…"/></label></div>
          <div className="two-col"><label>Reported discovery origin<input maxLength={253} value={manualCapture.discovery_origin} onChange={event=>editManualCapture('discovery_origin',event.target.value)} placeholder="For example, LinkedIn"/></label><p className="muted">This is your attribution; MJobs does not verify it or open either link.</p></div>
          <label>Other source fields (JSON)<textarea maxLength={100000} value={manualCapture.source_details_json} onChange={event=>editManualCapture('source_details_json',event.target.value)}/></label>
          <p className="muted">Provide a job reference URL or application URL. Unknown information stays unknown. Saving does not submit an application.</p>
          <div className="jobs-capture-actions"><Button type="submit" variant="primary" disabled={!!busy}>Save captured job</Button><Button type="button" variant="quiet" disabled={!!busy} onClick={()=>setManualCaptureOpen(false)}>Cancel</Button></div>
        </form>}
        <JobsFiltersBar
          advancedCount={activeAdvancedFilterCount}
          totalActiveCount={totalActiveFilterCount}
          onClearFilters={clearJobFilters}
          savedSearchControl={<label>Saved search profile<select aria-label="Saved search profile" value={selectedSearchProfileId} disabled={!!busy||!profileId} onChange={event=>selectSearchProfile(event.target.value)}><option value="">All jobs</option>{searchProfiles.filter(search=>search.profile_id===profileId).map(search=><option key={search.id} value={search.id}>{search.name}</option>)}</select></label>}
          searchControl={<label>Search jobs<input type="search" placeholder="Description, skills or location" value={q} onChange={e=>setQ(e.target.value)}/></label>}
          remoteControl={<label>Work location<select aria-label="Work location" value={remote} onChange={e=>setRemote(e.target.value)}><option value="">All locations</option><option>REMOTE</option><option>HYBRID</option><option>ONSITE</option><option>UNKNOWN</option></select></label>}
          sortControl={<label>Sort<select aria-label="Sort" value={sort} onChange={e=>setSort(e.target.value)}><option value="score">Match score</option><option value="newest">Newest</option><option value="company">Company</option><option value="title">Title</option><option value="salary_high">Salary: high to low</option><option value="salary_low">Salary: low to high</option><option value="application_priority">Application priority</option></select></label>}
          advancedFilters={<>
            <label>Job title<input type="search" maxLength={200} value={title} onChange={e=>setTitle(e.target.value)}/></label>
            <label>Company<input type="search" maxLength={200} value={company} onChange={e=>setCompany(e.target.value)}/></label>
            <label>Location text<input aria-label="Location text" type="search" maxLength={200} value={locationText} onChange={e=>setLocationText(e.target.value)}/><small className="field-hint">Matches text in the stored job location.</small></label>
            <SalarySearchControls min={salaryMin} max={salaryMax} period={salaryPeriod} policy={salaryPolicy} disabled={!!busy} onMinChange={setSalaryMin} onMaxChange={setSalaryMax} onPeriodChange={next=>{setSalaryPeriod(next);setSalaryMin('');setSalaryMax('');}} onPolicyChange={setSalaryPolicy}/>
            <JobMatchScoreFilter value={minMatchScore} onChange={setMinMatchScore} disabled={!!busy}/>
            <label>Experience level<select aria-label="Experience level" value={experienceLevel} disabled={!!busy} onChange={event=>setExperienceLevel(event.target.value as ExperienceLevel|'')}><option value="">All experience levels</option><option value="INTERNSHIP">Internship</option><option value="ENTRY">Entry</option><option value="JUNIOR">Junior</option><option value="ASSOCIATE">Associate</option><option value="MID">Mid</option><option value="SENIOR">Senior</option><option value="LEAD">Lead</option><option value="MANAGER">Manager</option><option value="DIRECTOR">Director</option><option value="EXECUTIVE">Executive</option><option value="UNKNOWN">Unknown</option></select></label>
            <label>Employment type<select aria-label="Employment type" value={employmentType} disabled={!!busy} onChange={event=>setEmploymentType(event.target.value as EmploymentType|'')}><option value="">All employment types</option><option value="FULL_TIME">Full time</option><option value="PART_TIME">Part time</option><option value="CONTRACT">Contract</option><option value="CONTRACT_TO_HIRE">Contract to hire</option><option value="TEMPORARY">Temporary</option><option value="INTERNSHIP">Internship</option><option value="OTHER">Other</option><option value="UNKNOWN">Unknown</option></select></label>
            <label>Skill<select aria-label="Skill" value={skillId} disabled={!!busy} onChange={event=>setSkillId(event.target.value)}><option value="">All skills</option>{skillOptions.map(skill=><option key={skill.id} value={skill.id}>{skill.label}</option>)}</select></label>
            <label>Education requirement<select aria-label="Education requirement" value={educationRequirement} disabled={!!busy} onChange={event=>setEducationRequirement(event.target.value as EducationRequirement|'')}><option value="">All education requirements</option>{EDUCATION_REQUIREMENTS.map(value=><option key={value.id} value={value.id}>{value.label}</option>)}</select></label>
            <label>Clearance requirement<select aria-label="Clearance requirement" value={clearanceLevel} disabled={!!busy} onChange={event=>setClearanceLevel(event.target.value as ClearanceLevel|'')}><option value="">All clearance requirements</option>{CLEARANCE_LEVELS.map(value=><option key={value.id} value={value.id}>{value.label}</option>)}</select><small className="field-hint">Shows the clearance classification parsed from the job posting; it does not determine your eligibility.</small></label>
            <label>Posted within<select aria-label="Posted within" value={dateWindow} disabled={!!busy} onChange={event=>{setDateWindow(event.target.value as DateWindowControl);if(event.target.value!=='CUSTOM'){setDateStart('');setDateEnd('');}}}><option value="">Any posting date</option><option value="LAST_HOUR">Last hour</option><option value="TODAY">Today (UTC)</option><option value="LAST_24_HOURS">24 hours</option><option value="LAST_3_DAYS">3 days</option><option value="LAST_7_DAYS">7 days</option><option value="LEGACY_14_DAYS">14 days (legacy)</option><option value="LAST_30_DAYS">30 days</option><option value="CUSTOM">Custom UTC range</option></select><small className="field-hint">Uses employer/source-reported posting dates; unknown and future dates are excluded while filtering.</small></label>
            {dateWindow==='CUSTOM'&&<><label>Posted after (UTC)<input aria-label="Posted after (UTC)" type="datetime-local" step="1" value={dateStart} onChange={event=>setDateStart(event.target.value)}/></label><label>Posted before (UTC)<input aria-label="Posted before (UTC)" type="datetime-local" step="1" value={dateEnd} onChange={event=>setDateEnd(event.target.value)}/></label></>}
            <label>Application provider<select aria-label="Application provider" value={provider} onChange={e=>setProvider(e.target.value)}><option value="">All application providers</option><option value="greenhouse">Greenhouse</option><option value="lever">Lever</option><option value="mock-ats">Fictional mock</option></select><small className="field-hint">Filters the recorded route provider; ATS requires separate verification.</small></label>
            <JobSourceFilter value={jobSourceId} sources={sources} disabled={!!busy} onChange={setJobSourceId}/>
            <label>ATS<select aria-label="ATS" value={atsProvider} onChange={e=>setAtsProvider(e.target.value as 'greenhouse'|'lever'|'mock-ats'|'')}><option value="">All ATS</option><option value="greenhouse">Greenhouse</option><option value="lever">Lever</option><option value="mock-ats">Fictional mock</option></select><small className="field-hint">Requires a verified persisted company and tenant match.</small></label>
            <ApplicationLinkFilter value={applicationLinkStatus} onChange={setApplicationLinkStatus} disabled={!!busy}/>
            <ApplicationPipelineStatusFilter value={applicationPipelineStatus} onChange={setApplicationPipelineStatus} disabled={!!busy}/>
            <ApplicationCapabilityFilter value={applicationCapability} onChange={setApplicationCapability} disabled={!!busy}/>
            <p className="jobs-filters-note muted">Application priority ranks up to 500 current search results by explainable, profile-scoped advisory signals; unknown scores stay last. Salary sorting compares explicit annual USD only. Ranges use the disclosed maximum when present, otherwise the minimum; missing or ineligible salaries stay last.</p>
          </>}
          visibilityControls={<>
            <label className="consent"><input type="checkbox" checked={showDismissed} onChange={e=>setShowDismissed(e.target.checked)}/> Show hidden and not interested</label>
            <label className="consent"><input type="checkbox" aria-label="Show blacklisted companies" checked={showBlacklisted} disabled={!profileId} onChange={e=>setShowBlacklisted(e.target.checked)}/> Show blacklisted companies</label>
          </>}
        />
        {canRefreshComparisonJobs&&<p role="status" className="jobs-status-banner">
          The posting window changed. <Button type="button" size="small" onClick={refreshJobsAfterComparison}>
            Refresh Jobs results
          </Button>
        </p>}
        {selectedJobIds.length>0&&<BulkJobActions selectedJobIds={selectedJobIds} profileAvailable={!!profileId} disabled={!!busy} onSave={ids=>setBulkJobDisposition(ids,'SAVED')} onHide={ids=>setBulkJobDisposition(ids,'HIDDEN')} onQueueApplications={bulkQueueApplications}/>}
        <SplitView
          className="job-grid"
          detailClassName="job-detail"
          detailLabel="Job detail"
          list={<>
            {jobs.length>0&&<div className="jobs-ledger-header" aria-hidden="true">
              <span>Role and company</span>
              <span>Match &amp; pay</span>
            </div>}
            <div className="job-list" onKeyDown={handleJobsListKeyDown}>
              {jobs.map(job=><JobCard job={{...job,remote_type:(showScopedSearchEvidence?job.search_evidence?.work_arrangement:undefined)??job.remote_type}} applicationStatus={apps.find(application=>application.profile_id===profileId&&application.job_id===job.id)?.pipeline_status} footerItems={[...(showScopedSearchEvidence&&job.search_evidence?.remote_residence?[{text:remoteResidenceLabel(job.search_evidence.remote_residence)}]:[]),{text:job.attributes.fictional?'Fictional demo':job.provider==='manual'?'Manual capture':'Application provider route',className:'tag '+(job.attributes.fictional?'fictional':'')},...(job.provider.toLowerCase().includes('yubhub')||job.posting_sources?.some(source=>source.toLowerCase().includes('yubhub'))?[{text:'Data by YubHub · yubhub.co',className:'tag'}]:[]),...(job.application_priority_score!==undefined?[{text:`Application priority ${job.application_priority_score===null?'unknown':`${job.application_priority_score} · ${job.application_priority_band}`}`}]:[]),{text:`${job.posting_count} posting${job.posting_count===1?'':'s'}`}]} provenance={{postingSources:job.posting_sources,routeProvider:job.provider}} bulkSelection={{id:job.id,selected:selectedJobIds.includes(job.id),disabled:!!busy||!profileId,onChange:selected=>toggleSelectedJob(job.id,selected)}} selected={detail?.id===job.id} key={job.id} onActivate={()=>void showJob(job.id).catch(e=>setError(String(e)))}/>)}
            </div>
            {(jobsPageNumber>1||jobsHasMore||jobsLoadingMore||jobsLoadMoreError||jobsPaginationTruncated)&&<div className="jobs-pagination" role="region" aria-label="Jobs pagination">
              {jobsLoadMoreError&&<ErrorState
                title="Could not load jobs page"
                problem={jobsLoadMoreError}
                recovery="Your current list and selections are unchanged. Retry the page request."
                action={jobsFailedPageNavigation&&jobsFailedPageNavigation.profileId===profileId&&jobsFailedPageNavigation.queryKey===currentJobsQueryKey&&jobsFailedPageNavigation.fromPageNumber===jobsPageNumber
                  ?<Button type="button" size="small" disabled={!!busy||jobsLoadingMore} onClick={()=>void loadJobs(profileId,undefined,undefined,undefined,{cursor:jobsFailedPageNavigation.cursor,pageNumber:jobsFailedPageNavigation.pageNumber})}>{jobsFailedPageNavigation.pageNumber<jobsPageNumber?'Retry previous jobs page':'Retry next jobs page'}</Button>
                  :undefined}
              />}
              {jobsLoadingMore&&<div className="jobs-pagination-loading"><span className="sr-only" role="status" aria-live="polite">Loading jobs page…</span><SkeletonRows count={2}/></div>}
              {jobsPaginationTruncated&&<p role="status" className="muted">Maximum page depth reached. Narrow filters or sort to view more matches.</p>}
              <div className="jobs-pagination-controls">
                {jobsPageNumber>1&&<Button type="button" size="small" disabled={!!busy||jobsLoadingMore} onClick={()=>void loadJobs(profileId,undefined,undefined,undefined,{cursor:jobsPageCursors.current[jobsPageNumber-2]??null,pageNumber:jobsPageNumber-1})}>Previous jobs</Button>}
                <p className="num" role="status" aria-live="polite">Page {jobsPageNumber} · showing {jobs.length} job{jobs.length===1?'':'s'}</p>
                {jobsHasMore&&jobsNextCursor&&<Button type="button" size="small" disabled={!!busy||jobsLoadingMore} onClick={()=>void loadJobs(profileId,undefined,undefined,undefined,{cursor:jobsNextCursor,pageNumber:jobsPageNumber+1})}>{jobsLoadingMore?'Loading jobs…':'Next jobs'}</Button>}
              </div>
            </div>}
            {jobs.length===0&&(activeSavedSearch&&!activeSearchViewOnly
              ?<SavedSearchJobsEmptyState searchName={activeSavedSearch.name} enabledSourceCount={enabledSourcesForSearch(activeSavedSearch,sources).length} sourcesLoaded={searchProfilesLoadedFor===profileId} lookup={currentSearchReceiptLookup} onManageSources={()=>setTab('Sources')} onCaptureJob={()=>setManualCaptureOpen(true)}/>
              :<EmptyState
                title="No matching jobs yet."
                reason={activeSearchViewOnly?'Adjust these filters to see jobs already in the workspace.':operationMode==='FIXTURE'?'Clear your filters, load a fictional demo, or configure a public job board in Sources.':'Clear your filters or configure a public job board in Sources.'}
                action={<JobsEmptyActions showManageSources={!activeSearchViewOnly} onManageSources={()=>setTab('Sources')} onCaptureJob={()=>setManualCaptureOpen(true)} onClearFilters={totalActiveFilterCount>0?clearJobFilters:undefined}/>}
              />)}
          </>}
          detail={detail?<><span className="job-detail-company">{detail.company}</span><h2>{detail.title}</h2><p className="job-detail-meta">{detail.location||'Location unknown'} · {detailSearchEvidence?.work_arrangement??detail.remote_type}</p><div className="job-detail-chips">{detail.match&&<StatusChip variant="grade" gradeLevel={matchGradeLevel(detail.match.score)}>{detail.match.score===null?'Unscored':`${matchCategory(detail.match.score)||'Scored'} match`}</StatusChip>}{detailSearchEvidence?.remote_residence&&<StatusChip variant="attribute">{remoteResidenceLabel(detailSearchEvidence.remote_residence)}</StatusChip>}{detail.tracking?.disposition&&detail.tracking.disposition!=='ACTIVE'&&<StatusChip variant="current">{detail.tracking.disposition.replaceAll('_',' ').toLowerCase()}</StatusChip>}</div>{(detail.provider.toLowerCase().includes('yubhub')||detail.postings?.some(posting=>posting.source.toLowerCase().includes('yubhub')))&&<p className="muted">Data by <a href="https://yubhub.co" target="_blank" rel="noopener noreferrer">YubHub</a>. Job details are supplied by YubHub; employer identity and application routes require separate verification.</p>}<JobSalary job={detail}/><JobDetailFacts job={detail}/>{profileId&&<section className="job-detail-section" aria-label="Job tracking"><h3>Track this job</h3><p>Current status: <strong>{detail.tracking?.disposition||'ACTIVE'}</strong></p><div className="job-detail-action-row"><Button type="button" variant="secondary" size="small" disabled={!!busy} onClick={()=>void updateJobDisposition(detail.tracking?.disposition==='SAVED'?'ACTIVE':'SAVED')}>{detail.tracking?.disposition==='SAVED'?'Unsave job':'Save job'}</Button><Button type="button" variant="secondary" size="small" disabled={!!busy} onClick={()=>void updateJobDisposition(detail.tracking?.disposition==='HIDDEN'?'ACTIVE':'HIDDEN')}>{detail.tracking?.disposition==='HIDDEN'?'Restore hidden job':'Hide job'}</Button><Button type="button" variant="quiet" size="small" disabled={!!busy} onClick={()=>void updateJobDisposition(detail.tracking?.disposition==='NOT_INTERESTED'?'ACTIVE':'NOT_INTERESTED')}>{detail.tracking?.disposition==='NOT_INTERESTED'?'Clear not interested':'Not interested'}</Button></div><form className="job-detail-note-form" onSubmit={event=>{event.preventDefault();void addJobNote();}}><label htmlFor="job-note">Private job note</label><textarea id="job-note" aria-label="Job note" maxLength={4000} value={jobNoteDraft} onChange={event=>{setJobNoteDraft(event.target.value);setJobNoteRequestId(crypto.randomUUID());}}/><Button type="submit" variant="secondary" size="small" disabled={!!busy||!jobNoteDraft.trim()}>Add note</Button></form><h4>Tracking history</h4>{detail.tracking?.history?.length?<ol aria-label="Job tracking history">{detail.tracking.history.map((event,index)=><li key={event.id||`${event.type}-${event.timestamp}-${index}`}><strong>{event.type==='note'?'Note':'Status: '+event.disposition}</strong>{' · '}<small>{stamp(event.timestamp)}</small>{event.text&&<p>{event.text}</p>}</li>)}</ol>:<p className="muted">No status changes or notes yet.</p>}</section>}{profileId&&detail.company_id&&<CompanyPreferences key={`${profileId}:${detail.company_id}`} profileId={profileId} companyId={detail.company_id} companyName={detail.company} jobId={detail.id} client={companyPreferenceClient} onPreferenceSaved={()=>{void loadJobs(profileId).catch(error=>setError(String(error)));}}/>}{profileId&&detail.company_id&&<CompanySave key={JSON.stringify(['company-save',profileId,detail.company_id,detail.id,detail.attributes.source_resolution?.selected_posting_id||'',detail.attributes.source_resolution?.selected_candidate_id||''])} profileId={profileId} companyId={detail.company_id} jobId={detail.id} postingId={detail.attributes.source_resolution?.selected_posting_id||''} candidateId={detail.attributes.source_resolution?.selected_candidate_id||''} profileVersion={profileBaselineRef.current?.id===profileId?profileBaselineRef.current.version||'' :''} companyName={detail.company} client={companySaveClient}/>}<section className="job-detail-section" aria-label="Match explanation"><h3>Why this match?</h3>{detail.match?<><strong className="big-score num">{detail.match.score===null?'Unscored':`${detail.match.score}%${matchCategory(detail.match.score)?` · ${matchCategory(detail.match.score)}`:''}`}</strong><p>Weighted coverage of detected skill evidence; this is not a qualification assessment.</p>{detail.match.components.skill_evidence_coverage&&<section className="job-detail-subgroup" role="group" aria-label="Base skill evidence coverage"><h4>Base skill evidence coverage</h4>{detail.match.components.skill_evidence_coverage.possible_weight>0?<p><strong className="num">{detail.match.components.skill_evidence_coverage.covered_weight.toFixed(2)} / {detail.match.components.skill_evidence_coverage.possible_weight.toFixed(2)} weighted skill evidence ({detail.match.components.skill_evidence_coverage.percentage}%)</strong></p>:<p>No detected skills are available to compare.</p>}<p className="muted">This is the base skill coverage score. A selected saved-search scoring profile may adjust the displayed match score.</p></section>}{detail.match.components.fit_factors?.length?<><h4>Other fit signals</h4><p className="muted">Informational comparisons from explicit profile preferences and known job attributes; these do not change the score.</p><ul aria-label="Additional fit signals">{detail.match.components.fit_factors.map(factor=><li key={factor.id}><strong>{factor.label} — {factor.status.replaceAll('_',' ')}</strong><span className="muted">. {factor.explanation} This does not change the score.</span></li>)}</ul></>:null}<p><strong>Supported by approved facts:</strong> {detail.match.components.matched?.join(', ')||'None'}</p><p><strong>Not found in approved profile facts:</strong> {detail.match.missing.join(', ')||'None detected'}</p>{detail.match.components.requirements?.length?<ul aria-label="Skill match explanation">{detail.match.components.requirements.map((row,index)=><li key={row.skill+index}><strong>{row.skill}</strong> — {row.strength.replaceAll('_',' ')}; {row.profile_evidence==='APPROVED'?'supported by an approved fact':'no approved profile evidence'}{row.weight!==undefined&&row.covered_weight!==undefined&&<span> — covered weight {row.covered_weight.toFixed(2)} / {row.weight.toFixed(2)}</span>}<span className="muted">. {row.explanation}</span></li>)}</ul>:null}{detail.match.components.limitation&&<p className="muted">{detail.match.components.limitation}</p>}</>:<p>Unscored — select a profile and refresh matches to calculate a score.</p>}</section>
            {detail.match_explanation&&<section data-testid="job-signed-match-evidence" aria-label="Signed saved match evidence">
              <ExplainableMatchingBreakdown
                positiveFactors={detail.match_explanation.positive_factors}
                negativeFactors={detail.match_explanation.negative_factors}
                unknownFactors={detail.match_explanation.unknown_factors}
                totalScore={detail.match_explanation.total_score}
                categoryLabel={detail.match_explanation.category_label}
                formattedText={detail.match_explanation.formatted_text}
                signedSubtotal={detail.match_explanation.signed_subtotal}
                state={detail.match_explanation.state}
                reconciliation={detail.match_explanation.reconciliation}
              />
            </section>}
            {profileId&&<div className="matching-explanation-with-lens">
              {selectedSearchProfileId&&<MatchingExplanationWorkflow key={`${profileId}:${selectedSearchProfileId}:${detail.id}`} profileId={profileId} searchProfileId={selectedSearchProfileId} jobId={detail.id} client={matchingExplanationClient} onRefresh={()=>refreshSelectedMatchData(profileId)}/>}
              <RoleLensSelectionLoader key={`role-lens:${profileId}:${detail.id}`} api={api} profileId={profileId} jobId={detail.id} onSelectionChange={choice=>setRoleLensSelection(choice?{...choice,profileId,jobId:detail.id}:null)}/>
            </div>}
           {profileId&&<ApplicationPriorityPanel key={`priority:${profileId}:${detail.id}`} profileId={profileId} jobId={detail.id} getApplicationPriority={getApplicationPriority}/>}
           {profileId&&<JobTasks key={`tasks:${profileId}:${detail.id}`} profileId={profileId} jobId={detail.id} client={jobTasksClient}/>}
           {profileId&&<JobRiskSignalsPanel key={`risk:${profileId}:${detail.id}`} profileId={profileId} jobId={detail.id} client={jobRiskSignalsClient}/>}
           {profileId&&<RecruiterClassificationCard key={`classification:${profileId}:${detail.id}`} jobId={detail.id} client={recruiterClassificationClient}/>}
           {profileId&&<MatchFeedback key={`feedback:${profileId}:${detail.id}`} profileId={profileId} jobId={detail.id} client={matchFeedbackClient}/>}
           {profileId&&editor.version&&detail.alignment_fingerprint&&<ResumeWorkspaceConnected key={`${profileId}:${detail.id}:${editor.version}`} profileId={profileId} jobId={detail.id} profileVersion={editor.version} jobFingerprint={detail.alignment_fingerprint} facts={editor.facts}/>}
           {profileId&&editor.version&&detail.alignment_fingerprint&&<ResumeImpactAnalysisConnected key={`impact:${profileId}:${detail.id}:${editor.version}:${detail.alignment_fingerprint}`} profileId={profileId} jobId={detail.id} profileVersion={editor.version} jobFingerprint={detail.alignment_fingerprint}/>}
           {detail.attributes.certifications?.length?<section className="panel" aria-label="Certification mentions"><h3>Certification mentions</h3><p className="muted">Strength reflects wording in this job description. UNKNOWN means the description does not state whether a certification is required or preferred.</p><ul aria-label="Certification requirement strength">{detail.attributes.certifications.map((item,index)=><li key={item.id+index}><strong>{item.name}</strong> — {item.strength.replaceAll('_',' ')}</li>)}</ul></section>:null}
          <label className="consent"><input type="checkbox" checked={tailorResume} disabled={!!busy||!profileId} onChange={e=>{setTailorResume(e.target.checked);setResumeSelection(null);setResumeAlignmentPreview(null);}}/> Order approved skills for this job</label><p className="muted">A read-only keyword alignment preview runs before preparation. Unmatched job terms stay visibly unmatched and are never inserted into resume content. Job-matched skills and technology facts appear in bold in DOCX and PDF. Approved profile facts stay unchanged. Review the generated document before use.</p>
           <label className="consent"><input type="checkbox" checked={includeResumeContact} disabled={!!busy||!profileId} onChange={e=>setIncludeResumeContact(e.target.checked)}/> Include saved resume contact details</label><p className="muted">Include saved phones, city/region/country and LinkedIn, GitHub and portfolio links in this resume.</p>
           {tailorResume&&<ResumeFactSelection profileId={profileId} jobId={detail.id} jobFingerprint={detail.alignment_fingerprint||''} disabled={!!busy} choice={resumeSelection} onChange={setResumeSelection} onPreviewReady={setResumeAlignmentPreview}/>}
           {profileId&&<ResumePageFit key={`page-fit:${profileId}:${detail.id}`} profileId={profileId} jobId={detail.id} preview={pageFitPreview} generated={pageFitGenerated} busy={!!busy} error={pageFitError} onPreview={targetPages=>void previewResumePageFit(detail.id,targetPages)} onGenerate={previewId=>void generateReviewedPageFit(detail.id,previewId)}/>}
           {profileId&&<InterviewPreparationConnected key={`interview:${profileId}:${detail.id}`} profileId={profileId} jobId={detail.id} jobTitle={detail.title} companyName={detail.company}/>}
           {profileId&&detail.match&&<NetworkingOutreachConnected key={`outreach:${profileId}:${detail.id}`} profileId={profileId} jobId={detail.id} jobTitle={detail.title} companyName={detail.company}/>}
            <div className="two-col"><label>Cover letter length<select aria-label="Cover letter length" value={coverLetterLength} disabled={!!busy||!profileId} onChange={e=>setCoverLetterLength(e.target.value as typeof coverLetterLength)}><option value="VERY_SHORT">Very Short</option><option value="CONCISE">Concise</option><option value="NORMAL">Normal</option><option value="DETAILED">Detailed</option></select></label><label>Cover letter style<select aria-label="Cover letter style" value={coverLetterStyle} disabled={!!busy||!profileId} onChange={e=>setCoverLetterStyle(e.target.value as typeof coverLetterStyle)}>{['professional','warm','technical','direct','conversational','formal'].map(style=><option key={style} value={style}>{style[0].toUpperCase()+style.slice(1)}</option>)}</select></label></div>
            {profileId&&editor.id===profileId&&editor.version&&<ResumeStorySelection key={`resume-story:${profileId}:${editor.version}:${detail.id}`} profileId={profileId} profileVersion={editor.version} jobId={detail.id} jobTitle={detail.title} approvedFactIds={editor.facts.filter(eligible).map(fact=>fact.fact_id||fact.id)} api={api} onSelectionChange={storyIds=>{setResumeStorySelection(storyIds.length?{profileId,profileVersion:editor.version||'',jobId:detail.id,jobFingerprint:detail.alignment_fingerprint||'',storyIds}:null);setPageFitPreview(null);setPageFitGenerated(null);}}/>}
            {profileId&&editor.id===profileId&&editor.version&&<CoverLetterStorySelection key={`cover-letter-story:${profileId}:${editor.version}:${detail.id}`} profileId={profileId} profileVersion={editor.version} jobId={detail.id} jobTitle={detail.title} approvedFactIds={editor.facts.filter(eligible).map(fact=>fact.fact_id||fact.id)} api={api} onSelectionChange={storyIds=>setCoverLetterStorySelection(storyIds.length?{profileId,profileVersion:editor.version||'',jobId:detail.id,jobFingerprint:detail.alignment_fingerprint||'',storyIds}:null)}/>}
            {profileId&&editor.id===profileId&&editor.version&&detail.cover_letter_preview_fingerprint&&<CoverLetterReviewPreview key={`cover-letter-preview:${profileId}:${editor.version}:${detail.id}:${detail.cover_letter_preview_fingerprint}`} profileId={profileId} profileVersion={editor.version} jobId={detail.id} jobFingerprint={detail.cover_letter_preview_fingerprint} jobTitle={detail.title} company={detail.company} approvedFacts={editor.facts.filter(eligible)} api={api}/>}
           <p className="muted">The letter uses exact job details and only relevant approved facts. Style and length change the deterministic template; no AI text is added. Review the validated preview in Applications before using it. {detail.attributes.company_identity==='USER_ENTERED_UNVERIFIED'?'Employer name was entered manually and is unverified; check it against the saved source.':''}</p>
           {profileId&&<BrowserJobExtraction key={`browser-extraction:${profileId}:${detail.id}`} profileId={profileId} jobId={detail.id} busy={!!busy} onConfirm={captureReviewedBrowserJob}/>}
           <SourceValueEvidence resolution={detail.attributes.source_resolution} onPreparePreserved={!busy&&!!profileId&&detail.attributes.source_resolution?.route_review_required&&detail.attributes.source_resolution.preserved_route_id?()=>void action('Preparing with preserved route',()=>prepareJobRoute(detail,'THIS_ROUTE',detail.attributes.source_resolution?.preserved_route_id||undefined)):undefined}/>
          {!!profileId&&(detail.routes||[]).length>0&&<>
          <label>{applicationRoutePreference==='USER_CHOICE'?'Choose the application route for this job':'Choose a route preference for this employer'}
            <select aria-label="Choose the application route for this job" value={selectedApplicationRouteId} disabled={!!busy||!profileId}
              onChange={event=>setApplicationRouteSelection({profileId,jobId:detail.id,routeId:event.currentTarget.value})}>
              <option value="">{applicationRoutePreference==='USER_CHOICE'?'Select a route before preparing':'No preferred route saved'}</option>
              {(detail.routes||[]).map(route=>{const resolved=route.direct_employer_resolution?.status==='ATS_CANDIDATE_FOUND'?detail.routes?.find(candidate=>candidate.id===route.direct_employer_resolution?.candidate_route_ids[0]):undefined;const authority=route.authority||'UNKNOWN';const authorityLabel=authority.startsWith('VERIFIED_')?'verified identity evidence':authority==='TRUSTED_INTEGRATED_BOARD'?'trusted integrated board evidence':authority==='DIRECT_EMPLOYER'?'direct employer route':'route not verified';const requisitionLabel=authority==='VERIFIED_ATS'&&route.canonical_ats_identity?.requisition?` · Requisition ${route.canonical_ats_identity.requisition}`:'';return <option key={route.id} value={route.id}>{route.provider} · {route.tenant||'tenant unknown'}{requisitionLabel} · {authorityLabel}{route.preferred_by_profile?' · preferred for this employer':''}{resolved?` · same employer requisition has verified ATS route: ${resolved.provider} · ${resolved.tenant}`:''}</option>;})}
            </select>
            <span className="muted">MJobs preserves every known route. A saved preference affects only default ordering for this employer; a verified employer or ATS route keeps its evidence-based priority. This does not submit an application.</span>
          </label>
          <button type="button" className="quiet" disabled={!!busy||!selectedApplicationRouteId} onClick={()=>void action('Saving employer route preference',async()=>{
            const route=(detail.routes||[]).find(item=>item.id===selectedApplicationRouteId);
            if(!route)throw new Error('Choose a saved route before changing its preference.');
            await api(`/profiles/${encodeURIComponent(profileId)}/companies/${encodeURIComponent(detail.company_id)}/preferred-application-route`,{method:'PUT',body:JSON.stringify({route_id:route.id,preferred:!route.preferred_by_profile,request_id:crypto.randomUUID()})});
            const updated=await api<Job>('/jobs/'+encodeURIComponent(detail.id)+'?profile_id='+encodeURIComponent(profileId));
            setDetail(updated);
          })}>{(detail.routes||[]).some(route=>route.id===selectedApplicationRouteId&&route.preferred_by_profile)?'Clear employer route preference':'Prefer this route for this employer'}</button>
          </>}
          {(detail.routes||[]).filter(route=>route.authority==='AGGREGATOR').map(route=><ApplicationRouteDiscovery
            key={`${detail.id}:${route.id}:${profileId||''}:${editor.version||''}`} routeId={route.id} routeLabel={`${route.provider} · ${route.tenant||'tenant unknown'}`}
            profileId={profileId||undefined} jobId={detail.id}
            disabled={!!busy} onCheck={routeId=>api<ApplicationRouteDiscoveryResult>(
              `/jobs/${encodeURIComponent(detail.id)}/routes/${encodeURIComponent(routeId)}/resolve`, {method:'POST'})}
            onReadVerifiedRouteIntents={profileId&&editor.id===profileId&&editor.version?async routeId=>{
              const selectedProfile=profileId, selectedVersion=editor.version!, selectedJobId=detail.id, sequence=detailSequence.current;
              const isCurrent=()=>selectedProfile===profileRef.current&&sequence===detailSequence.current;
              if(!isCurrent())throw new Error('STALE_SCOPE');
              const receipts=await api<VerifiedRouteDiscoveryIntentReceipt[]>(
                `/profiles/${encodeURIComponent(selectedProfile)}/jobs/${encodeURIComponent(selectedJobId)}/routes/${encodeURIComponent(routeId)}/verified-route-discovery-intents?expected_profile_version=${encodeURIComponent(selectedVersion)}`,
              );
              if(!isCurrent()||!Array.isArray(receipts)||receipts.some(receipt=>receipt.profile_id!==selectedProfile
                ||receipt.profile_version!==selectedVersion||receipt.job_id!==selectedJobId||receipt.source_route_id!==routeId)){
                throw new Error('STALE_OR_FOREIGN_ROUTE_INTENT');
              }
              return receipts;
            }:undefined}
            onDiscoverBlockedAts={profileId&&editor.id===profileId&&editor.version?async routeId=>{
              const selectedProfile=profileId, selectedVersion=editor.version!, selectedJobId=detail.id, sequence=detailSequence.current;
              const isCurrent=()=>selectedProfile===profileRef.current&&sequence===detailSequence.current;
              if(!isCurrent())throw new Error('STALE_SCOPE');
              const receipt=await api<BlockedAtsDiscoveryReceipt>(
                `/profiles/${encodeURIComponent(selectedProfile)}/jobs/${encodeURIComponent(selectedJobId)}/routes/${encodeURIComponent(routeId)}/discover-blocked-ats`,
                {method:'POST', body:JSON.stringify({expected_profile_version:selectedVersion})},
              );
              if(!isCurrent()||receipt.profile_id!==selectedProfile||receipt.job_id!==selectedJobId||receipt.route_id!==routeId){
                throw new Error('STALE_OR_FOREIGN_RECEIPT');
              }
              return receipt;
            }:undefined}
            onSaveDestination={async (routeId,requestId)=>{
              const selectedProfile=profileId, selectedJobId=detail.id, sequence=detailSequence.current;
              const isCurrent=()=>selectedProfile===profileRef.current&&sequence===detailSequence.current;
              if(!isCurrent())throw new Error('STALE_SCOPE');
              try {
                const saveReceipt=await api<{verified_route_discovery_intent?:unknown}>(
                  `/jobs/${encodeURIComponent(selectedJobId)}/routes/${encodeURIComponent(routeId)}/save-verified-destination`,
                  {method:'POST',...(selectedProfile&&editor.id===selectedProfile&&editor.version?{body:JSON.stringify({profile_id:selectedProfile,expected_profile_version:editor.version,request_id:requestId})}:{})},
                );
                if(!isCurrent())throw new Error('STALE_SCOPE');
                const selectedVersion=editor.version;
                return await settleVerifiedDestinationSave({
                  rawIntent:saveReceipt.verified_route_discovery_intent as RouteSaveRawIntent,
                  canReadIntent:Boolean(selectedProfile&&editor.id===selectedProfile&&selectedVersion),
                  readIntent:requestId=>api<VerifiedRouteDiscoveryIntentReceipt>(
                    `/profiles/${encodeURIComponent(selectedProfile??'')}/verified-route-discovery-intents/${encodeURIComponent(requestId)}?expected_profile_version=${encodeURIComponent(selectedVersion??'')}`,
                  ),
                  matchesScope:intent=>intent.profile_id===selectedProfile&&intent.job_id===selectedJobId&&intent.source_route_id===routeId,
                  refreshJob:async()=>{
                    const profileQuery=selectedProfile?'?profile_id='+encodeURIComponent(selectedProfile):'';
                    const updated=await api<Job>('/jobs/'+encodeURIComponent(selectedJobId)+profileQuery);
                    if(isCurrent())setDetail(current=>isCurrent()&&current?.id===selectedJobId?updated:current);
                  },
                  isCurrent,
                });
              } catch(error) {
                if(isCurrent())throw error;
                throw new Error('STALE_SCOPE');
              }
            }}
            onApproveVerifiedRouteIntent={profileId&&editor.id===profileId&&editor.version?async (requestId,revision)=>{
              const selectedProfile=profileId, selectedVersion=editor.version!, selectedJobId=detail.id, sequence=detailSequence.current;
              const isCurrent=()=>selectedProfile===profileRef.current&&sequence===detailSequence.current;
              if(!isCurrent())throw new Error('STALE_SCOPE');
              await api(`/profiles/${encodeURIComponent(selectedProfile)}/verified-route-discovery-intents/${encodeURIComponent(requestId)}/approve`,
                {method:'POST',body:JSON.stringify({expected_profile_version:selectedVersion,revision})});
              if(!isCurrent())throw new Error('STALE_SCOPE');
              const receipt=await api<VerifiedRouteDiscoveryIntentReceipt>(`/profiles/${encodeURIComponent(selectedProfile)}/verified-route-discovery-intents/${encodeURIComponent(requestId)}?expected_profile_version=${encodeURIComponent(selectedVersion)}`);
              if(!isCurrent()||receipt.profile_id!==selectedProfile||receipt.job_id!==selectedJobId)throw new Error('STALE_OR_FOREIGN_ROUTE_INTENT');
              return receipt;
            }:undefined}
            onDismissVerifiedRouteIntent={profileId&&editor.id===profileId&&editor.version?async (requestId,revision)=>{
              const selectedProfile=profileId, selectedVersion=editor.version!, selectedJobId=detail.id, sequence=detailSequence.current;
              const isCurrent=()=>selectedProfile===profileRef.current&&sequence===detailSequence.current;
              if(!isCurrent())throw new Error('STALE_SCOPE');
              await api(`/profiles/${encodeURIComponent(selectedProfile)}/verified-route-discovery-intents/${encodeURIComponent(requestId)}/dismiss`,
                {method:'POST',body:JSON.stringify({expected_profile_version:selectedVersion,revision})});
              if(!isCurrent())throw new Error('STALE_SCOPE');
              const receipt=await api<VerifiedRouteDiscoveryIntentReceipt>(`/profiles/${encodeURIComponent(selectedProfile)}/verified-route-discovery-intents/${encodeURIComponent(requestId)}?expected_profile_version=${encodeURIComponent(selectedVersion)}`);
              if(!isCurrent()||receipt.profile_id!==selectedProfile||receipt.job_id!==selectedJobId)throw new Error('STALE_OR_FOREIGN_ROUTE_INTENT');
              return receipt;
            }:undefined}
            />)}
          <JobApplicationActions
            disabled={applicationActionsDisabled}
            directRouteAvailable={directRouteAvailable}
            distinctRouteCount={activeApplicationRoutePlan?.distinct_count||0}
            routePreference={applicationRoutePreference}
            selectedRouteId={selectedApplicationRouteId}
            routeReviewRequired={Boolean(detail.attributes.source_resolution?.route_review_required)}
            preservedRouteId={detail.attributes.source_resolution?.preserved_route_id||null}
            onPrepare={(routeMode,routeId)=>void action(
              routeMode==='ALL_DISTINCT'?'Preparing on distinct routes':
                routeMode==='EMPLOYER_SITE'?'Preparing for the direct employer route':
                  routeMode==='THIS_ROUTE'?'Preparing on the selected route':'Preparing factual documents',
              ()=>prepareJobRoute(detail,routeMode,routeId),
            )}/>
          {detail.attributes.source_type==='MANUAL_USER_ENTRY'&&!detail.postings?.some(p=>p.source==='manual'&&p.raw?.submitted_fields?.application_url)&&<p className="muted">Add an application URL before preparing documents. A job reference alone is not an application route.</p>}
          {!detail.attributes.fictional&&safeExternalHref(detail.application_url)&&(!detail.attributes.source_type||detail.postings?.some(p=>p.source!=='manual'||Boolean(p.raw?.submitted_fields?.application_url)))&&<><a className="button-link" href={safeExternalHref(detail.application_url)!} target="_blank" rel="noreferrer">Apply · open saved route ↗</a><p className="muted">Review and submit on the employer site yourself. MJobs does not submit applications.</p></>}
          <section className="job-detail-section" aria-label="Job description"><h3>Job description</h3><pre className="description" style={{whiteSpace:'pre-wrap',fontFamily:'inherit'}}>{detail.description||'No description supplied.'}</pre></section><section className="job-detail-section" aria-label="Source evidence"><h3>Source evidence</h3>{detail.postings?.map(p=><div className="provenance" key={p.source+p.source_job_id}><code>{p.source}</code><p>{p.source==='manual'?'Captured':'Fetched'} {stamp(p.fetched_at)}</p>{safeExternalHref(p.source_url)&&(p.source!=='manual'||p.raw?.submitted_fields?.reference_url)&&<p>Job reference: <a href={safeExternalHref(p.source_url)!} target="_blank" rel="noreferrer">Open Original ↗</a></p>}{safeExternalHref(p.application_url)&&(p.source!=='manual'||p.raw?.submitted_fields?.application_url)&&<p>Application route: <a href={safeExternalHref(p.application_url)!} target="_blank" rel="noreferrer">Open saved application link ↗</a></p>}{p.raw?.submitted_fields?.source_details&&<details><summary>Other user-entered source fields</summary><pre>{JSON.stringify(p.raw.submitted_fields.source_details,null,2)}</pre></details>}{p.snapshots.map(s=><small key={s.sha256}>SHA256 {s.sha256}</small>)}</div>)}</section>{profileId&&<JobDetailActivity key={`${profileId}:${detail.id}`} profileId={profileId} jobId={detail.id} applications={detail.application&&detail.application.profile_id===profileId&&detail.application.job_id===detail.id?[detail.application]:[]} refreshRevision={jobActivityRefreshRevision} client={jobDetailActivityClient} onOpenApplication={applicationId=>void showApp(applicationId).catch(error=>setError(String(error)))}/>}</>:<div className="empty-state"><h2>A closer look.</h2><p>Select an opportunity to see its description, source evidence, and match explanation.</p></div>}
        />
        <section className="jobs-secondary-tools" aria-label="Search tools and history">
          {profileId&&selectedSearchProfileId&&comparisonJobsScope&&<JobComparisonWorkspace
            key={comparisonJobsScope.sequence}
            profileId={profileId}
            searchProfileId={selectedSearchProfileId}
            availableJobs={jobs.filter(job=>job.match_score!==null).map(job=>({job_id:job.id,title:job.title,company:job.company}))}
            onCompare={async request=>{
              try {
                return await jobComparisonClient.compare(
                  request.profile_id,request.search_profile_id,request.job_ids,
                  comparisonJobsScope.membershipContext===undefined
                    ?{include_dismissed:showDismissed,include_blacklisted:showBlacklisted}:undefined,
                  comparisonJobsScope.membershipContext,
                );
              } catch(error) {
                if(error instanceof JobComparisonClientError&&error.kind==='STALE_VIEW'&&
                   comparisonJobsScope.sequence===jobsSequence.current&&
                   comparisonJobsScope.profileId===profileRef.current&&
                   comparisonJobsScope.queryKey===JSON.stringify(queryRef.current))
                  setComparisonRefreshScope({profileId:comparisonJobsScope.profileId,queryKey:comparisonJobsScope.queryKey});
                throw error;
              }
            }}
          />}
          {profileId&&<div id="saved-searches" className="jobs-save-search"><label>Saved search name<input aria-label="Saved search name" maxLength={200} value={savedJobSearchName} disabled={!!busy} onChange={event=>setSavedJobSearchName(event.target.value)} placeholder="Remote Python roles"/></label><Button type="button" variant="secondary" disabled={!!busy||!savedJobSearchName.trim()} onClick={()=>void saveCurrentJobFilters()}>Save current filters</Button></div>}
          {profileId&&<JobsManualCollection
            key={`jobs-collection:${profileId}:${selectedSearchProfileId}`}
            profileId={profileId}
            search={searchProfiles.filter(search=>search.id===selectedSearchProfileId&&search.profile_id===profileId)
              .map(search=>({id:search.id,profile_id:search.profile_id,name:search.name,enabled:search.enabled,source_ids:search.source_ids,view_only:isJobsFilterSnapshot(search)}))[0]||null}
            sources={sources.map(source=>({id:source.id,name:source.name,enabled:source.enabled,backoff_until:source.backoff_until}))}
            busy={!!busy}
            receipt={jobsCollectionReceipt}
            pendingIntents={collectionState.intents}
            storageUnavailable={collectionState.unavailable}
            onReceipt={setJobsCollectionReceipt}
            onReconcile={intent=>runSavedSearchCollection(intent,false)}
            onManageSources={()=>setTab('Sources')}
            onCollect={(search,source)=>collectSavedSearch(search,source.id)}
          />}
          {profileId&&selectedSearchProfileId&&<><JobPrefilter
            key={JSON.stringify([profileId, selectedSearchProfileId])}
            criteria={prefilterCriteria} disabled={!!busy} onChange={setPrefilterCriteria}
            onPreview={async criteria => {
              const result = await api<JobPrefilterResponse & {profile_id: string; search_profile_id: string}>(`/profiles/${encodeURIComponent(profileId)}/search-profiles/${encodeURIComponent(selectedSearchProfileId)}/cheap-prefilter-preview`,{method:'POST',body:JSON.stringify({criteria})});
              if (result.profile_id !== profileId || result.search_profile_id !== selectedSearchProfileId) {
                throw new Error('Preview response does not match the selected search profile.');
              }
              return result;
            }}
          /><div className="toolbar"><p className="muted">Save changes to make these inexpensive filters part of this search profile.</p><Button type="button" variant="secondary" disabled={!!busy} onClick={()=>void savePrefilterCriteria()}>Save title and keyword filters</Button></div><RoleScoringProfileEditor profileId={profileId} searchProfileId={selectedSearchProfileId} load={roleScoringProfileClient.load} save={roleScoringProfileClient.save} readback={roleScoringProfileClient.readback}/><EmployerSearchRules key={`${profileId}:${selectedSearchProfileId}`} criteria={employerCriteria} disabled={!!busy} onSave={criteria=>void saveEmployerCriteria(criteria)}/></>}
          {profileId&&<details className="jobs-disclosure">
            <summary>Recently viewed jobs</summary>
            <RecentlyViewedPanel key={profileId} profileId={profileId} refreshToken={viewsRevision} onOpenJob={jobId=>{void showJob(jobId).catch(error=>setError(String(error)));}}/>
          </details>}
          {profileId&&<details className="jobs-disclosure">
            <summary>Suggested job titles</summary>
            <SearchProfileSuggestions profiles={searchProfiles.filter(search=>search.profile_id===profileId).map(({id,name})=>({id,name}))} selectedProfileId={selectedSearchProfileId} onSelectProfile={selectSearchProfile} suggestions={titleSuggestionsLoading?[]:titleSuggestions} onAddTitle={addSuggestedTitle} loading={titleSuggestionsLoading} error={titleSuggestionsError} onRetry={()=>setTitleSuggestionsRefresh(value=>value+1)}/>
          </details>}
          {profileId&&<details className="jobs-disclosure">
            <summary>Preview Dice jobs</summary>
            <DiceSearchPreview key={profileId} profileId={profileId}/>
          </details>}
        </section>
      </div>}
  {contentTab==='Profile'&&<form onSubmit={e=>{e.preventDefault();if(profileId&&editor.id!==profileId)return;void action('Saving profile',async()=>{const clean={id:editor.id,name:editor.name,email:editor.email,...(editor.version?{expected_version:editor.version}:{}),contact:{...editor.contact,phones:cleanLines(editor.contact?.phones||[])},preferences:{...editor.preferences,desired_roles:cleanLines(editor.preferences?.desired_roles||[]),avoid_terms:cleanLines(editor.preferences?.avoid_terms||[])},facts:editor.facts.filter(f=>f.text.trim()).map(({id,kind,text,source,confidence,verified,user_approved})=>({id,kind,text,source,confidence,verified,user_approved})),answers:editor.answers.filter(a=>a.text.trim()).map(({id,question,text,source,confidence,verified,user_approved})=>({id,...(question?.trim()?{question:question.trim()}:{}),text,source,confidence,verified,user_approved}))};const shouldRescore=needsMatchRefresh(clean);await api('/profiles',{method:'PUT',body:JSON.stringify(clean)});const saved=await api<Profile>('/profiles/'+encodeURIComponent(editor.id));const normalized={...saved,contact:saved.contact||{},preferences:saved.preferences||{},facts:(saved.facts||[]).map(f=>({...f,id:f.fact_id||f.id}))};++profileListSequence.current;setProfiles(current=>current.some(profile=>profile.id===normalized.id)?current.map(profile=>profile.id===normalized.id?normalized:profile):[...current,normalized]);setEditor(normalized);profileBaselineRef.current=normalized;setProfileId(editor.id);if(shouldRescore&&clean.facts.some(eligible)){try{await queue('/matches',{profile_id:editor.id,request_id:crypto.randomUUID()});}catch{setNotice('Profile saved. Reusable answers saved; match refresh is unavailable. Your saved data is intact.');return;}}setNotice('Profile saved. Reusable answers saved. Substantive edits require fresh approval.');});}}>
        {!!profileId&&editor.id!==profileId&&<p role="status">Loading the selected profile before edits can be made.</p>}
        <fieldset className="profile-editor-gate" disabled={!!profileId&&editor.id!==profileId}>
        <section className="panel" data-first-run-anchor="create-profile"><h2>Contact details</h2><p className="muted">Name and email are required to save. Other fields are optional. Resume contact details are included only when you select that option.</p><div className="two-col"><label>Full name<input required maxLength={200} value={editor.name} onChange={e=>setEditor({...editor,name:e.target.value})}/></label><label>Email<input type="email" required maxLength={320} value={editor.email} onChange={e=>setEditor({...editor,email:e.target.value})}/></label></div><div className="two-col">{(['first_name','middle_name','last_name','preferred_name'] as const).map(key=><label key={key}>{key.replaceAll('_',' ')}<input value={editor.contact?.[key]||''} onChange={e=>setContact(key,e.target.value)}/></label>)}</div><label>Phone numbers (one per line)<textarea value={(editor.contact?.phones||[]).join('\n')} onChange={e=>setEditor({...editor,contact:{...editor.contact,phones:e.target.value.split('\n')}})}/></label><div className="two-col">{(['address_line1','address_line2','city','state','postal_code','country'] as const).map(key=><label key={key}>{key.replaceAll('_',' ')}<input value={editor.contact?.[key]||''} onChange={e=>setContact(key,e.target.value)}/></label>)}</div><div className="two-col">{(['linkedin','github','portfolio'] as const).map(key=><label key={key}>{key}<input type="url" value={editor.contact?.[key]||''} onChange={e=>setContact(key,e.target.value)}/></label>)}</div></section>
        <section className="panel" data-first-run-anchor="configure-location"><h2>Preferences</h2><p className="muted">Stored preferences are ready for future matching controls; they are not automatic search filters yet.</p><label>Desired roles (one per line)<textarea value={(editor.preferences?.desired_roles||[]).join('\n')} onChange={e=>setPreference('desired_roles',e.target.value.split('\n'))}/></label><label>Avoid terms in generated career content (one per line)<textarea maxLength={6149} value={(editor.preferences?.avoid_terms||[]).join('\n')} onChange={e=>setPreference('avoid_terms',e.target.value.split('\n'))}/><span className="muted">Whole terms are blocked in resumes, cover letters, and reviewed answer exports. Maximum 50 terms, 120 characters each.</span></label><div className="two-col"><label>Employment types<select multiple value={editor.preferences?.employment_types||[]} onChange={e=>setPreference('employment_types',Array.from(e.target.selectedOptions,e=>e.value))}>{['FULL_TIME','PART_TIME','CONTRACT','CONSULTING','PER_DIEM','TEMPORARY','INTERNSHIP'].map(v=><option key={v}>{v}</option>)}</select></label><label>Work arrangements<select multiple value={editor.preferences?.work_arrangements||[]} onChange={e=>setPreference('work_arrangements',Array.from(e.target.selectedOptions,e=>e.value))}>{['REMOTE','HYBRID','ON_SITE'].map(v=><option key={v}>{v}</option>)}</select></label></div><div className="two-col"><label>Shifts<select multiple value={editor.preferences?.shifts||[]} onChange={e=>setPreference('shifts',Array.from(e.target.selectedOptions,e=>e.value))}>{['DAY','EVENING','NIGHT','FLEXIBLE'].map(v=><option key={v}>{v}</option>)}</select></label><label>Travel preference<input value={editor.preferences?.travel_preference||''} onChange={e=>setPreference('travel_preference',e.target.value)}/></label></div><div className="two-col"><label>Salary expectations<input value={editor.preferences?.salary_expectations||''} onChange={e=>setPreference('salary_expectations',e.target.value)}/></label><label>Career goals<textarea value={editor.preferences?.career_goals||''} onChange={e=>setPreference('career_goals',e.target.value)}/></label></div><div className="two-col"><label>Maximum commute miles<input type="number" min="0" value={editor.preferences?.max_commute_miles??''} onChange={e=>setPreference('max_commute_miles',e.target.value===''?null:Number(e.target.value))}/></label><label>Maximum commute minutes<input type="number" min="0" value={editor.preferences?.max_commute_minutes??''} onChange={e=>setPreference('max_commute_minutes',e.target.value===''?null:Number(e.target.value))}/></label></div></section>
        <CompanyDiscoveryPolicy value={editor.preferences?.company_discovery||{}} onValueChange={policy=>setPreference('company_discovery',policy)} disabled={!!busy}/>
        <div data-first-run-anchor="configure-application-preferences"><ApplicationRoutePreference value={editor.preferences?.application_route_preference} onValueChange={preference=>setPreference('application_route_preference',preference)} disabled={!!busy}/></div>
        <section className="panel" aria-label="Local form preparation">
          <label><input type="checkbox" checked={editor.preferences?.form_preparation_enabled ?? true}
            disabled={!!busy} onChange={event=>setPreference('form_preparation_enabled',event.target.checked)}/>
            Prepare local rehearsal automatically</label>
        </section>
        <SensitiveAnswerPolicy value={editor.preferences?.sensitive_answer_policies||{}} onValueChange={policies=>setPreference('sensitive_answer_policies',policies)} disabled={!!busy}/>
        <section className="panel"><h2>Work authorization</h2><p>Optional, in your own words. These details do not approve application answers or authorize submission.</p><div className="two-col"><label>Work authorization details<input maxLength={300} value={editor.preferences?.work_authorization||''} onChange={e=>setPreference('work_authorization',e.target.value)}/></label><label>Sponsorship needs<select value={editor.preferences?.sponsorship_needs||'NOT_SPECIFIED'} onChange={e=>setPreference('sponsorship_needs',e.target.value)}><option value="NOT_SPECIFIED">Not specified</option><option value="REQUIRED">Sponsorship required</option><option value="NOT_REQUIRED">Sponsorship not required</option></select></label></div></section>
        <section className="panel" data-first-run-anchor="review-extracted-facts"><div className="toolbar"><div><h2>Career facts</h2><p>New or edited facts stay pending until you approve them or explicitly reject an incorrect extraction.</p></div><button type="button" onClick={()=>setEditor({...editor,facts:[...editor.facts,newFact()]})}>Add fact</button></div><CareerFactReviewReload stale={factRejectionError===FACT_REVIEW_VERSION_MISMATCH_MESSAGE} hasUnsavedDraft={hasUnsavedProfileDraft(editor,profileBaselineRef.current)} disabled={!!busy} onReload={()=>{const discardDraft=hasUnsavedProfileDraft(editor,profileBaselineRef.current);void action(discardDraft?'Discarding draft and reloading facts':'Reloading saved facts',()=>reloadSavedFactReview(discardDraft));}}/>{factRejectionError&&factRejectionError!==FACT_REVIEW_VERSION_MISMATCH_MESSAGE&&<p role="alert">{factRejectionError}</p>}{editor.facts.map((fact,i)=><fieldset className="fact" key={fact.id}><legend>Fact {i+1} <span className="tag">{eligible(fact)?'Eligible':currentFactReview(fact)?.review_status==='REJECTED'?'Rejected':'Pending'}</span></legend><div className="two-col"><label>Type<select value={fact.kind} onChange={e=>editFact(i,{kind:e.target.value})}>{['skill','summary','experience','responsibility','education','certification','project','accomplishment','technology_experience'].map(k=><option key={k}>{k}</option>)}</select></label><label>Confidence (0–100)<input type="number" min={0} max={100} required value={fact.confidence} onChange={e=>editFact(i,{confidence:Number(e.target.value)})}/></label></div><label>Fact text<textarea maxLength={10000} value={fact.text} onChange={e=>editFact(i,{text:e.target.value})}/></label><label>Evidence / source<input maxLength={1000} value={fact.source} onChange={e=>editFact(i,{source:e.target.value})}/></label><div className="approvals"><label><input type="checkbox" checked={fact.verified} onChange={e=>editFact(i,{verified:e.target.checked})}/> I verified this fact</label><label><input type="checkbox" checked={fact.user_approved} onChange={e=>editFact(i,{user_approved:e.target.checked})}/> I approve its use in documents</label><button type="button" className="quiet" onClick={()=>setEditor({...editor,facts:editor.facts.filter((_,index)=>index!==i)})}>Remove</button></div><CareerFactRejection review={currentFactReview(fact)} pending={!fact.verified&&!fact.user_approved} disabled={!!busy} onReject={()=>void action("Rejecting incorrect fact",()=>rejectCareerFact(fact))}/></fieldset>)}<p className="muted">Only sourced, verified, approved facts with confidence of at least 80 are included.</p><button className="primary" disabled={!!busy}>Save profile</button></section>
        <section className="panel"><div className="toolbar"><div><h2>Reusable application answers</h2><p>Matching methods only suggest saved answers. Any substantive edit resets approval.</p></div><button type="button" onClick={()=>setEditor({...editor,answers:[...editor.answers,newAnswer()]})}>Add answer</button></div>{editor.answers.map((answer,i)=><fieldset className="fact" key={answer.id}><legend>Answer {i+1} <span className="tag">{answer.verified&&answer.user_approved&&answer.confidence>=80&&answer.question?'Approved':'Pending'}</span></legend><label>Question this answer addresses<input maxLength={2000} value={answer.question||''} onChange={e=>editAnswer(i,{question:e.target.value})} placeholder="Exact employer question"/></label><label>Answer text<textarea maxLength={10000} value={answer.text} onChange={e=>editAnswer(i,{text:e.target.value})}/></label><div className="two-col"><label>Provenance<input maxLength={1000} value={answer.source} onChange={e=>editAnswer(i,{source:e.target.value})}/></label><label>Confidence (0–100)<input type="number" min={0} max={100} value={answer.confidence} onChange={e=>editAnswer(i,{confidence:Number(e.target.value)})}/></label></div><div className="approvals"><label><input type="checkbox" checked={answer.verified} onChange={e=>editAnswer(i,{verified:e.target.checked})}/> I reviewed and verified this answer</label><label><input type="checkbox" checked={answer.user_approved} onChange={e=>editAnswer(i,{user_approved:e.target.checked})}/> I approve exact reuse for this question</label><button type="button" className="quiet" onClick={()=>setEditor({...editor,answers:editor.answers.filter((_,index)=>index!==i)})}>Remove</button></div>{!answer.question&&<p className="muted">Legacy answer: retained for its original fictional test path, and unavailable for question matching until you provide its source question.</p>}</fieldset>)}<button className="primary" disabled={!!busy}>Save profile and answers</button></section>
        <div data-first-run-anchor="upload-resume"><ResumeLibrary key={editor.id} profileId={editor.id} saved={profileId===editor.id&&profiles.some(p=>p.id===editor.id)} resumes={editor.id===profileId?resumes:[]} busy={!!busy} action={action} onStored={rows=>{setResumes(rows);setNotice('Resume stored locally. Use Extract and review to populate your profile.');}} onApply={addExtraction}/></div>
        {operationMode==='FIXTURE'&&<section className="panel"><h2>Try the local demo</h2><p>Creates a separate fictional profile and two fictional jobs. It never overwrites your profile.</p><button type="button" disabled={!!busy} onClick={()=>void action('Loading fictional demo',demo)}>Load fictional demo</button></section>}
        </fieldset>
        {profileId===editor.id&&profiles.some(profile=>profile.id===editor.id)&&<SettingsTransfer profileId={profileId} busy={!!busy}
          onExport={async()=>JSON.stringify(await api<Record<string,unknown>>(`/profiles/${encodeURIComponent(profileId)}/settings/export`),null,2)}
          onImport={async(fileText)=>{
            let payload:unknown;
            try {payload=JSON.parse(fileText);} catch {return {ok:false,errorCode:'invalid_json'};}
            const result=await api<{imported_count:number}>(`/profiles/${encodeURIComponent(profileId)}/settings/import`,{method:'POST',body:JSON.stringify(payload)});
            await refresh(profileId);
            return {ok:true,importedCount:result.imported_count};
          }}/>}
      </form>}
      {contentTab==='Documents'&&<section id="documents" aria-label="Documents screen">
        <h2>Resumes and cover letters</h2>
        <p>Review saved versions, download or compare them, upload edited files as new revisions, and archive documents you no longer want active.</p>
        {!profileId?<p className="muted">Select or create a profile to view its documents.</p>:<>
          <DocumentLibrary key={'documents-'+profileId} profileId={profileId} saved={profiles.some(profile=>profile.id===profileId)}
            baseResumes={resumes} busy={!!busy} action={action}
            onBaseStored={async()=>{const rows=await api<{resumes:Resume[]}>('/profiles/'+encodeURIComponent(profileId)+'/resumes');if(profileId===profileRef.current)setResumes(rows.resumes);}}
            onEditApplication={editApplicationDocuments}/>
          <AtsResumeCompatibility key={'ats-compat:'+profileId} profileId={profileId} resumes={resumes} disabled={!!busy}/>
          <LinkedInProfileImport key={'linkedin-import-'+profileId} profileId={profileId}
            saved={profiles.some(profile=>profile.id===profileId)} busy={!!busy}/>
          {documentArchiveLoading&&<p role="status">Loading active and archived document revisions…</p>}
          {documentArchiveError&&<div role="alert" className="alert"><p>{documentArchiveError}</p><button type="button" disabled={documentArchiveLoading||documentArchiveBusy} onClick={()=>void loadDocumentArchive(profileId)}>Refresh document archive</button></div>}
          {(documentArchive.length>0||(!documentArchiveLoading&&!documentArchiveError))&&<DocumentArchive documents={documentArchive} busy={!!busy||documentArchiveBusy}
            onArchive={document=>void setDocumentArchived(document,true)} onRestore={document=>void setDocumentArchived(document,false)}/>}
        </>}
      </section>}
      {contentTab==='Profile'&&profileId&&editor.id===profileId&&<DataExport profileId={profileId} busy={!!busy}/>}
      {contentTab==='Profile'&&profileId&&editor.id===profileId&&<SheetsTrackerPreview profileId={profileId} busy={!!busy}/>}
      {contentTab==='Profile'&&<ProfileRestore profileId={profileId} onRestored={id=>{setProfileId(id);void refresh(id).catch(e=>setError(String(e)));setNotice('Profile recovered. Review the imported facts before using them.');}}/>}
      {contentTab==='Contacts'&&<>
        <ProfessionalContacts profileId={profileId}/>
        {profileId&&<ContactProposals profileId={profileId}/>}
      </>}
      {contentTab==='Career Stories'&&profileId&&editor.id===profileId&&<CareerStoryBankConnected
        key={`${profileId}:${editor.version||'unversioned'}`}
        profileId={profileId}
        facts={editor.facts}
        api={api}
      />}
      {contentTab==='Career Stories'&&profileId&&editor.id===profileId&&<ProfileSectionRecommendationsConnected
        key={`${profileId}:${editor.version||'unversioned'}:section-recommendations`}
        profileId={profileId}
        api={api}
      />}
      {contentTab==='Automation'&&<AutomationScreen
        profileId={profileId}
        busy={!!busy}
        schedulerReady={ready?.checks.scheduler??null}
        queueDepth={automationCounts?.profileId===profileId?automationCounts.queueDepth:null}
        pendingApplications={automationCounts?.profileId===profileId?automationCounts.pendingApplications:null}
        dailySubmissionCount={automationCounts?.profileId===profileId?automationCounts.dailySubmissionCount:null}
        countScope={profileId?'selected profile':'whole workspace'}
        externalSubmissionEnabled={automationSettings?.external_submission_enabled??null}
        limits={automationSettings?{hourly:automationSettings.submission_limits.hourly,daily:automationSettings.submission_limits.daily,company:automationSettings.submission_limits.company}:null}
        sourceSchedules={sources.map(source=>({id:source.id,name:source.name,enabled:source.enabled,intervalSeconds:source.poll_interval,status:source.health_status}))}
        savedSearchSchedules={searchProfiles.flatMap(search=>search.scheduler?[{id:search.id,name:search.name,enabled:search.enabled&&search.scheduler.enabled,intervalSeconds:search.scheduler.interval_seconds}]:[])}
        companySchedules={companySources.flatMap(source=>source.monitoring?[{id:source.id,companyName:source.company_name,enabled:source.enabled&&source.monitoring.enabled,intervalSeconds:source.monitoring.poll_interval,status:source.monitoring.status,nextDue:source.monitoring.next_due}]:[])}
        companySchedulesPagination={{
          pageRowCount: companySources.length,
          totalCount: companySourcesTotalCount,
          pageNumber: companySourcesPageNumber,
          hasMore: companySourcesHasMore,
          loading: companySourcesLoading,
          busy: !!busy,
          pageError: companySourcesError,
          canRetryPage: !!companySourcesFailedNavigation&&companySourcesFailedNavigation.profileId===profileId&&companySourcesFailedNavigation.fromPageNumber===companySourcesPageNumber,
          retryPageLabel: companySourcesFailedNavigation&&companySourcesFailedNavigation.pageNumber<companySourcesPageNumber?'Retry previous page':'Retry next page',
          onPreviousPage: ()=>void loadCompanySourcesPage(profileId,{cursor:companySourcesPageCursors.current[companySourcesPageNumber-2]??null,pageNumber:companySourcesPageNumber-1}),
          onNextPage: ()=>{if(companySourcesNextCursor)void loadCompanySourcesPage(profileId,{cursor:companySourcesNextCursor,pageNumber:companySourcesPageNumber+1});},
          onRetryPage: ()=>{if(companySourcesFailedNavigation)void loadCompanySourcesPage(profileId,{cursor:companySourcesFailedNavigation.cursor,pageNumber:companySourcesFailedNavigation.pageNumber});},
        }}
        onRefresh={()=>{void refresh().catch(error=>setError(String(error)));void readiness();}}
      />}
      {contentTab==='Sources'&&<>
        <div id="sources"><SourceRelationshipGraph profileId={profileId||null}/><SourceHealthDashboard globalSources={sources} companySources={companySources} companyPagination={{
          totalCount: companySourcesTotalCount,
          pageNumber: companySourcesPageNumber,
          hasMore: companySourcesHasMore,
          loading: companySourcesLoading,
          busy: !!busy,
          pageError: companySourcesError,
          canRetryPage: !!companySourcesFailedNavigation&&companySourcesFailedNavigation.profileId===profileId&&companySourcesFailedNavigation.fromPageNumber===companySourcesPageNumber,
          retryPageLabel: companySourcesFailedNavigation&&companySourcesFailedNavigation.pageNumber<companySourcesPageNumber?'Retry previous page':'Retry next page',
          onPreviousPage: ()=>void loadCompanySourcesPage(profileId,{cursor:companySourcesPageCursors.current[companySourcesPageNumber-2]??null,pageNumber:companySourcesPageNumber-1}),
          onNextPage: ()=>{if(companySourcesNextCursor)void loadCompanySourcesPage(profileId,{cursor:companySourcesNextCursor,pageNumber:companySourcesPageNumber+1});},
          onRetryPage: ()=>{if(companySourcesFailedNavigation)void loadCompanySourcesPage(profileId,{cursor:companySourcesFailedNavigation.cursor,pageNumber:companySourcesFailedNavigation.pageNumber});},
        }}/></div>
        <div id="companies"><CompanySources rows={companySources} busy={!!busy} loading={companySourcesLoading}
          profileSelected={!!profileId} selectedProfileId={profileId || null}
          totalCount={companySourcesTotalCount} pageNumber={companySourcesPageNumber} hasMore={companySourcesHasMore}
          pageError={companySourcesError}
          canRetryPage={!!companySourcesFailedNavigation&&companySourcesFailedNavigation.profileId===profileId&&companySourcesFailedNavigation.fromPageNumber===companySourcesPageNumber}
          retryPageLabel={companySourcesFailedNavigation&&companySourcesFailedNavigation.pageNumber<companySourcesPageNumber?'Retry previous page':'Retry next page'}
          onPreviousPage={()=>void loadCompanySourcesPage(profileId,{cursor:companySourcesPageCursors.current[companySourcesPageNumber-2]??null,pageNumber:companySourcesPageNumber-1})}
          onNextPage={()=>{if(companySourcesNextCursor)void loadCompanySourcesPage(profileId,{cursor:companySourcesNextCursor,pageNumber:companySourcesPageNumber+1});}}
          onRetryPage={()=>{if(companySourcesFailedNavigation)void loadCompanySourcesPage(profileId,{cursor:companySourcesFailedNavigation.cursor,pageNumber:companySourcesFailedNavigation.pageNumber});}}
          onMonitor={(row,interval)=>action('Saving source monitoring',async()=>{
            if(companySourcesLoadingRef.current||(row.profile_id??null)!==(profileRef.current||null))return;
            await api('/company-sources/'+encodeURIComponent(row.id)+'/monitoring',{method:'PUT',body:JSON.stringify({source_version:row.source_version,revision:row.monitoring?.revision||0,poll_interval:interval})});
            setNotice('Monitoring saved. Automatic checks use enabled search profiles covering all sources.');
          })}
          onRun={row=>action('Refreshing employer source',async()=>{
            if(companySourcesLoadingRef.current||(row.profile_id??null)!==(profileRef.current||null))return;
            try {await queue('/company-sources/'+encodeURIComponent(row.id)+'/refresh',{profile_id:profileRef.current});}
            finally {await refresh(profileRef.current);}
          })}
          onRediscover={async(row,requestId)=>{
            const selectedProfile=profileRef.current;
            if(busy||companySourcesLoadingRef.current||!selectedProfile||selectedProfile!==row.profile_id)return false;
            setBusy('Rediscovering monitored source');setError('');setNotice('');
            try {
              await api('/company-sources/'+encodeURIComponent(row.id)+'/rediscover',{method:'POST',body:JSON.stringify({
                profile_id:selectedProfile,source_version:row.source_version,monitoring_revision:row.monitoring?.revision,request_id:requestId,
              })});
              if(profileRef.current!==selectedProfile)return true;
              setNotice('Rediscovery queued. The saved source remains active until you review any proposed replacement.');
              await refresh(selectedProfile);
              return true;
            } catch(error) {
              if(profileRef.current===selectedProfile)setError(error instanceof Error?error.message:String(error));
              return false;
            } finally {setBusy('');setActiveOp('');}
          }}
        onSet={async(row,control,value)=>{
          if(companySourcesLoadingRef.current||(row.profile_id??null)!==(profileRef.current||null))return;
          await action('Updating company source',async()=>{
            const field=control==='pin'?'pinned':control==='watch'?'watched':'enabled';
            await api('/company-sources/'+encodeURIComponent(row.id)+'/'+control,{method:'PUT',body:JSON.stringify({[field]:value})});
            setNotice('Company source preference saved.');
          });
        }}/></div>
        <section className="panel" aria-label="Discovered source candidates"><div className="toolbar"><div><h2>Discovered source candidates</h2><p>Review sites recorded from your captures. Recording a site does not inspect it, enable collection, or confirm it is a supported job source.</p></div><span className="tag">{sourceCandidates.length} saved</span></div>
          <form aria-label="Report a source site" onSubmit={event=>{event.preventDefault();void reportSourceCandidate();}}>
            <p className="muted">Know the site but not the job title or employer? Record the URL and optional reported origin; MJobs will not open it.</p>
            <div className="two-col"><label>Source site URL<input aria-label="Source site URL" type="url" maxLength={2000} required disabled={!!busy||!profileId} value={sourceReportUrl} onChange={event=>setSourceReportUrl(event.target.value)}/></label><label>Reported discovery origin<input aria-label="Reported discovery origin for source site" maxLength={253} disabled={!!busy||!profileId} value={sourceReportOrigin} onChange={event=>setSourceReportOrigin(event.target.value)} placeholder="For example, LinkedIn"/></label></div>
            <button className="primary" disabled={!!busy||!profileId||!sourceReportUrl.trim()}>Record source URL</button>
          </form>
          <SourceCandidateReviewPanel profileId={profileId||null} client={sourceCandidateReviewClient}
            refreshToken={sourceCandidates.map(candidate=>`${candidate.id}:${candidate.last_seen_at}:${candidate.state}`).join('|')}
            onOpenJob={jobId=>{setTab('Jobs');void showJob(jobId).catch(error=>setError(String(error)));}}
            onOpenApplication={applicationId=>{void showApp(applicationId).catch(error=>setError(String(error)));}}/>
          <p className="safety">Review status is not collection authorization. No source is enabled by capture or review.</p>
        </section>
        {operationMode==='PERSONAL'&&<CompanyDiscoveryRequests rows={discoveryRequests} busy={!!busy||companyRequestsLoading} loading={companyRequestsLoading}
          onReview={(row,website,confirmCompanyIdentity)=>action('Reviewing company website',async()=>{
            try {await queue('/company-discovery/requests/'+encodeURIComponent(row.id)+'/review',{website:website.trim(),revision:row.revision,confirm_company_identity:confirmCompanyIdentity});}
            finally {await refresh(profileRef.current);}
          })}
          onDismiss={row=>action('Dismissing company request',async()=>{
            await api('/company-discovery/requests/'+encodeURIComponent(row.id)+'/dismiss',{method:'POST',body:JSON.stringify({revision:row.revision})});
            setNotice('Company discovery request dismissed.');
          })}/>}
        {operationMode==='PERSONAL'&&<CompanyDiscovery profileId={profileId||null} busy={!!busy} onDiscover={(selectedProfileId,companyName,companyWebsite)=>action('Discovering company jobs',()=>discoverCompany(selectedProfileId,companyName,companyWebsite))}/>}
        <section className="panel">
          <h2>Public job sources</h2>
          <p>Reads supported public job listings. Greenhouse uses an employer board token; Lever uses its company site name and global or Europe region. Remotive, RemoteOK, and We Work Remotely use one global feed each. Arbeitnow reads the latest page of a Europe-focused public feed; coverage is incomplete and remote labels do not confirm country eligibility. USAJOBS reads up to 25 recent federal IT announcements opened in the last seven calendar days; it does not cover every government job. Source policies and provider cooldowns apply to every collection. Aggregator listings are discovery evidence; they do not verify an employer’s application provider. No login or application submission is performed.</p>
          <form onSubmit={e=>{e.preventDefault();void action('Saving source',async()=>{
            await api('/sources',{method:'PUT',body:JSON.stringify({provider:sourceProvider,tenant:sourceProvider==='lever'?`${leverRegion}:${tenant}`:sourceProvider==='greenhouse'?tenant:'default',enabled:true,poll_interval:sourceIntervalMinutes*60,concurrency:sourceConcurrency,request_timeout:sourceTimeout,rate_limit:sourceProvider==='yubhub'?Math.min(sourceRate,30):sourceRate,jitter_seconds:sourceJitter})});
            setTenant('');setNotice('Source saved. Create a search profile below to enable scheduled discovery.');
          });}}>
            <div className="source-add" data-first-run-anchor="enable-sources">
              <label>Source provider<select aria-label="Source provider" value={sourceProvider} onChange={e=>selectSourceProvider(e.target.value)}><option value="greenhouse">Greenhouse employer board</option><option value="lever">Lever employer board</option><option value="remotive">Remotive</option><option value="remoteok">RemoteOK</option><option value="wwr">We Work Remotely</option><option value="arbeitnow">Arbeitnow (Europe)</option><option value="usajobs">USAJOBS (recent federal IT)</option><option value="yubhub">YubHub public backend jobs</option></select></label>
              {sourceProvider==='lever'&&<><label>Lever region<select aria-label="Lever region" value={leverRegion} onChange={e=>setLeverRegion(e.target.value)}><option value="global">Global</option><option value="eu">Europe</option></select></label><label>Lever site<input required pattern="[A-Za-z0-9][A-Za-z0-9_-]{0,79}" value={tenant} onChange={e=>setTenant(e.target.value)} placeholder="Company site name from its Lever URL"/></label></>}
              {sourceProvider==='greenhouse'&&<label>Board token<input required pattern="[A-Za-z0-9][A-Za-z0-9_-]{0,79}" value={tenant} onChange={e=>setTenant(e.target.value)} placeholder="e.g. greenhouse"/></label>}
              <label>Interval (minutes)<input type="number" min={5} max={10080} required value={sourceIntervalMinutes} onChange={e=>setSourceIntervalMinutes(Number(e.target.value))}/></label>
              <button disabled={!!busy}>{['greenhouse','lever'].includes(sourceProvider)?'Add board':'Add source'}</button>
            </div>
            <div className="two-col">
              <label>Request timeout (seconds)<input type="number" min={2} max={60} value={sourceTimeout} onChange={e=>setSourceTimeout(Number(e.target.value))}/></label>
              <label>Rate limit (requests/minute)<input type="number" min={1} max={sourceProvider==='yubhub'?30:600} value={sourceRate} onChange={e=>setSourceRate(Math.min(Number(e.target.value),sourceProvider==='yubhub'?30:600))}/></label>
              <label>Source concurrency<input type="number" min={1} max={8} value={sourceConcurrency} onChange={e=>setSourceConcurrency(Number(e.target.value))}/></label>
              <label>Schedule jitter (seconds)<input type="number" min={0} max={300} value={sourceJitter} onChange={e=>setSourceJitter(Number(e.target.value))}/></label>
            </div>
          </form>
        </section>
        {sources.map(source=><section className="panel" key={source.id}>
          <div className="toolbar"><div><h2>{source.name}</h2><p>{source.provider} / {source.tenant} · {source.jobs_seen} jobs collected</p></div><span className="tag">{source.enabled?source.health_status:'DISABLED'}</span></div>
          <p>{source.strategy} · every {source.poll_interval/60} minutes · timeout {source.request_timeout}s · rate {source.rate_limit}/min · concurrency {source.concurrency} · jitter ≤ {source.jitter_seconds}s</p>
          <p className="muted">Capabilities: {source.capabilities?.capabilities?.join(', ')||'Not declared'}</p>
          {source.provider==='arbeitnow'&&<p><a href="https://www.arbeitnow.com/" target="_blank" rel="noopener noreferrer">Jobs supplied by Arbeitnow</a>. Latest public page only; coverage is incomplete. Remote labels do not confirm country eligibility.</p>}
          {source.provider==='usajobs'&&<p><a href="https://www.usajobs.gov/" target="_blank" rel="noopener noreferrer">USAJOBS federal announcements</a>. Unofficial MJobs integration; not operated or endorsed by OPM. Recent federal IT jobs only: up to 25 announcements from a seven-day opening window. Coverage is incomplete. Telework eligibility does not establish fully remote work.</p>}
          {source.provider==='yubhub'&&<p><a href="https://yubhub.co" target="_blank" rel="noopener noreferrer">Data by YubHub</a>. Fixed public search for up to 10 US remote backend engineering jobs. No login, employer verification, or application submission.</p>}
          <p>Last success: {stamp(source.last_success)}</p>
          {source.backoff_until&&<p className="alert">Backoff until {stamp(source.backoff_until)}: {source.last_error}</p>}
          <button disabled={!!busy||!profileId||!source.enabled} onClick={()=>void action('Collecting public jobs',async()=>{await queue('/sources/'+source.id+'/collect',request());setTab('Jobs');})}>Collect now</button>{' '}
          <button className="quiet" disabled={!!busy} onClick={()=>void action('Updating source',async()=>{await api('/sources',{method:'PUT',body:JSON.stringify({provider:source.provider,tenant:source.tenant,enabled:!source.enabled,poll_interval:source.poll_interval,concurrency:source.concurrency,request_timeout:source.request_timeout,rate_limit:source.rate_limit,jitter_seconds:source.jitter_seconds})});})}>{source.enabled?'Disable':'Enable'}</button>
        </section>)}
        <section className="panel">
          <div className="toolbar"><div><h2 id="automation" data-first-run-anchor="configure-desired-jobs">Scheduled search profiles</h2><p>Profiles are data-driven. The scheduler evaluates each enabled source independently and queues durable discovery work when it is due.</p></div><span className="tag">{searchProfiles.length} saved</span></div>
          {collectionState.unavailable&&<p role="alert">{COLLECTION_STORAGE_ERROR}</p>}
          {collectionState.intents.some(intent=>intent.profile_id!==profileId)&&<p role="status">Another profile has an unresolved collection. Select that profile to reconcile its original request before collecting again.</p>}
          {collectionState.intents.filter(intent=>intent.profile_id===profileId).map(intent=><div role="status" aria-label="Unresolved saved-search collection" key={collectionStorageKey(intent)}>
            <p>A collection for {searchProfiles.find(search=>search.id===intent.search_profile_id)?.name||'a saved search'} from {sources.find(source=>source.id===intent.source_id)?.name||'its saved source'} is unresolved. Reconcile its original request before starting another collection. Reconciliation only reads saved status.</p>
            <button type="button" disabled={!!busy} onClick={()=>void runSavedSearchCollection(intent,false)}>Reconcile collection</button>
          </div>)}
          {!profileId?<p className="muted">Select or create a career profile before adding a scheduled search.</p>:<form onSubmit={e=>{e.preventDefault();void action(editingSearchId?'Updating search profile':'Saving search profile',async()=>{
            const selected=searchProfiles.find(search=>search.id===editingSearchId&&search.profile_id===profileId);
            const existingTitles=selected?.criteria.include_titles;
            const titles=existingTitles&&searchTitles===existingTitles.join('\n')
              ?existingTitles:searchTitles.split(/[\n,]+/).map(value=>value.trim()).filter(Boolean);
            const residenceState=canUseSearchResidenceState?searchRemoteResidenceState.trim().toUpperCase()||null:null;
            const employmentTypes=selected&&searchEmployment===(selected.criteria.employment_types[0]||'')
              ?selected.criteria.employment_types:searchEmployment?[searchEmployment]:[];
            const states=searchStates.split(/[\n,]+/).map(value=>value.trim().toUpperCase()).filter(Boolean);
            const cities=searchCities.split(/[\n,]+/).map(value=>value.trim()).filter(Boolean);
            const savedCriteria={include_titles:titles,optional_skills:searchOptionalSkills,remote:searchRemote,employment_types:employmentTypes,remote_residence_state:residenceState,states,cities,work_arrangements:searchWorkArrangements};
            const creationDefaults=selected?{}:{enabled:true,scheduler:savedSearchSchedulerPayload(savedSearchScheduleValue())};
            if(editingSearchId&&!selected)throw new Error('Reload the saved search before updating it.');
            if(!campaignConfiguration)throw new Error('The saved campaign configuration could not be read.');
            const campaignFields=!selected||currentCampaignOverride?{campaign_configuration:campaignConfiguration}:{};
            const sourceIds=searchSource==='all'?[]:searchSource==='preserve'?selected?.source_ids||[]:[searchSource];
            await api('/search-profiles',{method:'PUT',body:JSON.stringify({id:selected?.id||crypto.randomUUID(),profile_id:profileId,name:searchName,...savedCriteria,source_ids:sourceIds,...creationDefaults,...campaignFields})});
            if(profileRef.current!==profileId)return;
            setCampaignOverride(null);
            setSearchName('');setSearchTitles('');setSearchOptionalSkills([]);setSearchRemote('ANY');setSearchEmployment('FULL_TIME');setSearchRemoteResidenceState('');setSearchStates('');setSearchCities('');setSearchWorkArrangements([]);setSearchSource('all');setEditingSearchId('');setNotice(selected?`Updated ${searchName}.`:'Search saved. Its schedule is off until you enable it on the saved search.');
          });}}>
            <SearchProfileSeed disabled={!!busy} onApply={applySearchProfileSeed}/>
            <TechnologySkillSeed values={searchOptionalSkills} disabled={!!busy} onChange={setSearchOptionalSkills}/>
            <div className="two-col">
              <label>Search name<input required maxLength={200} value={searchName} onChange={e=>setSearchName(e.target.value)} placeholder="Remote IT / Infrastructure"/></label>
              <label>Source<select value={searchSource} onChange={e=>setSearchSource(e.target.value)}>{searchSource==='preserve'&&<option value="preserve">Keep selected sources</option>}<option value="all">All enabled sources</option>{sources.map(source=><option key={source.id} value={source.id}>{source.name}</option>)}</select></label>
              <label>Remote preference<select value={searchRemote} onChange={e=>setSearchRemote(e.target.value as 'ANY'|'REQUIRED'|'EXCLUDED')}><option value="ANY">Any</option><option value="REQUIRED">Remote required</option><option value="EXCLUDED">Exclude remote</option></select></label>
              <label>Employment type<select value={searchEmployment} onChange={e=>setSearchEmployment(e.target.value)}><option value="">Any</option><option value="FULL_TIME">Full-time</option><option value="PART_TIME">Part-time</option><option value="CONTRACT">Contract</option><option value="CONTRACT_TO_HIRE">Contract-to-hire</option><option value="TEMPORARY">Temporary</option><option value="INTERNSHIP">Internship</option><option value="OTHER">Other</option></select></label>
            </div>
            <label>Include titles<textarea required={!editingSearchId} value={searchTitles} onChange={e=>setSearchTitles(e.target.value)} placeholder={"System Administrator\nInfrastructure Engineer\nNOC Engineer"}/></label>
            {canUseSearchResidenceState&&<label>Remote work must allow this US state<input aria-label="Remote work eligible state" value={searchRemoteResidenceState} maxLength={2} onChange={e=>setSearchRemoteResidenceState(e.target.value.toUpperCase())} placeholder="OK"/><span className="muted">Leave blank when eligibility is unknown.</span></label>}
            <label>Allowed states<textarea aria-label="Allowed states" value={searchStates} onChange={e=>setSearchStates(e.target.value)} placeholder="OK\nTX"/></label>
            <label>Allowed cities<textarea aria-label="Allowed cities" value={searchCities} onChange={e=>setSearchCities(e.target.value)} placeholder="Durant\nDenison\nSherman"/></label>
            <fieldset><legend>Work arrangement</legend>{(['REMOTE','HYBRID','ONSITE'] as const).map(value=><label key={value}><input type="checkbox" checked={searchWorkArrangements.includes(value)} onChange={e=>setSearchWorkArrangements(current=>e.target.checked?[...current,value]:current.filter(item=>item!==value))}/>{value==='REMOTE'?'Remote':value==='HYBRID'?'Hybrid':'On-site'}</label>)}</fieldset>
            {campaignConfiguration?<CampaignConfigurationEditor value={campaignConfiguration} disabled={!!busy} onChange={value=>setCampaignOverride({profileId,searchId:editingSearchId,value})}/>:<p role="status">The saved campaign configuration is unavailable. Reload it before updating this search.</p>}
            <button disabled={!!busy||!campaignConfiguration}>{editingSearchId?'Update search':'Save search'}</button>{editingSearchId&&<button type="button" className="quiet" disabled={!!busy} onClick={()=>{setEditingSearchId('');setCampaignOverride(null);setSearchName('');setSearchTitles('');setSearchOptionalSkills([]);setSearchRemote('ANY');setSearchEmployment('FULL_TIME');setSearchRemoteResidenceState('');setSearchStates('');setSearchCities('');setSearchWorkArrangements([]);setSearchSource('all');}}>Cancel editing</button>}
            {sources.length===0&&<p className="muted">No sources enrolled yet. Save this search now and add sources next; scheduled discovery stays off.</p>}
          </form>}
          {searchProfiles.map(search=>{
            const viewOnly=isJobsFilterSnapshot(search);
            const savedSchedule=savedSearchScheduleValue(search.scheduler||search.criteria.scheduler);
            const schedule=searchScheduleDrafts[search.id]||savedSchedule;
            const collectionSources=enabledSourcesForSearch(search,sources);
            const selectedCollectionSourceId=searchCollectionSourceIds[search.id]||'';
            const collectionSource=sourceForSearchCollection(search,sources,profileId,selectedCollectionSourceId);
            const collectionBackedOff=!!collectionSource&&sourceCollectionBackedOff(collectionSource);
            const collectionUnavailableMessage=!search.enabled?'Resume this search to collect jobs with it.'
              :search.profile_id!==profileId?'Select this search’s career profile before collecting.'
              :!sources.some(source=>source.enabled)?'No enabled sources are enrolled. Enable an enrolled source in Sources, then try again.'
              :!collectionSources.length?'No enabled source is allowed by this search. Enable one of its selected sources or edit the saved source selection.'
              :collectionSources.length>1&&!collectionSource?'Choose an enabled source for this search.':'';
            return <div className="document" key={search.id}>
            <div className="toolbar"><div><strong>{search.name}</strong><p>{search.criteria.include_titles.join(', ')||'Any title'} · remote {search.criteria.remote.toLowerCase()} · {search.criteria.employment_types.join(', ')||'any employment type'}</p></div><span className="tag">{viewOnly?'View only':search.enabled?'Search enabled':'Search paused'}</span></div>
            {(search.criteria.remote_residence_state||search.criteria.cities?.length||search.criteria.states?.length)&&<p className="muted">{search.criteria.remote_residence_state?`Remote eligibility: ${search.criteria.remote_residence_state}`:''}{search.criteria.cities?.length?` · Cities: ${search.criteria.cities.join(', ')}`:''}{search.criteria.states?.length?` · States: ${search.criteria.states.join(', ')}`:''}</p>}
            {(search.criteria.optional_skills?.length||0)>0&&<p className="muted">Optional technology preferences: {displayTechnologySkillPreferences(search.criteria.optional_skills).join(', ')}</p>}
            {viewOnly?<p className="muted">Shows jobs already in this workspace.</p>:<>
            <p className="muted">{search.source_ids.length?(search.source_ids.length+' selected source(s)'):'All enabled sources'} · updated {stamp(search.updated_at)}</p>
            {collectionSources.length>1&&<label>Collection source for {search.name}<select aria-label={`Collection source for ${search.name}`} value={selectedCollectionSourceId} disabled={!!busy||!search.enabled||search.profile_id!==profileId} onChange={event=>{const sourceId=event.currentTarget.value;setSearchCollectionSourceIds(current=>({...current,[search.id]:sourceId}));}}><option value="">Choose a source</option>{collectionSources.map(source=><option key={source.id} value={source.id}>{source.name}</option>)}</select></label>}
            {collectionUnavailableMessage&&<p className="muted" role="status">{collectionUnavailableMessage}</p>}
            {collectionBackedOff&&<p role="status">This source is in backoff. Wait before collecting again.</p>}
            <button type="button" disabled={!!busy||!profileId||!search.enabled||search.profile_id!==profileId||!collectionSource||collectionBackedOff||collectionState.unavailable||collectionState.intents.length>0} onClick={()=>{if(collectionSource)void collectSavedSearch(search,collectionSource.id);}}>{collectionSource?`Collect ${search.name} from ${collectionSource.name}`:'Collect for this search'}</button>
            </>}
            <button type="button" className="quiet" disabled={!!busy} onClick={()=>editSavedSearch(search)}>Edit search</button>
            {!viewOnly&&<>
            <button type="button" className="quiet" disabled={!!busy} onClick={()=>void action(search.enabled?'Pausing search':'Resuming search',async()=>{await api('/search-profiles',{method:'PUT',body:JSON.stringify({id:search.id,profile_id:search.profile_id,name:search.name,enabled:!search.enabled})});})}>{search.enabled?'Pause search':'Resume search'}</button>
            {search.profile_id===profileId&&<button type="button" className="quiet" aria-label={`Delete saved search ${search.name}`} disabled={!!busy} onClick={()=>void deleteSavedSearch(search)}>Delete search</button>}
            <SavedSearchSchedule searchName={search.name} enabled={schedule.enabled} interval={schedule.interval} window={schedule.window} disabled={!!busy} onChange={next=>updateSearchScheduleDraft(search.id,savedSchedule,next)}/>
            {searchScheduleDrafts[search.id]&&<button type="button" disabled={!!busy||!!schedule.window&&!isValidSavedSearchScheduleWindow(schedule.window)} onClick={()=>void action('Saving saved-search schedule',async()=>{
              const latestSchedule=searchScheduleDraftsRef.current[search.id]||schedule;
              if(latestSchedule.window&&!isValidSavedSearchScheduleWindow(latestSchedule.window))throw new Error('Enter a valid time zone, complete local times, and different start and end times before saving.');
              await api('/search-profiles',{method:'PUT',body:JSON.stringify({id:search.id,profile_id:search.profile_id,name:search.name,scheduler:savedSearchSchedulerPayload(latestSchedule)})});
            })}>Save schedule</button>}
            </>}
          </div>})}
          <CampaignAnalytics key={`campaigns:${profileId}`} profileId={profileId}/>
        </section>
        {operationMode==='FIXTURE'&&<section className="panel"><h2>Fictional local source</h2><p>Collect fictional jobs for your saved profile to test document preparation, dry-run, mock confirmation and tracking without contacting an employer.</p>{!activeSearchViewOnly&&<button type="button" disabled={!!busy||!profileId} onClick={()=>void action('Collecting local fixture jobs',collectLocalFixtureJobs)}>Collect local fixture jobs</button>}<p>The demo creates a separate fictional profile.</p><button disabled={!!busy} onClick={()=>void action('Loading fictional demo',demo)}>Load fictional demo</button></section>}
      </>}
      {contentTab==='Applications'&&<><PipelineWorkbench profileId={profileId} onOpenApplication={id=>void showApp(id).catch(e=>setError(String(e)))}/><section className="panel" aria-label="Record external application"><h2>Log an application completed outside MJobs</h2><p>This records what you report. MJobs does not open the employer site, submit anything, or verify the employer received it.</p><label>Company<input aria-label="External application company" maxLength={200} value={externalCompany} disabled={!!busy} onChange={event=>{externalCaptureRequestId.current=crypto.randomUUID();setExternalCompany(event.target.value);}}/></label><label>Job title<input aria-label="External application title" maxLength={500} value={externalTitle} disabled={!!busy} onChange={event=>{externalCaptureRequestId.current=crypto.randomUUID();setExternalTitle(event.target.value);}}/></label><label>Application URL (needed when no matching job exists)<input aria-label="External application URL" type="url" maxLength={2000} value={externalUrl} disabled={!!busy} onChange={event=>{externalCaptureRequestId.current=crypto.randomUUID();setExternalUrl(event.target.value);}}/></label><div className="two-col"><label>Reported discovery origin<input aria-label="Reported discovery origin" maxLength={253} value={externalOrigin} disabled={!!busy} onChange={event=>{externalCaptureRequestId.current=crypto.randomUUID();setExternalOrigin(event.target.value);}} placeholder="For example, LinkedIn"/></label><label>Source URL, if known<input aria-label="External application source URL" type="url" maxLength={2000} value={externalSourceUrl} disabled={!!busy} onChange={event=>{externalCaptureRequestId.current=crypto.randomUUID();setExternalSourceUrl(event.target.value);}}/></label></div><label>Application source<select aria-label="External application source" value={externalSource} disabled={!!busy} onChange={event=>{externalCaptureRequestId.current=crypto.randomUUID();setExternalSource(event.target.value as 'MANUAL'|'REFERRAL'|'BROWSER'|'OTHER');}}><option value="MANUAL">Manual</option><option value="REFERRAL">Referral</option><option value="BROWSER">Browser</option><option value="OTHER">Other</option></select></label><label>When you applied<input aria-label="External application date and time" type="datetime-local" value={externalAppliedAt} disabled={!!busy} onChange={event=>{externalCaptureRequestId.current=crypto.randomUUID();setExternalAppliedAt(event.target.value);}}/></label><label>Job description, if available<textarea aria-label="External application job description" maxLength={50000} value={externalDescription} disabled={!!busy} onChange={event=>{externalCaptureRequestId.current=crypto.randomUUID();setExternalDescription(event.target.value);}}/></label><button type="button" className="primary" disabled={!!busy||!profileId||!externalCompany.trim()||!externalTitle.trim()||!externalAppliedAt} onClick={()=>void action('Recording external application',recordExternalApplication)}>Record external application</button></section><BulkApplicationActions selectedApplicationIds={apps.filter(application=>application.profile_id===profileId&&selectedApplicationIds.includes(application.id)).map(application=>application.id)} profileAvailable={!!profileId} disabled={!!busy} status={bulkApplicationStatus} onStatusChange={setBulkApplicationStatus} onGenerateDocuments={bulkGenerateDocuments} onChangeStatus={bulkChangeApplicationStatus}/><div className="application-layout"><section className="application-pipeline" aria-label="Application pipeline"><div className="toolbar"><div><h2>{apps.length} logged applications</h2><p>Stages below are manual reports. They do not verify activity on an employer’s site.</p></div></div><div className="pipeline-columns"><section className="pipeline-column" aria-label="Not tracked"><h3>Not tracked</h3>{apps.filter(application=>!application.pipeline_status).map(application=><SelectableCard company={application.company} title={application.title} badge={application.target==='MOCK'?'Fictional mock':application.external_reports?.length?'Externally reported':'Manual only'} badgeClassName="tag" summary={`${application.state} · documents v${application.document_version}`} key={application.id} bulkSelection={{id:application.id,selected:selectedApplicationIds.includes(application.id),disabled:!!busy||!profileId,onChange:selected=>toggleSelectedApplication(application.id,selected)}} onActivate={()=>void showApp(application.id).catch(e=>setError(String(e)))}/>)}</section>{applicationStages.map(stage=><section className="pipeline-column" key={stage} aria-label={applicationStageLabel(stage)}><h3>{applicationStageLabel(stage)}</h3>{apps.filter(application=>application.pipeline_status===stage).map(application=><SelectableCard company={application.company} title={application.title} badge={application.target==='MOCK'?'Fictional mock':application.external_reports?.length?'Externally reported':'Manual only'} badgeClassName="tag" summary={`${application.state} · documents v${application.document_version}`} key={application.id} bulkSelection={{id:application.id,selected:selectedApplicationIds.includes(application.id),disabled:!!busy||!profileId,onChange:selected=>toggleSelectedApplication(application.id,selected)}} onActivate={()=>void showApp(application.id).catch(e=>setError(String(e)))}/>)}</section>)}</div>{!apps.length&&<p className="empty">Record an external application or prepare documents for a job to start its history here.</p>}</section><section className="job-detail">{applicationLoading&&<p role="status" aria-label="Application loading">Loading the selected application. Review controls become available when its readback completes.</p>}{selectedApp?<fieldset disabled={applicationReadbackBlocked} style={{border:0,padding:0,minWidth:0}}><h2>Application details</h2><ApplicationReview application={selectedApp} documents={docs} answerExportText={answerExportText} issues={applicationReviewIssues} profileId={profileId}/>{selectedApp.profile_id===profileId&&selectedApp.target==='REAL'&&<ApplicationFormReviewCapabilityConnected key={`form-review:${profileId}:${selectedApp.id}`} profileId={profileId} applicationId={selectedApp.id}/>}{selectedApp.profile_id===profileId&&<ApplicationAttemptHistory key={`attempts:${profileId}:${selectedApp.id}`} profileId={profileId} applicationId={selectedApp.id}/>}{selectedApp.profile_id===profileId&&selectedApp.target==='MOCK'&&<ApplicationConfirmationRecovery key={`receipt:${profileId}:${selectedApp.id}`} profileId={profileId} applicationId={selectedApp.id} state={selectedApp.state} onReconciled={()=>{if(selectedApp)void showApp(selectedApp.id).catch(e=>setError(String(e)));}}/>}{selectedApp.profile_id===profileId&&selectedApp.target==='MOCK'&&<ApplicationSupportingDocuments key={`supporting:${profileId}:${selectedApp.id}`} profileId={profileId} applicationId={selectedApp.id} disabled={!!busy}/>}{selectedApp.state==='PREPARED'&&selectedApp.profile_id===profileId&&<><p className="muted">Enter only information you personally confirm. This local draft does not infer facts, autofill employer forms, or submit an application.</p><ApplicationMultipageWorkspace key={`multipage:${profileId}:${selectedApp.id}`} profileId={profileId} applicationId={selectedApp.id} pages={multipageApplicationPages}/></>}{selectedApp.profile_id===profileId&&selectedApp.target==='MOCK'&&selectedApp.adapter_knowledge?.provider==='mock-ats'&&['PREPARED','REVIEW_REQUIRED'].includes(selectedApp.state)&&<DynamicApplicationFormConnected key={`dynamic:${profileId}:${selectedApp.id}`} profileId={profileId} applicationId={selectedApp.id} provider={selectedApp.adapter_knowledge.provider}/>}<span className="tag" role="status" aria-label="Application state">{selectedApp.state}</span>{(applicationTracking?.external_reports||[]).length>0&&<span className="tag">Externally reported</span>}<p>Document revision {selectedApp.document_version} · {selectedApp.fact_ids.length} approved facts</p><section className="panel application-tracking" aria-label="Application tracking"><h3>Manual application tracking</h3><p>Statuses and notes are your reports. “Applied” does not confirm that an application reached the employer. MJobs will not submit anything from this tracker.</p><label>Manual application status<select aria-label="Manual application status" value={applicationStatusDraft} disabled={!!busy} onChange={event=>setApplicationStatusDraft(event.target.value)}><option value="">Not tracked</option>{applicationStages.map(stage=><option key={stage} value={stage}>{applicationStageLabel(stage)}</option>)}</select></label><button type="button" disabled={!!busy||(applicationStatusDraft||null)===(applicationTracking?.status||null)} onClick={()=>void updateApplicationStatus().catch(e=>setError(String(e)))}>Update status</button><label>Application note<textarea aria-label="Application note" maxLength={4000} value={applicationNoteDraft} disabled={!!busy} onChange={event=>{const value=event.target.value;setApplicationNoteDraft(value);if(value!==applicationNoteDraft)setApplicationNoteRequestId(crypto.randomUUID());}}/></label><button type="button" disabled={!!busy||!applicationNoteDraft.trim()} onClick={()=>void addApplicationNote().catch(e=>setError(String(e)))}>Add application note</button><h4>Application history</h4><ol aria-label="Application history">{applicationTracking?.history.map((event,index)=><li key={`${event.sequence}-${index}`}><time>{stamp(event.timestamp)}</time> · {event.type==='status'?`${applicationStageLabel(event.status)}${event.attribution==='EXTERNAL_USER_REPORTED'?' · external user report':''}`:event.type==='external_application'?`External application reported via ${event.source} · applied ${stamp(event.applied_at)}`:event.text}</li>)}</ol>{!applicationTracking?.history.length&&<p className="muted">No application tracking history yet.</p>}</section>{selectedApp.job_id&&<ResumePageFit key={`page-fit:${profileId}:${selectedApp.job_id}`} profileId={profileId} jobId={selectedApp.job_id} preview={pageFitPreview} generated={pageFitGenerated} busy={!!busy} error={pageFitError} onPreview={targetPages=>void previewResumePageFit(selectedApp.job_id,targetPages)} onGenerate={previewId=>void generateReviewedPageFit(selectedApp.job_id,previewId)}/>}<ApplicationFollowUpReadback profileId={profileId} applications={apps} selectedApplication={selectedApp} tracking={applicationTracking} requestedReadback={requestedApplicationReadback} successfulReadback={successfulApplicationReadback}/>{selectedApp.profile_id===profileId&&['PREPARED','DRY_RUN_COMPLETE','REVIEW_REQUIRED'].includes(selectedApp.state)&&<ApplicationCoverLetterReview key={`reviewed-letter:${profileId}:${selectedApp.id}:${selectedApp.document_version}:${selectedApp.profile_version}:${selectedApp.state}`} profileId={profileId} applicationId={selectedApp.id} jobId={selectedApp.job_id} api={api} disabled={!!busy||!!applicationLoading} isCurrentSelection={()=>hasCurrentApplicationReadback(profileId,selectedApp.id)} selectionVersion={()=>appSequence.current} onDocumentChange={(outcome,applicationId,version,selectionSequence)=>void refreshReviewedCoverLetter(outcome,applicationId,version,selectionSequence).catch(e=>setError(String(e)))}/>}<h3>Documents</h3><DocumentHistory documents={docs}/>
        <section className="panel" aria-label="Application answers">
          <div className="toolbar">
            <div>
              <h3>Application answers</h3>
              <p>Exact, fuzzy, and curated semantic matches are suggestions only. Select deliberately, review every answer for this job, then save a local export. Nothing is filled into or submitted to an employer.</p>
            </div>
            <button type="button" onClick={()=>setAnswerDrafts(rows=>[...rows,{question:'',text:'',reviewed:false}])}>Add question</button>
          </div>
          <section className="panel" aria-label="Application answer confidence thresholds">
            <h3>Reusable answer confidence thresholds</h3>
            <p>These profile settings can make answer reuse more selective. They never approve an answer or permit sensitive or legal answers to be reused.</p>
            {answerConfidencePolicyProfileId!==profileId?<p role="status">Loading the active profile's answer thresholds…</p>:<>
              <div className="two-col">
                <label>Minimum saved answer confidence (%)<input aria-label="Minimum saved answer confidence" type="number" min={80} max={100} step={1} value={answerConfidencePolicyDraft.minimum_saved_answer_confidence} disabled={!!busy} onChange={event=>setAnswerConfidencePolicyDraft(current=>({...current,minimum_saved_answer_confidence:Number(event.target.value)}))}/></label>
                <label>Minimum question match confidence (%)<input aria-label="Minimum question match confidence" type="number" min={75} max={100} step={1} value={Math.round(answerConfidencePolicyDraft.minimum_question_match_confidence*100)} disabled={!!busy} onChange={event=>setAnswerConfidencePolicyDraft(current=>({...current,minimum_question_match_confidence:Number(event.target.value)/100}))}/></label>
              </div>
              <p className="muted">Current thresholds: answer {answerConfidencePolicy.minimum_saved_answer_confidence}%; question match {Math.round(answerConfidencePolicy.minimum_question_match_confidence*100)}%. Changes apply after saving. The supported range preserves the existing 80% answer and 75% question-match floors.</p>
              <button type="button" disabled={!!busy||!profileId||JSON.stringify(answerConfidencePolicyDraft)===JSON.stringify(answerConfidencePolicy)} onClick={()=>void action('Saving answer thresholds',saveAnswerConfidencePolicy)}>Save answer thresholds</button>
            </>}
          </section>
          {answerDrafts.map((draft,index)=>{
            const sensitive=isSensitiveAnswerQuestion(draft.question);
            const suggestions=sensitive||answerConfidencePolicyProfileId!==profileId?[]:suggestAnswers(draft.question,selectedApp.answer_bank||[],answerConfidencePolicy).filter(({answer,match})=>answer.confidence>=answerConfidencePolicy.minimum_saved_answer_confidence&&match.score>=answerConfidencePolicy.minimum_question_match_confidence);
            const selected=suggestions.find(item=>item.answer.id===draft.answer_id);
            const sensitiveSuggestion=draft.sensitivePolicySuggestion;
            return <fieldset className="fact" key={index}>
              <legend>Question {index+1}</legend>
              <label>Employer question<textarea id={`application-answer-question-${index}`} maxLength={2000} value={draft.question} onChange={e=>editAnswerQuestion(index,e.target.value)}/></label>
              {sensitive&&<p className="safety">Sensitive or legal question: enter your answer for this application. Reusable answers are not suggested.</p>}
              {!sensitive&&<ApplicationAnswerMatching
                profileId={profileId}
                applicationId={selectedApp.id}
                question={draft.question}
                response={draft.matchResponse||null}
                loading={!!draft.matchLoading}
                error={draft.matchError||null}
                minimumConfidence={answerConfidencePolicy.minimum_saved_answer_confidence}
                minimumMatchScore={answerConfidencePolicy.minimum_question_match_confidence}
                onFindMatches={()=>void findApplicationAnswerMatches(index)}
                onRetry={draft.matchRetryable?()=>void findApplicationAnswerMatches(index):undefined}
                onSelectDraft={suggestion=>applyApplicationAnswerSuggestion(index,suggestion)}
              />}
              <ApplicationStoryReferenceWorkspace
                key={`${profileId}:${selectedApp.id}:${draft.question}`}
                profile_id={profileId}
                application_id={selectedApp.id}
                question={draft.question}
                client={{
                  load: async scope => {
                    const response = await matchApplicationAnswers(
                      {
                        profileId: scope.profile_id,
                        applicationId: scope.application_id,
                        question: scope.question,
                      },
                      () => ({
                        profileId: scope.profile_id,
                        applicationId: scope.application_id,
                        question: scope.question,
                      }),
                    );
                    return {
                      profile_id: response.profile_id,
                      application_id: response.application_id,
                      question: response.question,
                      story_references: response.story_references,
                    };
                  },
                }}
                onCitationChange={citation=>setAnswerDrafts(rows=>rows.map((row,rowIndex)=>{
                  if(rowIndex!==index||row.question!==draft.question)return row;
                  if(!citation)return {...row,storyCitation:undefined};
                  if(citation.profile_id!==profileId||citation.application_id!==selectedApp.id||
                    citation.question!==row.question)return row;
                  return {...row,storyCitation:citation};
                }))}
              />
              {draft.storyCitation&&<p className="muted">The reviewed story and fact references will be retained with this answer’s export. They do not change answer text or enter the TXT file.</p>}
              {sensitive&&sensitiveSuggestion?.source==='PROFILE_CONFIGURATION'&&sensitiveSuggestion.category&&!!sensitiveSuggestion.response&&<div className="provenance" aria-label={`Profile preference suggestion for question ${index+1}`}>
                <p>Profile preference · {sensitiveSuggestion.mode==='PREFER_NOT_TO_ANSWER'?'Prefer not to answer':'Configured response'}</p>
                <p>Proposed from this profile's explicit policy. This response requires review for this application.</p>
                <p>Proposed response: <strong>{sensitiveSuggestion.response}</strong></p>
                <button type="button" disabled={!!busy} onClick={()=>setAnswerDrafts(rows=>rows.map((row,i)=>i===index?{...row,text:sensitiveSuggestion.response,answer_id:undefined,savedReadback:undefined,reviewed:false,bankConsent:false,bankConfidence:undefined}:row))}>{sensitiveSuggestion.mode==='PREFER_NOT_TO_ANSWER'?'Use “Prefer not to answer” for this application':'Use configured response for this application'}</button>
              </div>}
              {draft.answer_id&&!selected&&<p className="safety">The selected reusable answer no longer meets the active profile's saved confidence thresholds. Choose another eligible answer or replace this text with a manually reviewed answer.</p>}
              {selected&&<div className="provenance" aria-label={`Selected reusable answer for question ${index+1}`}>
                <p>{answerMatchLabel(selected.match.method)} · match score {Math.round(selected.match.score*100)}% · saved-answer confidence {selected.answer.confidence}%</p>
                <p>Saved question: {selected.answer.question} · Provenance: {selected.answer.source}</p>
                <p>Selected draft only. Review this exact answer for the application before export.</p>
              </div>}
              {!sensitive&&!draft.answer_id&&suggestions.length>0&&<div className="provenance" aria-label={`Reusable answer suggestions for question ${index+1}`}>
                <p>Suggested saved answers. These scores compare question text with exact normalization, bounded edit distance, or a small local synonym list; they do not judge answer meaning.</p>
                {suggestions.map(({answer,match})=><div key={answer.id}>
                  <p>{answerMatchLabel(match.method)} · match score {Math.round(match.score*100)}% · saved-answer confidence {answer.confidence}%</p>
                  <p>Saved question: {answer.question} · Provenance: {answer.source}</p>
                  <button type="button" onClick={()=>setAnswerDrafts(rows=>rows.map((row,i)=>i===index?{...row,text:answer.text,answer_id:answer.id,savedReadback:undefined,reviewed:false,bankConsent:false,bankConfidence:undefined}:row))}>Use saved answer (review required)</button>
                </div>)}
              </div>}
              <label>Answer<textarea maxLength={10000} value={draft.text} onChange={e=>setAnswerDrafts(rows=>rows.map((row,i)=>i===index?{...row,text:e.target.value,answer_id:undefined,savedReadback:undefined,reviewed:false,bankConsent:false}:row))}/></label>
              <label className="consent"><input type="checkbox" checked={draft.reviewed} onChange={e=>setAnswerDrafts(rows=>rows.map((row,i)=>i===index?{...row,reviewed:e.target.checked,bankConsent:e.target.checked?row.bankConsent:false}:row))}/> I reviewed this exact answer for this job</label>
              {!sensitive&&<><button type="button" disabled={!!busy||!draft.reviewed||!draft.question.trim()||!draft.text.trim()} onClick={()=>setAnswerDrafts(rows=>rows.map((row,i)=>i===index?{...row,bankConfidence:80,bankConsent:false}:row))}>Save to Answer Bank</button>{draft.bankConfidence!==undefined&&<div className="provenance" aria-label={`Answer Bank confirmation for question ${index+1}`}><p>This is a separate profile-level save. Confirm the answer is accurate and suitable for future reuse. It will remain subject to per-application review.</p><label>Answer bank confidence (%)<input aria-label="Answer bank confidence (%)" type="number" min={0} max={100} step={1} value={draft.bankConfidence} disabled={!!busy} onChange={e=>setAnswerDrafts(rows=>rows.map((row,i)=>i===index?{...row,bankConfidence:Number(e.target.value)}:row))}/></label><label className="consent"><input aria-label="I confirm this answer is accurate and may be reused" type="checkbox" checked={!!draft.bankConsent} disabled={!!busy} onChange={e=>setAnswerDrafts(rows=>rows.map((row,i)=>i===index?{...row,bankConsent:e.target.checked}:row))}/> I confirm this answer is accurate and may be reused</label><button type="button" disabled={!!busy||!draft.reviewed||!draft.text.trim()||!draft.question.trim()||!draft.bankConsent||!Number.isInteger(draft.bankConfidence)||draft.bankConfidence<0||draft.bankConfidence>100} onClick={()=>void action('Saving reviewed answer to Answer Bank',()=>saveReviewedAnswerToBank(index))}>Confirm and save to Answer Bank</button></div>}</>}
              {draft.resumeReview&&draft.savedReadback&&<div className="provenance" aria-label={`Resume validation for question ${index+1}`}><p>The exact approved answer was read back from the Answer Bank. Continue runs a fresh local form preflight and must match this application, question, answer, and form before the page continues.</p><button type="button" className="primary" disabled={!!busy||selectedApp.profile_version!==draft.savedReadback.profile_version||selectedApp.question_preflight?.is_current!==true} onClick={()=>void action('Resuming application with fresh validation',()=>resumeReviewedAnswer(index))}>Continue</button>{selectedApp.profile_version!==draft.savedReadback.profile_version&&<p role="status">Prepare the current saved profile revision before continuing.</p>}{selectedApp.question_preflight?.is_current!==true&&<p role="status">Run a local dry run to create a fresh ATS question preflight before continuing.</p>}</div>}
              <button type="button" className="quiet" onClick={()=>setAnswerDrafts(rows=>rows.filter((_,i)=>i!==index))}>Remove question</button>
            </fieldset>;
          })}
          {answerDrafts.length>0&&<button className="primary" disabled={!!busy||answerConfidencePolicyProfileId!==profileId||!answerDrafts.every(row=>row.question.trim()&&row.text.trim()&&row.reviewed&&(!row.answer_id||suggestAnswers(row.question,selectedApp.answer_bank||[],answerConfidencePolicy).some(({answer,match})=>answer.id===row.answer_id&&answer.confidence>=answerConfidencePolicy.minimum_saved_answer_confidence&&match.score>=answerConfidencePolicy.minimum_question_match_confidence)))} onClick={()=>void action('Saving reviewed answer export',exportAnswers)}>Save reviewed answers and export TXT</button>}
          <p className="muted">Unreviewed answers, missing text, and saved answers below the supported match threshold are blocked. Earlier exports remain available in document history.</p>
        </section>
        {profileId&&selectedApp.profile_id===profileId&&<GmailVerificationPanel profileId={profileId} applicationId={selectedApp.id} disabled={!!busy||applicationReadbackBlocked}/>}
        {selectedApp.target==='MOCK'?(operationMode==='FIXTURE'?(['AUTH_REQUIRED','USER_INTERVENTION_REQUIRED'].includes(selectedApp.state)?<ManualMockAuthentication applicationId={selectedApp.id} applicationState={selectedApp.state as 'AUTH_REQUIRED'|'USER_INTERVENTION_REQUIRED'} company={selectedApp.company} title={selectedApp.title} signInPending={busy==='Opening MOCK sign-in'} rerunPending={busy==='Rerunning MOCK application'} heldOperations={ops.filter(op=>op.kind==='MANUAL_AUTH'&&op.entity_id===selectedApp.id&&(op.state==='RUNNING'||(op.state==='BLOCKED'&&op.error==='BROWSER_RELEASE_UNCONFIRMED'))).map(op=>op.id)} recoveryPending={busy==='Recovering closed browser'} onRecover={(applicationId,operationId)=>void recoverManualMockBrowser(applicationId,operationId)} onStartSignIn={applicationId=>void openManualMockSignIn(applicationId)} onRerun={applicationId=>void rerunAfterManualMockSignIn(applicationId)}/>:<MockRunControls profileId={profileId||''} applicationId={selectedApp.id} applicationState={selectedApp.state} disabled={!!busy} onRefresh={async()=>{await showApp(selectedApp.id,undefined,false);await refresh(profileRef.current);}}/>):<p className="safety">Fictional application actions are disabled in personal mode.</p>):<p className="safety">Manual preparation only. Review the documents and use the employer’s own application page.</p>}
        {selectedApp.profile_id===profileId&&['PREPARED','DRY_RUN_COMPLETE','REVIEW_REQUIRED'].includes(selectedApp.state)&&<section className="panel" aria-label="Resume application preparation"><h3>Resume with current approved profile</h3><p>If the saved profile changed, prepare a new document revision from its current approved facts and answers. If the profile is unchanged, the existing preparation stays current. Older profile and document revisions stay in history. Any previous question preflight is cleared for a new revision and must be reviewed again. This action does not open an employer site or submit anything.</p><button type="button" disabled={!!busy||!profileId} onClick={()=>void action('Re-preparing application from current profile',reprepareSelectedApplication)}>Resume and prepare current revision</button></section>}
        <section className="panel" aria-label="ATS question preflight"><h3>ATS question preflight</h3>{selectedApp.question_preflight?.is_current===false?<p role="status">The saved question preflight belongs to an older profile or document revision. Its historical result is retained, but it cannot be used for this revision. Run a local dry run to check current questions.</p>:selectedApp.question_preflight?<><p>{selectedApp.question_preflight.result} · checked {stamp(selectedApp.question_preflight.observed_at)}{selectedApp.question_preflight.reason?` · ${selectedApp.question_preflight.reason}`:''}</p>{selectedApp.question_preflight.missing.length>0&&<ul aria-label="Unresolved required questions">{selectedApp.question_preflight.missing.map(item=>{const missing=Object.entries({facts:item.fact_ids,answers:item.answer_ids,profile:item.profile_paths,documents:item.document_kinds,application:item.application_context}).filter(([,values])=>values?.length).map(([kind,values])=>`${kind}: ${values!.join(', ')}`).join('; ');return <li key={item.question_id}><strong>{item.question}</strong> ({item.question_id})<p><strong>Unresolved reason:</strong> {missing?`Persisted preflight is missing ${missing}.`:selectedApp.question_preflight?.reason||'The persisted preflight did not identify a resolvable mapping.'}</p><button type="button" disabled={!!busy} onClick={()=>void action('Loading required question review',()=>reviewPreflightQuestion(item))}>Review this question</button></li>;})}</ul>}</>:<p>No current structured question preflight is available. Run a local dry run to check the current route and create a preflight for this document revision.</p>}<p className="muted">Only supported structured metadata is checked. UNKNOWN or missing required answers stop the browser flow for review.</p></section>
        <h3>Tracking evidence</h3><p className="description">{selectedApp.trace.join(' → ')}</p>{selectedApp.confirmation&&<pre>{JSON.stringify(selectedApp.confirmation,null,2)}</pre>}<h3>Attempts</h3>{selectedApp.attempts?.map((attempt,i)=><p key={i}>{stamp(attempt.started_at)} · {attempt.state} · {attempt.steps.join(' → ')}</p>)}</fieldset>:<div className="empty"><h2>Your paper trail.</h2><p>Select an application to download documents and inspect its status and attempts.</p></div>}</section></div></>}
      {contentTab==='Applications'&&selectedApp&&profileId&&<fieldset disabled={applicationReadbackBlocked} style={{border:0,padding:0,minWidth:0}}>
        {profileId&&selectedApp.profile_id===profileId&&hasCurrentApplicationReadback(profileId,selectedApp.id)&&<ApplicationAutomationModePreference profileId={profileId} applicationId={selectedApp.id}/>}
        {setupProfile&&selectedApp.profile_id===profileId&&<ApplicationRehearsal
          profileId={profileId} applicationId={selectedApp.id}
          autoPrepare={setupProfile.preferences?.form_preparation_enabled ?? true}/>}
        {['greenhouse','lever'].includes(selectedApp.adapter_knowledge?.provider||'')&&<ControlledApplicationDryRun key={'controlled:'+profileId+':'+selectedApp.id} profileId={profileId} applicationId={selectedApp.id}/>}
        <EmailStatusReview key={'email:'+profileId+':'+selectedApp.id} profileId={profileId} applicationId={selectedApp.id} onStatusChanged={()=>void showApp(selectedApp.id).catch(e=>setError(String(e)))}/>
      </fieldset>}
      {contentTab==='Diagnostics'&&<ErrorManagementDiagnostics
        profileId={profileId}
        busy={!!busy||companyRequestsLoading}
        loading={companyDiscoveryActivityLoading||companyRequestsLoading}
        loadError={companyDiscoveryActivityError}
        operationMode={operationMode}
        operations={opsProfileId===profileId?ops:[]}
        deadLetters={deadLettersProfileId===profileId?deadLetters:[]}
        deadLettersLoaded={!profileId||deadLettersProfileId===profileId}
        sources={sources}
        discoveryRequests={discoveryRequests}
        discoveryActivity={companyDiscoveryActivity}
        onRetryOperation={operation=>{if(profileId)void action('Retrying failed task',async()=>{
          await api('/operations/'+encodeURIComponent(operation.id)+'/retry',{method:'POST'});
          await refresh(profileId);await loadDeadLetters(profileId);setNotice('Task queued for an explicit retry.');
        });}}
        onDismissOperation={operation=>{if(profileId&&window.confirm('Dismiss this failed task? Its failure and audit history will be retained.'))void action('Dismissing failed task',async()=>{
          await api('/operations/'+encodeURIComponent(operation.id)+'/discard',{method:'POST'});
          await refresh(profileId);await loadDeadLetters(profileId);setNotice('Task dismissed; its audit history was retained.');
        });}}
        onReviewDiscovery={(row,website,confirmCompanyIdentity)=>action('Reviewing company website',async()=>{
          try{await queue('/company-discovery/requests/'+encodeURIComponent(row.id)+'/review',{website:website.trim(),revision:row.revision,confirm_company_identity:confirmCompanyIdentity});}
          finally{await refresh(profileRef.current);}
        })}
        onDismissDiscovery={row=>action('Dismissing company request',async()=>{
          await api('/company-discovery/requests/'+encodeURIComponent(row.id)+'/dismiss',{method:'POST',body:JSON.stringify({revision:row.revision})});
          await refresh(profileRef.current);setNotice('Company discovery request dismissed.');
        })}
        onOpenJob={jobId=>{setTab('Jobs');void showJob(jobId).catch(error=>setError(String(error)));}}
        onOpenApplication={applicationId=>{void showApp(applicationId).catch(error=>setError(String(error)));}}
        onOpenSources={()=>setTab('Sources')}
        onRefresh={()=>void action('Refreshing diagnostics',async()=>{
          await refresh(profileId);
          await Promise.all([loadDeadLetters(profileId),loadCompanyDiscoveryActivity(profileId)]);
        })}
      />}
      {contentTab==='Activity'&&<><div id="dashboard"><OperationProgressConnected profileId={profileId||null}/><WorkerHealthConnected/><RetentionActivity/></div><section className="panel"><div className="toolbar"><h2>Service health</h2><button onClick={()=>{void readiness();void refresh().catch(e=>setError(String(e)));void loadDeadLetters().catch(e=>setError(String(e)));void loadAuditHistory().catch(e=>setError(String(e)));void loadCompanyDiscoveryActivity().catch(()=>setCompanyDiscoveryActivityError(true));void loadCompanyDiscoveryQueue().catch(()=>setCompanyDiscoveryQueueError(true));}}>Refresh activity</button></div>{ready&&Object.entries(ready.checks).map(([name,ok])=><p key={name}><span className={'status '+(ok?'good':'warn')}>{ok?'Ready':'Unavailable'}</span> {name}</p>)}<p className="muted">Queued work is durable. A browser interruption before submission requires review; uncertain submission outcomes require reconciliation.</p></section>{profileId&&<section className="panel"><SearchHistoryPanel profileId={profileId} loadHistory={searchHistoryClient.loadHistory} searchProfiles={searchProfiles} onReviewJobs={reviewSavedSearchJobs}/></section>}{!profileId?<section className="panel"><p>Select a profile to view company discovery activity.</p></section>:<CompanyDiscoveryActivity rows={companyDiscoveryActivity} loading={companyDiscoveryActivityLoading} error={companyDiscoveryActivityError} onRetry={()=>void loadCompanyDiscoveryActivity().catch(()=>setCompanyDiscoveryActivityError(true))}/>}<CompanyDiscoveryQueue profileId={profileId} items={companyDiscoveryQueueItems} counts={companyDiscoveryQueueCounts} loading={companyDiscoveryQueueLoading} error={companyDiscoveryQueueError} onRefresh={()=>loadCompanyDiscoveryQueue()}/><section className="panel" aria-label="Audit history" aria-busy={auditHistoryLoading}><h2>Audit history</h2>{!profileId?<p>Select a profile to view its history.</p>:auditHistoryLoading?<p role="status">Loading audit history…</p>:auditEvents.length?<ol aria-label="Audit history">{auditEvents.map(event=><li key={event.id} data-audit-event-id={event.id}><time>{stamp(event.timestamp)}</time> · <strong>{event.summary}</strong>{event.subject&&event.subject!=='Profile'?` · ${event.subject}`:''}{event.company?` at ${event.company}`:''}<span className="muted"> · {event.type}</span></li>)}</ol>:<p>No user-facing audit history is available yet.</p>}<p className="muted">History summaries are profile-scoped. Employer receipt is never inferred from a local or mock event.</p></section><section className="panel" aria-label="Dead-letter queue"><div className="toolbar"><div><h2>Dead-letter queue</h2><p>{deadLetterCount} task{deadLetterCount===1?'':'s'} {deadLetterCount===1?'needs':'need'} operator review.</p></div></div>{!profileId?<p>Select a profile to view its dead-lettered tasks.</p>:deadLetters.map(op=><div className="operation" key={op.id}><div><strong>{op.kind}</strong><p>{op.error||'No failure reason recorded'} · {op.attempt_count} attempt(s)</p><p>Last attempt: {stamp(op.last_attempt_at)} · Dead-lettered: {stamp(op.dead_lettered_at)}</p>{op.error==='DOCUMENT_GENERATION_FAILED'&&<DocumentGenerationFailure/>}{op.retry_blocked_reason&&<p className="safety">Retry unavailable: {op.retry_blocked_reason}</p>}<code>{op.id.slice(0,16)}</code></div><div><button disabled={!!busy||op.retryable===false} onClick={()=>void action('Retrying failed task',async()=>{await api('/operations/'+op.id+'/retry',{method:'POST'});await loadDeadLetters();setNotice('Task queued for an explicit retry.');})}>Retry task</button>{' '}<button className="quiet" disabled={!!busy} onClick={()=>{if(window.confirm('Discard this task? Its failure and audit history will be retained.'))void action('Discarding failed task',async()=>{await api('/operations/'+op.id+'/discard',{method:'POST'});await loadDeadLetters();setNotice('Task discarded; its audit history was retained.');});}}>Discard</button></div></div>)}{profileId&&deadLetterCount===0&&<p>No tasks are dead-lettered.</p>}{deadLetterCount>deadLetters.length&&<p className="muted">Showing the 100 most recent tasks. The count includes all matching tasks.</p>}</section><section className="panel"><h2>Background operations</h2>{ops.map(op=><div className="operation" key={op.id}><div><strong>{op.kind}</strong><p>{op.state} · {op.attempt_count} attempt(s) · {stamp(op.updated_at)}</p>{op.error&&<p className="error-text">{op.error}</p>}<code>{op.id.slice(0,16)}</code></div>{!terminal.has(op.state)&&<button onClick={()=>void api('/operations/'+op.id+'/cancel',{method:'POST'}).then(()=>refresh()).catch(e=>setError(String(e)))}>{op.cancel_requested?'Cancellation requested':'Cancel'}</button>}</div>)}{!ops.length&&<p>No operations for this profile yet.</p>}</section></>}
      <footer>MJobs · Your data stays in this local workspace. User-testing milestone; broader integrations and automation are still in development.</footer>
    </main>
  </div>;
}
initializeTheme();
createRoot(document.getElementById('root')!).render(<React.StrictMode><App/></React.StrictMode>);
