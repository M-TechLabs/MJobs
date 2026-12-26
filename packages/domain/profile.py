"""Explicit optional profile values; preferences never imply verified answers."""
import re
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import (
    BaseModel, ConfigDict, Field, field_validator, model_serializer, model_validator,
)

from packages.domain.application_rules import ApplicationRuleSettings
from packages.domain.employer_verification import EmployerVerificationPreference
from packages.domain.lever_employer_verification import LeverEmployerVerificationPreference

ShortText = Annotated[str, Field(max_length=300)]
# MJ-REQ-107: values only the user may declare. Empty means not declared.
LEGAL_DECLARATION_FIELDS = (
    'criminal_history_attestation',
    'minimum_age_attestation',
    'conflict_of_interest_disclosure',
    'legal_certifications',
    'non_compete_obligations',
)
# Server-managed provenance marker for exact question wording that was approved
# through the owner screen action. Clients cannot create this marker through a
# normal profile save; Store.save_profile only preserves existing trusted marks
# and stamps new ones from the explicit screen-gated API path.
OWNER_SCREEN_ORDINARY_PROOF = "owner_screen_action:mark-question-ordinary:v1"
AvoidTerm = Annotated[str, Field(min_length=1, max_length=120)]
SensitiveAnswerCategory = Literal[
    'RACE_ETHNICITY',
    'RELIGION',
    'SEX_GENDER',
    'DISABILITY',
    'VETERAN_STATUS',
    'OTHER_VOLUNTARY_DEMOGRAPHIC',
]
SensitiveAnswerMode = Literal[
    'PREFER_NOT_TO_ANSWER',
    'USE_CONFIGURED_RESPONSE',
    'ALWAYS_REQUIRE_REVIEW',
]


class ContactDetails(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')
    first_name: ShortText = ''
    middle_name: ShortText = ''
    last_name: ShortText = ''
    preferred_name: ShortText = ''
    phones: list[Annotated[str, Field(min_length=1, max_length=60)]] = Field(default_factory=list, max_length=10)
    address_line1: ShortText = ''
    address_line2: ShortText = ''
    city: ShortText = ''
    state: ShortText = ''
    postal_code: ShortText = ''
    country: ShortText = ''
    linkedin: str = Field(default='', max_length=1000)
    github: str = Field(default='', max_length=1000)
    portfolio: str = Field(default='', max_length=1000)

    @field_validator('linkedin', 'github', 'portfolio')
    @classmethod
    def safe_link(cls, value):
        if not value:
            return value
        parsed = urlsplit(value)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password or any(c.isspace() for c in value):
            raise ValueError('Use an http or https profile link without credentials')
        return value


class CompanySearchApprovalIntent(BaseModel):
    """Non-secret user intent for one configured company-search provider.

    This is persisted preference data only. It does not carry a profile version,
    provider configuration, credentials, endpoint, or authority to execute work.
    The trusted current profile version must be read from persistence by any
    future admission path.
    """

    model_config = ConfigDict(strict=True, extra='forbid')
    schema_version: Literal[1] = 1
    status: Literal['APPROVED', 'REVOKED']
    provider_id: str | None = Field(default=None, pattern=r'^[0-9a-f]{32}$')
    config_revision: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')

    @model_validator(mode='after')
    def validate_intent_scope(self):
        if self.status == 'APPROVED':
            if self.provider_id is None or self.config_revision is None:
                raise ValueError('Company search approval requires provider and config revision')
        elif self.provider_id is not None or self.config_revision is not None:
            raise ValueError('Revoked company search intent cannot retain provider binding')
        return self


class CompanyDiscoveryPreferences(BaseModel):
    """Profile-owned limits for automatically prioritizing new employer discovery."""

    model_config = ConfigDict(strict=True, extra='forbid')
    company_discovery_enabled: bool = True
    minimum_match_for_discovery: int = Field(default=60, ge=0, le=100)
    priority_match_for_discovery: int = Field(default=80, ge=0, le=100)
    max_new_company_discoveries_per_hour: int = Field(default=12, ge=1, le=100)
    company_search_approval: CompanySearchApprovalIntent | None = None
    employer_verification: EmployerVerificationPreference = Field(default_factory=EmployerVerificationPreference)
    lever_employer_verification: LeverEmployerVerificationPreference = Field(default_factory=LeverEmployerVerificationPreference)

    @model_validator(mode='after')
    def validate_match_thresholds(self):
        if self.priority_match_for_discovery < self.minimum_match_for_discovery:
            raise ValueError('Priority match threshold must be at least the minimum discovery score')
        return self


class AutomationGlobalSwitches(BaseModel):
    """Profile-scoped global admission controls for automation workflows."""

    model_config = ConfigDict(strict=True, extra='forbid')
    discovery_enabled: bool = True
    company_discovery_enabled: bool = True
    ai_processing_enabled: bool = False
    document_generation_enabled: bool = True
    application_prep_enabled: bool = True
    auto_submit_enabled: bool = False


_SOURCE_POLICY_KEY = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")


class SourceSubmissionRule(BaseModel):
    """Declarative per-source autofill/autosubmit preference (never consent)."""

    model_config = ConfigDict(strict=True, extra='forbid')
    autofill: bool
    autosubmit: bool


def _default_source_submission_sources() -> dict[str, SourceSubmissionRule]:
    return {
        'greenhouse': SourceSubmissionRule(autofill=True, autosubmit=True),
        'lever': SourceSubmissionRule(autofill=True, autosubmit=True),
        'workday': SourceSubmissionRule(autofill=True, autosubmit=False),
    }


class SourceSubmissionPolicy(BaseModel):
    """User-configurable source policy table matching the MJ-REQ-125 example.

    ``unknown`` is the fail-closed row for unlisted or unrecognized providers.
    Values are policy preferences only; global admission and external
    submission gates still decide whether any action may run.
    """

    model_config = ConfigDict(strict=True, extra='forbid')
    sources: dict[str, SourceSubmissionRule] = Field(
        default_factory=_default_source_submission_sources, max_length=64,
    )
    unknown: SourceSubmissionRule = Field(
        default_factory=lambda: SourceSubmissionRule(autofill=True, autosubmit=False),
    )

    @field_validator('sources', mode='before')
    @classmethod
    def normalize_source_keys(cls, value):
        if not isinstance(value, dict):
            return value
        if len(value) > 64:
            raise ValueError('At most 64 source policies are allowed')
        normalized = {}
        for raw_key, rule in value.items():
            if not isinstance(raw_key, str):
                raise ValueError('Source policy keys must be strings')
            key = raw_key.strip().casefold()
            if key == 'unknown' or not _SOURCE_POLICY_KEY.fullmatch(key):
                raise ValueError('Source policy key is invalid')
            if key in normalized:
                raise ValueError('Duplicate source policy key')
            normalized[key] = rule
        return normalized


class JobPreferences(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid', allow_inf_nan=False)
    desired_roles: list[ShortText] = Field(default_factory=list, max_length=30)
    employment_types: list[Literal['FULL_TIME', 'PART_TIME', 'CONTRACT', 'CONSULTING', 'PER_DIEM', 'TEMPORARY', 'INTERNSHIP']] = Field(default_factory=list, max_length=7)
    work_arrangements: list[Literal['REMOTE', 'HYBRID', 'ON_SITE']] = Field(default_factory=list, max_length=3)
    shifts: list[Literal['DAY', 'EVENING', 'NIGHT', 'FLEXIBLE']] = Field(default_factory=list, max_length=4)
    max_commute_miles: float | None = Field(default=None, ge=0, le=1000)
    max_commute_minutes: int | None = Field(default=None, ge=0, le=1440)
    travel_preference: ShortText = ''
    salary_expectations: ShortText = ''
    work_authorization: ShortText = ''
    sponsorship_needs: Literal['NOT_SPECIFIED', 'REQUIRED', 'NOT_REQUIRED'] = 'NOT_SPECIFIED'
    # MJ-REQ-107: explicit user-entered legal/attestation values. Empty means
    # unknown; MJobs never infers or invents any of these (fail-closed preflight).
    criminal_history_attestation: ShortText = ''
    minimum_age_attestation: ShortText = ''
    conflict_of_interest_disclosure: ShortText = ''
    legal_certifications: ShortText = ''
    non_compete_obligations: ShortText = ''
    career_goals: str = Field(default='', max_length=3000)
    avoid_terms: list[AvoidTerm] = Field(default_factory=list, max_length=50)
    sensitive_answer_policies: dict[SensitiveAnswerCategory, 'SensitiveAnswerPolicy'] = Field(
        default_factory=dict, max_length=6,
    )
    # User-confirmed exact wording is an ordinary classification override only;
    # legal/sensitive signals always take precedence in the shared classifier.
    reviewed_ordinary_questions: list[Annotated[str, Field(min_length=1, max_length=2000)]] = Field(
        default_factory=list, max_length=500,
    )
    reviewed_ordinary_question_proofs: dict[str, str] = Field(default_factory=dict)
    company_discovery: CompanyDiscoveryPreferences = Field(default_factory=CompanyDiscoveryPreferences)
    automation_switches: AutomationGlobalSwitches = Field(default_factory=AutomationGlobalSwitches)
    application_rules: ApplicationRuleSettings = Field(default_factory=ApplicationRuleSettings)
    source_submission_policy: SourceSubmissionPolicy = Field(default_factory=SourceSubmissionPolicy)
    application_route_preference: Literal['PREFER_VERIFIED', 'USER_CHOICE'] = 'PREFER_VERIFIED'
    # MJ-REQ-148: explicit opt-in for separate applications per evidence-proven
    # distinct submission channel. Default remains one application per job.
    application_channel_policy: Literal['SINGLE_APPLICATION', 'SEPARATE_APPLICATIONS'] = 'SINGLE_APPLICATION'
    form_preparation_enabled: bool = True

    @field_validator(*LEGAL_DECLARATION_FIELDS)
    @classmethod
    def normalize_legal_declaration(cls, value):
        # Single-line user wording, never reinterpreted. Whitespace-only withdraws.
        value = ' '.join(value.split())
        if not value.isprintable():
            raise ValueError('Legal declarations cannot contain control or hidden characters')
        return value

    @field_validator('reviewed_ordinary_questions')
    @classmethod
    def validate_reviewed_ordinary_questions(cls, value):
        if (len(value) != len(set(value))
                or any(not item.strip() or not item.isprintable() for item in value)):
            raise ValueError('Reviewed ordinary question wording must be unique, printable, and non-empty')
        return value

    @model_validator(mode='after')
    def validate_reviewed_ordinary_question_proofs(self):
        proofs = self.reviewed_ordinary_question_proofs
        if len(proofs) > 500 or any(
                question not in self.reviewed_ordinary_questions
                or proof != OWNER_SCREEN_ORDINARY_PROOF
                for question, proof in proofs.items()):
            raise ValueError('Reviewed ordinary question provenance is invalid')
        return self

    def sensitive_answer_policy_for(self, category: SensitiveAnswerCategory) -> 'SensitiveAnswerPolicy':
        """Return the stored policy or the safe review-required default."""
        return self.sensitive_answer_policies.get(category, SensitiveAnswerPolicy())

    @model_serializer(mode='wrap')
    def _preserve_legacy_default_shape(self, handler):
        # Default disabled/empty rules add no stored preference to existing
        # profiles, exports or restore payloads; configured rule sets serialize.
        data = handler(self)
        if data.get('application_rules') == {'enabled': False, 'rules': []}:
            data.pop('application_rules', None)
        if data.get('reviewed_ordinary_questions') == []:
            data.pop('reviewed_ordinary_questions', None)
        if data.get('reviewed_ordinary_question_proofs') == {}:
            data.pop('reviewed_ordinary_question_proofs', None)
        return data

    @field_validator('avoid_terms')
    @classmethod
    def normalize_avoid_terms(cls, values):
        normalized = []
        seen = set()
        for value in values:
            term = value.strip()
            if not term:
                raise ValueError('Avoid terms cannot be blank')
            key = term.casefold()
            if key not in seen:
                normalized.append(term)
                seen.add(key)
        return normalized


class SensitiveAnswerPolicy(BaseModel):
    """Explicit user preference for one sensitive application-answer category."""

    model_config = ConfigDict(strict=True, extra='forbid')
    mode: SensitiveAnswerMode = 'ALWAYS_REQUIRE_REVIEW'
    response: str | None = Field(default=None, max_length=500)

    @field_validator('response')
    @classmethod
    def normalize_response(cls, value):
        if value is None:
            return value
        value = value.strip()
        if not value:
            raise ValueError('Configured response cannot be blank')
        return value

    @model_validator(mode='after')
    def validate_response_mode(self):
        if self.mode == 'USE_CONFIGURED_RESPONSE' and self.response is None:
            raise ValueError('USE_CONFIGURED_RESPONSE requires an explicit response')
        if self.mode != 'USE_CONFIGURED_RESPONSE' and self.response is not None:
            raise ValueError('A response is allowed only for USE_CONFIGURED_RESPONSE')
        return self
