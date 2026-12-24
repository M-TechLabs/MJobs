import { isSensitiveAnswerQuestion } from './answer-matching';

// Match a conservative ASCII subset of the complete professional-use grammar
// in services/answers/review.py; Unicode casefold/whitespace equivalence is not assumed.
// These exceptions apply only to saved candidates already admitted by the API;
// the existing active-question and general-matching policy is unchanged.
const medicalSoftwareUse = /^(?:(?:which|what) medical software (have you used|did you use|do you use)|(have you used|did you use|do you use) medical software)(?: (.+))?$/;
const genericMedicalSoftwareUse = /^(?:medical software|medical software (?:experience|background|tools?|platforms?|systems?|applications?|products?|vendors?)|(?:do|did) you (?:have|get) (?:any )?(?:experience|background) (?:with|using|in) medical software|(?:what|how) (?:is|was) your (?:experience|background) (?:with|using|in) medical software|how have you used medical software|how have you worked with medical software)$/;
const medicalSoftware = /\bmedical[ \t\n\v\f\r]+software\b/gi;
const workContexts = new Set(['at work', 'in clinical practice', 'in a clinical setting', 'in your role']);
const professionalNouns = new Set(['patients', 'clients', 'registry', 'registries']);
const clinicalTargets = new Set(['care plans', 'documentation', 'outcomes', 'records', 'workflows']);
const nonDescriptors = new Set([
  'about', 'alongside', 'and', 'as', 'for', 'from', 'including', 'of', 'or', 'that', 'then',
  'to', 'when', 'which', 'while', 'who', 'with', 'without',
  'i', 'me', 'my', 'mine', 'myself', 'our', 'own', 'personal', 'personally', 'self', 'us',
  'you', 'your', 'yours', 'yourself',
]);
const knownHealthTerm = /^(?:asthma|diabetes|migraines?|seizures?|symptoms?)$/;
const personalHealthContext = /\b(?:(?:your|my)\s+(?:own\s+)?|(?:do you (?:currently\s+)?(?:have|live with)|have you (?:ever\s+)?(?:had|experienced|been treated for))\s+)(?:asthma|diabetes|migraines?|seizures?|symptoms?)\b(?!\s+(?:patients?|clients?|registr(?:y|ies)|research|(?:management\s+)?software)\b)/i;
const personalBloodPressure = /\b(?:your|my)\s+(?:own\s+)?blood\s+pressure\b/i;

function isProfessionalMedicalSoftwareQuestion(question: string): boolean {
  // Withhold the exception for unsupported characters rather than treating JS
  // lowercasing/trim as Python casefold/strip (for example long-s or a BOM).
  if (/[^\x09-\x0D\x20-\x7E]/.test(question)) return false;
  const normalized = question.toLowerCase()
    .replace(/[ \t\n\v\f\r]+/g, ' ').replace(/^ +| +$/g, '').replace(/\? *$/, '').replace(/ +$/, '');
  if (genericMedicalSoftwareUse.test(normalized)) return true;
  const match = medicalSoftwareUse.exec(normalized);
  if (!match) return false;
  const [, openUse, yesNoUse, context] = match;
  if (context === undefined) return (openUse || yesNoUse) !== 'do you use';
  if (workContexts.has(context)) return true;
  const words = context.replace(/ while traveling$/, '').split(' ');
  if (words.length < 3 || words[0] !== 'to' || !['manage', 'monitor', 'track', 'record', 'document'].includes(words[1]))
    return false;
  const target = words.slice(2);
  if (target.length > 3 || !target.every(word => /^[a-z]+$/.test(word))) return false;
  const [first, ...rest] = target;
  if (rest.some(word => nonDescriptors.has(word))) return false;
  if (first === 'your') return rest.length > 0 && professionalNouns.has(rest[rest.length - 1]);
  if (nonDescriptors.has(first)) return false;
  if (professionalNouns.has(target[target.length - 1])) return true;
  const subject = rest.join(' ');
  if (first === 'patient' || first === 'patients')
    return clinicalTargets.has(subject) || subject === 'blood pressure' || knownHealthTerm.test(subject);
  return (first === 'clinical' || first === 'clinic') && clinicalTargets.has(subject);
}

/** Withhold private saved prompts without rejecting the API's professional-use wording. */
export function isSensitiveSavedAnswerQuestion(question: string): boolean {
  if (typeof question !== 'string' || !question.trim()) return true;
  if (personalHealthContext.test(question) || personalBloodPressure.test(question)) return true;
  if (!isProfessionalMedicalSoftwareQuestion(question)) return isSensitiveAnswerQuestion(question);
  // Exempt only the complete professional phrase; other sensitive cues still apply.
  return isSensitiveAnswerQuestion(question.replace(medicalSoftware, 'software'));
}
