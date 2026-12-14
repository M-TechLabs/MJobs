/**
 * Reviewed-input automation confidence for the application preview.
 *
 * This is an evidence classification, not a calibrated score. It reads only
 * already-persisted, profile-scoped review inputs and never derives a number,
 * a match-score surrogate, a threshold or a submission gate. A calibrated
 * automation-confidence producer does not exist, so `calibratedAutomationConfidence`
 * stays explicitly unavailable and external submission stays OFF.
 */
export type PreviewConfidenceState = 'COMPLETE' | 'BLOCKED' | 'STALE' | 'UNKNOWN';

export type PreviewConfidenceEvidenceStatus = 'PASS' | 'FAIL' | 'STALE' | 'ABSENT';

export type PreviewConfidenceEvidence = {
  code: string;
  status: PreviewConfidenceEvidenceStatus;
  detail: string;
};

export type PreviewConfidenceDocument = {
  id: string;
  kind: string;
  version: number;
  application_id?: string;
  profile_id?: string;
  preview_text?: string | null;
  preview_error?: string | null;
  avoid_list_error?: string | null;
  missing_fact_ids?: string[];
};

export type PreviewConfidencePreflight = {
  result: 'PASS' | 'FAIL' | 'UNKNOWN';
  reason?: string | null;
  observed_at?: string;
  is_current?: boolean | null;
  profile_version?: string;
  document_version?: number;
  route_id?: string;
  missing?: { question_id: string; question: string }[];
};

export type PreviewConfidenceApplication = {
  id: string;
  profile_id: string;
  job_id: string;
  profile_version: string;
  document_version: number;
  route_id?: string;
  route_choices?: { route_id: string; requested_mode?: string; state?: string }[];
  question_preflight?: PreviewConfidencePreflight | null;
  adapter_knowledge?: {
    provider?: string | null;
    adapter_status?: string;
    external_submission_enabled?: boolean;
  } | null;
};

export type ReviewedAnswerExport = { documentId: string; text: string | null };

export type PreviewConfidence = {
  state: PreviewConfidenceState;
  reasons: string[];
  evidence: PreviewConfidenceEvidence[];
  questionPreflight: {
    result: 'PASS' | 'FAIL' | 'UNKNOWN' | 'NOT_RECORDED';
    current: boolean | null;
    unresolved: number;
  };
  calibratedAutomationConfidence: {
    available: false;
    value: null;
    note: string;
  };
  externalSubmission: 'OFF';
};

const CALIBRATED_NOTE =
  'No calibrated automation-confidence score is produced or saved; this is reviewed-input evidence only.';

function newest(documents: PreviewConfidenceDocument[], kind: string) {
  return documents
    .filter(document => document.kind === kind)
    .sort((left, right) => right.version - left.version)[0];
}

function hasText(value: string | null | undefined): value is string {
  return typeof value === 'string' && value.trim().length > 0;
}

/**
 * Classify the evidence a reviewer can see for one selected application.
 *
 * Precedence is fixed so noncurrent or failed evidence can never read as
 * COMPLETE: profile isolation, then confirmed validation failures (BLOCKED),
 * then noncurrent revisions (STALE), then missing evidence (UNKNOWN), and only
 * then COMPLETE.
 */
export function derivePreviewConfidence(input: {
  application: PreviewConfidenceApplication;
  documents: PreviewConfidenceDocument[];
  answerExportText: ReviewedAnswerExport | null;
  expectedProfileId: string;
}): PreviewConfidence {
  const { application, documents, answerExportText, expectedProfileId } = input;
  const evidence: PreviewConfidenceEvidence[] = [];
  const preflight = application.question_preflight ?? null;
  const questionPreflight: PreviewConfidence['questionPreflight'] = {
    result: preflight?.result ?? 'NOT_RECORDED',
    current: preflight ? preflight.is_current ?? null : null,
    unresolved: preflight?.missing?.length ?? 0,
  };

  if (application.profile_id !== expectedProfileId) {
    // Refuse before reading any evidence so another profile's records can
    // neither contribute factors nor leak through the rendered wording.
    return {
      state: 'UNKNOWN',
      reasons: ['Evidence is scoped to another profile and was not read.'],
      evidence: [],
      questionPreflight: { result: 'NOT_RECORDED', current: null, unresolved: 0 },
      calibratedAutomationConfidence: { available: false, value: null, note: CALIBRATED_NOTE },
      externalSubmission: 'OFF',
    };
  }

  const resume = newest(documents, 'resume');
  const coverLetter = newest(documents, 'cover-letter');
  const answerExport = newest(documents, 'application-answer-export');
  const routeChoice = application.route_id
    ? (application.route_choices ?? []).find(choice => choice.route_id === application.route_id)
    : undefined;

  const blocked: PreviewConfidenceEvidence[] = [];
  const stale: PreviewConfidenceEvidence[] = [];
  const absent: PreviewConfidenceEvidence[] = [];

  if (preflight) {
    if (preflight.result === 'FAIL') {
      blocked.push({
        code: 'QUESTION_PREFLIGHT_FAILED',
        status: 'FAIL',
        detail: `Question preflight failed: ${preflight.reason || 'reason unavailable'}.`,
      });
    } else if (preflight.result === 'UNKNOWN') {
      absent.push({
        code: 'QUESTION_PREFLIGHT_UNKNOWN',
        status: 'ABSENT',
        detail: 'Question preflight result is UNKNOWN; no supported preflight evidence is saved.',
      });
    }
    if ((preflight.missing ?? []).length > 0) {
      blocked.push({
        code: 'UNRESOLVED_REQUIRED_QUESTIONS',
        status: 'FAIL',
        detail: `Unresolved required questions: ${(preflight.missing ?? []).length}.`,
      });
    }
    if (preflight.is_current !== true) {
      stale.push({
        code: 'QUESTION_PREFLIGHT_NONCURRENT',
        status: 'STALE',
        detail: 'Saved question preflight belongs to an older profile, document or route revision.',
      });
    }
    if (preflight.profile_version !== undefined
        && preflight.profile_version !== application.profile_version) {
      stale.push({
        code: 'PROFILE_REVISION_MISMATCH',
        status: 'STALE',
        detail: 'Saved question preflight profile revision differs from the selected application.',
      });
    }
    if (preflight.document_version !== undefined
        && preflight.document_version !== application.document_version) {
      stale.push({
        code: 'DOCUMENT_REVISION_MISMATCH',
        status: 'STALE',
        detail: 'Saved question preflight document revision differs from the selected application.',
      });
    }
    if (preflight.route_id !== undefined && preflight.route_id !== application.route_id) {
      stale.push({
        code: 'ROUTE_REVISION_MISMATCH',
        status: 'STALE',
        detail: 'Saved question preflight route differs from the selected application route.',
      });
    }
  } else {
    absent.push({
      code: 'QUESTION_PREFLIGHT_ABSENT',
      status: 'ABSENT',
      detail: 'No saved question preflight exists for this application.',
    });
  }

  if (resume) {
    if (resume.version !== application.document_version) {
      stale.push({
        code: 'RESUME_REVISION_NONCURRENT',
        status: 'STALE',
        detail: `Saved resume is version ${resume.version} but the selected application is revision ${application.document_version}.`,
      });
    }
    if (resume.preview_error) {
      blocked.push({
        code: 'RESUME_VALIDATION_FAILED',
        status: 'FAIL',
        detail: 'Saved resume failed preview validation.',
      });
    }
    if (resume.avoid_list_error) {
      blocked.push({
        code: 'RESUME_AVOID_LIST_BLOCKED',
        status: 'FAIL',
        detail: 'Saved resume is blocked by the current avoid list.',
      });
    }
    if ((resume.missing_fact_ids ?? []).length > 0) {
      blocked.push({
        code: 'RESUME_SOURCE_FACTS_MISSING',
        status: 'FAIL',
        detail: 'Saved resume references source facts that are no longer available.',
      });
    }
    if (!hasText(resume.preview_text) && !resume.preview_error) {
      absent.push({
        code: 'RESUME_PREVIEW_UNVERIFIED',
        status: 'ABSENT',
        detail: 'Saved resume has no validated preview readback.',
      });
    }
  } else {
    absent.push({
      code: 'RESUME_ABSENT',
      status: 'ABSENT',
      detail: 'No saved resume document exists for this application.',
    });
  }

  if (coverLetter) {
    if (coverLetter.version !== application.document_version) {
      stale.push({
        code: 'COVER_LETTER_REVISION_NONCURRENT',
        status: 'STALE',
        detail: `Saved cover letter is version ${coverLetter.version} but the selected application is revision ${application.document_version}.`,
      });
    }
    if (coverLetter.preview_error) {
      blocked.push({
        code: 'COVER_LETTER_VALIDATION_FAILED',
        status: 'FAIL',
        detail: 'Saved cover letter failed preview validation.',
      });
    }
    if (coverLetter.avoid_list_error) {
      blocked.push({
        code: 'COVER_LETTER_AVOID_LIST_BLOCKED',
        status: 'FAIL',
        detail: 'Saved cover letter is blocked by the current avoid list.',
      });
    }
    if (!hasText(coverLetter.preview_text) && !coverLetter.preview_error) {
      absent.push({
        code: 'COVER_LETTER_PREVIEW_UNVERIFIED',
        status: 'ABSENT',
        detail: 'Saved cover letter has no validated preview readback.',
      });
    }
  } else {
    absent.push({
      code: 'COVER_LETTER_ABSENT',
      status: 'ABSENT',
      detail: 'No saved cover letter document exists for this application.',
    });
  }

  if (!application.job_id) {
    absent.push({
      code: 'JOB_ABSENT',
      status: 'ABSENT',
      detail: 'The selected application has no saved job identity.',
    });
  }
  if (!application.route_id) {
    absent.push({
      code: 'ROUTE_ABSENT',
      status: 'ABSENT',
      detail: 'The selected application has no saved route.',
    });
  } else if (!routeChoice) {
    absent.push({
      code: 'ROUTE_CHOICE_ABSENT',
      status: 'ABSENT',
      detail: 'No saved route choice matches the selected application route.',
    });
  }

  if (!answerExport) {
    absent.push({
      code: 'ANSWER_EXPORT_ABSENT',
      status: 'ABSENT',
      detail: 'No reviewed answer export is saved for this application.',
    });
  } else if (!answerExportText || !hasText(answerExportText.text)) {
    absent.push({
      code: 'ANSWER_EXPORT_UNREADABLE',
      status: 'ABSENT',
      detail: 'The saved reviewed answer export could not be read back.',
    });
  } else if (answerExportText.documentId !== answerExport.id
             || (answerExport.application_id !== undefined
                 && answerExport.application_id !== application.id)) {
    absent.push({
      code: 'ANSWER_EXPORT_MISMATCH',
      status: 'ABSENT',
      detail: 'The reviewed answer readback does not belong to the selected application export.',
    });
  }

  if (blocked.length > 0) {
    return {
      state: 'BLOCKED',
      reasons: ['Saved evidence is present but failed validation.'],
      evidence: [...blocked, ...stale, ...absent],
      questionPreflight,
      calibratedAutomationConfidence: { available: false, value: null, note: CALIBRATED_NOTE },
      externalSubmission: 'OFF',
    };
  }

  if (stale.length > 0) {
    return {
      state: 'STALE',
      reasons: ['Saved evidence is not current for the selected profile, document or route revision.'],
      evidence: [...stale, ...absent],
      questionPreflight,
      calibratedAutomationConfidence: { available: false, value: null, note: CALIBRATED_NOTE },
      externalSubmission: 'OFF',
    };
  }

  if (absent.length > 0) {
    return {
      state: 'UNKNOWN',
      reasons: ['Required review evidence is missing or unreadable.'],
      evidence: absent,
      questionPreflight,
      calibratedAutomationConfidence: { available: false, value: null, note: CALIBRATED_NOTE },
      externalSubmission: 'OFF',
    };
  }

  return {
    state: 'COMPLETE',
    reasons: [
      'Reviewed inputs are current and agree: job, route, selected resume and cover-letter revisions, and the reviewed answer export.',
    ],
    evidence: [
      { code: 'JOB', status: 'PASS', detail: `Job ${application.job_id} is saved on the selected application.` },
      {
        code: 'ROUTE',
        status: 'PASS',
        detail: `Route choice ${routeChoice?.requested_mode ?? 'DEFAULT'} (${routeChoice?.state ?? 'UNKNOWN'}) matches the selected application route.`,
      },
      {
        code: 'RESUME',
        status: 'PASS',
        detail: `Resume version ${resume?.version ?? application.document_version} matches the selected document revision.`,
      },
      {
        code: 'COVER_LETTER',
        status: 'PASS',
        detail: `Cover letter version ${coverLetter?.version ?? application.document_version} matches the selected document revision.`,
      },
      { code: 'ANSWER_EXPORT', status: 'PASS', detail: 'Reviewed answer export was read back from its saved document.' },
      {
        code: 'QUESTION_PREFLIGHT',
        status: 'PASS',
        detail: 'Question preflight passed for the current profile, document and route revision.',
      },
    ],
    questionPreflight,
    calibratedAutomationConfidence: { available: false, value: null, note: CALIBRATED_NOTE },
    externalSubmission: 'OFF',
  };
}

const PREFLIGHT_LABEL: Record<PreviewConfidence['questionPreflight']['result'], string> = {
  PASS: 'PASS',
  FAIL: 'FAIL',
  UNKNOWN: 'UNKNOWN',
  NOT_RECORDED: 'NOT RECORDED',
};

/**
 * Render the reviewed-input confidence row. It performs no reads and no writes
 * of its own; every input is already part of the selected application readback.
 */
export function ApplicationPreviewConfidence({
  application,
  documents,
  answerExportText,
  expectedProfileId,
}: {
  application: PreviewConfidenceApplication;
  documents: PreviewConfidenceDocument[];
  answerExportText: ReviewedAnswerExport | null;
  expectedProfileId: string;
}) {
  const confidence = derivePreviewConfidence({ application, documents, answerExportText, expectedProfileId });
  const preflight = confidence.questionPreflight;
  const currentness = preflight.current === true ? 'current'
    : preflight.current === false ? 'not current' : 'currentness unknown';

  return (
    <>
      <dt>Automation confidence</dt>
      <dd>
        <p>
          <strong>{confidence.state}</strong> — reviewed-input evidence, not a calibrated score.
        </p>
        <p>{confidence.reasons[0]}</p>
        {confidence.evidence.length > 0 && (
          <ul aria-label="Automation confidence evidence">
            {confidence.evidence.map(item => (
              <li key={item.code}>
                {item.code} · {item.status} — {item.detail}
              </li>
            ))}
          </ul>
        )}
        <p>
          Question preflight: {PREFLIGHT_LABEL[preflight.result]} ({currentness})
          {preflight.unresolved > 0 ? `, ${preflight.unresolved} unresolved` : ''}.
        </p>
        <p>{confidence.calibratedAutomationConfidence.note} External submission remains OFF.</p>
      </dd>
    </>
  );
}
