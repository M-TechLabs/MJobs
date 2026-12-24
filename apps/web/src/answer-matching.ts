export type AnswerMatchMethod = 'EXACT_NORMALIZATION' | 'FUZZY' | 'CURATED_SEMANTIC';

export type AnswerQuestionMatch = {method:AnswerMatchMethod;score:number};

export type AnswerConfidenceTier =
  'EXACT_APPROVED' | 'NORMALIZED_APPROVED' | 'STRONG_SEMANTIC' |
  'FUZZY_APPROVED' | 'GENERATED_FACTUAL' | 'UNKNOWN';

export type AnswerTierThresholds = Record<AnswerConfidenceTier, number>;

export const DEFAULT_ANSWER_TIER_THRESHOLDS: AnswerTierThresholds = {
  EXACT_APPROVED: 1,
  NORMALIZED_APPROVED: 0.99,
  STRONG_SEMANTIC: 0.95,
  FUZZY_APPROVED: 0.75,
  GENERATED_FACTUAL: 0.85,
  UNKNOWN: 0.30,
};

export type AnswerConfidence = {tier:AnswerConfidenceTier;score:number;reason:string};

export type ReusableAnswerCandidate = {
  id:string;
  question?:string;
  text:string;
  source:string;
  confidence:number;
  verified:boolean;
  user_approved:boolean;
};

export type SuggestedAnswer = {
  answer:ReusableAnswerCandidate;
  match:AnswerQuestionMatch;
};

export type AnswerSuggestionPolicy = {
  minimum_saved_answer_confidence:number;
  minimum_question_match_confidence:number;
  tier_thresholds?:Partial<AnswerTierThresholds>;
};

const sensitiveQuestion = /\b(?:race|racial|ethnic\w*|gender|sex|sexual orientation|disabilit\w*|disabled|veteran\w*|relig\w*|religion|religious affiliation|faith tradition|date of birth|birth date|(?:your|my|his|her|their|applicant'?s?)\s+age|marital|citizenship|citizen|authoriz\w*|work authorization|eligible to work|work eligibility|right to work|visa|sponsorship|criminal|convict\w*|felon\w*|background check|non[ -]?compete|conflict\w* of interest|minimum age|attest\w*|certif\w* under penalty|voluntary demographics?|demographic information|green\s+card|permanent\s+residen\w*)\b|\b(?:what|which)\s+(?:are\s+)?(?:your\s+)?(?:preferred\s+)?pronouns?\b|\b(?:what|which)\s+pronouns?\s+(?:do|would|should)\s+you\b/i;
const privateOrLegalQuestion = /\b(?:national origin|military service|served in the armed forces|social security(?: number)?|ssn|national id|arrest\w*|restrictive covenants?|legal certifications?|permi(?:tted|ssion) to work|allow\w* to work|medical\w*|health(?:care)?\s+(?:condition|status|history)|diagnos\w*|illness\w*|disease\w*|medication\w*|treatment\w*|cancer\w*\b(?!\s*(?:registry|registries|research|data|database|datasets?|analytics|screening|statistics|report|reports|policy|program|programs|center|centre|institute|trial|trials))|tumou?r\w*|chemotherapy|being\s+treated|treated\s+(?:for|with)|epilepsy|(?:depression|anxiety|adhd)(?!\s*(?:screening|research|registry|data|software|tools?|platforms?|apps?))|(?<!patient )(?<!patients )(?<!patient with )(?<!patients with )diabetes\b(?!\s*(?:registry|registries|research|data|database|datasets?|software|platforms?|tools?|systems?|management))|hospitaliz\w*|pregnan\w*|mental\s+(?:health|illness|condition|disorder)(?!\s*(?:software|platforms?|apps?|tools?|systems?|records?|data|services?|clinic|ehr|emr|electronic\s+health\s+records?|health\s+records?|practice\s+management|interoperability|billing|documentation|vendors?|products?|solutions?|registry|registries|research)))\b/i;
const sensitiveSalaryQuestion = /\b(?:(?:expected|desired|target|current|required|requested|anticipated|preferred|minimum|maximum|base|annual|hourly|starting|asking|offered)\s+(?:(?:acceptable|annual|hourly|base|total|monthly|daily|day|weekly|gross|net)\s+)?(?:salary|pay|compensation|wage)\b(?!\s*(?:trend|equity|benchmark|analysis|audit|survey|data|report|reports|adjustment|adjustments|adjusting|planning|plans?|strategy|strategies|structure|structures|framework|frameworks|policy|policies|philosophy|program|programs|cycle|cycles|model|models|modeling|budget|budgets))|(?:salary|pay|compensation|wage)\s+(?:expectation\w*|requirements?|needs?|history|range|desired|expected|requested|preferred|target)\b(?!\s*(?:trend|equity|benchmark|analysis|audit|survey|data|report|reports|adjustment|adjustments|adjusting|planning|plans?|strategy|strategies|structure|structures|framework|frameworks|policy|policies|philosophy|program|programs|cycle|cycles|model|models|modeling|budget|budgets))|total\s+(?:compensation|rewards|pay|remuneration)\b(?!\s*(?:trend|equity|benchmark|analysis|audit|survey|data|report|reports|adjustment|adjustments|adjusting|planning|plans?|strategy|strategies|structure|structures|framework|frameworks|policy|policies|philosophy|program|programs|cycle|cycles|model|models|modeling|budget|budgets))|(?:what|how\s+much)\s+(?:are|do)\s+you\s+(?:looking\s+to|expect\s+to|hoping\s+to|want\s+to|planning\s+to)\s+(?:make|earn)\b|(?:day|daily|hourly|weekly|monthly|annual|bill)\s+rate\b(?!\s+limit)|(?:your|my)\s+(?:current\s+|expected\s+|desired\s+|required\s+)?rate\b(?!\s+limit)|(?:your|my)\s+(?:salary|pay|compensation|wage)\b(?!\s*(?:adjustment|adjustments|adjusting|analysis|analytics|audit|audits|equity|trend|trends|benchmark|benchmarking|survey|data|report|reports))|(?:salary|pay|compensation|wage)\s+(?:are|is|would|will|do|did)\s+you\s+(?:currently\s+)?(?:looking\s+for|seeking|expecting|expect|desiring|desire|wanting|want|requiring|require|needing|need|requesting|request|anticipating|anticipate|considering|consider|asking(?:\s+for)?|hoping\s+for|preferring|prefer|liking|like)\b|(?:looking\s+for|seeking|expecting|expect|desiring|desire|wanting|want|requiring|require|needing|need|requesting|request|anticipating|anticipate|preferring|prefer)\s+(?:in\s+terms\s+of\s+|as\s+)?(?:a\s+|your\s+)?(?:salary|pay|compensation|wage|hourly\s+rate)\b(?!\s*(?:trend|equity|benchmark|analysis|audit|survey|data|report|course|training|negotiat))|how\s+much\s+(?:do\s+you\s+(?:currently\s+)?(?:earn|make|expect|require|need|want)|are\s+you\s+(?:looking\s+for|seeking|expecting)|(?:salary|pay|compensation|wage)\s+do\s+you\s+(?:expect|require|need|want)))\b/i;
const sensitiveLicenseQuestion = /\b(?:(?:professional|occupational|state|government|federal|driver'?s?|law|legal|medical|nursing|teaching|engineering|architect(?:ure)?|accounting|cpa|pe|attorney|bar|real\s+estate|insurance|financial|securities|pilot|pharmacist|dental|electrician|plumber|hvac|mechanic|contractor|cosmetologist|barber)\b(?:\s+[\w-]+){0,3}\s+licens(?:e|es|ure|ed)\b|licens(?:ed|ure)\s+(?:[\w-]+\s+){0,2}(?:attorney|lawyer|counsel|nurse|physician|doctor|therapist|counselor|pharmacist|architect|engineer|accountant|cpa|teacher|social\s+worker|psychologist|dentist|veterinarian|realtor|insurance\s+agent|financial\s+advisor|electrician|plumber|hvac|mechanic|contractor|cosmetologist|barber)\b|(?:admitted|member)\s+(?:to|of)\s+(?:the\s+)?(?:state\s+)?bar\b|(?:i\s+am|i['’]m|being)\s+(?:an?\s+)?(?:attorney|lawyer|cpa|licensed\s+[\w-]+|certified\s+[\w-]+)\b|bar\s+(?:admission|membership|exam)\b|(?:are|were)\s+you\s+(?:currently\s+)?(?:a\s+|an\s+)?(?:[\w-]+\s+){0,3}licens(?:ed|ure)\b(?!\s+to\s+(?:use|run|access|install|deploy|operate)\b)|(?:do|does|did|will|would|can)\s+you\s+(?:currently\s+)?(?:hold|possess|obtain|maintain|have|need|require)\s+(?!.*\b(?:software|product|application|open[ -]?source|trade\s+show)\b)(?:a\s+|an\s+|any\s+|your\s+)?(?:[\w'-]+\s+){0,3}licens(?:e|es|ure)\b(?!\s+(?:for\b|management\b|compliance\b|plate\b|agreement\b|terms?\b|fees?\b|keys?\b|to\s+(?:use|run|access|install|deploy|operate)\b))|licens(?:e|es|ure)\s+(?:do|did)\s+you\s+(?:currently\s+)?(?:hold|have|possess|need|require)\b|licens(?:e|es|ure|ed)\s+to\s+(?:practice|work\s+as|provide|perform|operate|teach|drive|sell)\b)\b/i;
const sensitiveAgeQuestion = /\b(?:how\s+old\s+are\s+you\b|(?:are|were)\s+you\s+(?:at\s+least\s+|over\s+|under\s+)?\d{1,3}(?=\s*(?:\+|plus)?\s*(?:years?\s*)?(?:of\s+age\s*)?(?:old\s*)?(?:or\s+(?:older|over|younger)|and\s+(?:older|over))?\s*[?.!]*(?:\s|$))|(?:are|were)\s+you\s+(?:older|younger)\s+than\s+(?:1[3-9]|2[0-1])\b|(?:1[3-9]|2[0-1])\s*(?:or\s+(?:older|younger)|and\s+(?:older|over))\b|(?:1[3-9]|2[0-1])\s*(?:\+\s*|plus\s*)?years?\s+(?:old|of\s+age)\b|(?:i\s+am|i['’]m|being|aged?)\s+(?:1[3-9]|2[0-1])\b|(?:i\s+am|i['’]m|being|aged?)\s+\d{1,3}\s+years?\s+(?:old|of\s+age)\b|\b(?:born|birth\s+year|year\s+of\s+birth|birthday|birthdate)\b)\b/i;
export const isSensitiveAnswerQuestion = (value:string) => sensitiveQuestion.test(value)||privateOrLegalQuestion.test(value)||sensitiveSalaryQuestion.test(value)||sensitiveLicenseQuestion.test(value)||sensitiveAgeQuestion.test(value)||personalHealthContext.test(value);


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
const knownHealthTerm = /^(?:asthma|epilepsy|diabetes|migraines?|seizures?|symptoms?)$/;
const personalHealthContext = /\b(?:(?:your|my)\s+(?:own\s+)?|i\s+(?:currently\s+)?(?:have|had|live with|living with|suffer from|was diagnosed with)\s+|i['’]m\s+(?:living with|diagnosed with)\s+|(?:do you (?:currently\s+)?(?:have|live with)|have you (?:ever\s+)?(?:had|experienced|been treated for))\s+)(?:asthma|epilepsy|diabetes|migraines?|seizures?|symptoms?)\b(?!\s+(?:patients?|clients?|registr(?:y|ies)|research|(?:management\s+)?software)\b)/i;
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


const firstPerson = /\b(?:i|i['’]m|i['’]ve|i['’]d|me|my|mine|myself)\b/i;

const safeProfessionalTopic = /\b(?:tools?|tooling|technolog(?:y|ies)|tech\s+stack|stacks?|software|platforms?|programming\s+languages?|languages?|frameworks?|libraries|databases?|systems?|services?|providers?|cloud|servers?|infrastructure|applications?|apps?|apis?|protocols?|equipment|machines?|devices?|hardware|networks?|pipelines?|workflows?|processes|procedures?|deployments?|configurations?|integrations?|tests?|testing|automation|scripts?|queries|data(?:sets?)?|models?|dashboards?|reports?|metrics?|code|repositories?|features?|releases?|products?|projects?|tasks?|responsibilities?|skills?|experience|background|roles?|positions?|titles?|job\s+titles?|education|degrees?|bachelor'?s?(?:\s+degree)?|master'?s?(?:\s+degree)?|availability|available|schedules?|shifts?|weekends?|weekdays?|remote|hybrid|onsite|relocation|relocate|travel|patients?|clients?|customers?|stakeholders?|teams?|permissions?|controls?|operations?|monitoring|observability|reliability|security|performance|scalability|migrations?|upgrades?|support|maintenance|troubleshooting|analysis|analytics|research|documentation|training|mentoring|collaboration|planning|design|architecture|development|implementation|installation|administration|management|leadership|ownership|delivery|reviews?|audits?|compliance|governance|adjustments?|budgets?|forecasting|modeling|reporting|encryption|privacy|verification|interface\s+design|tracking|offices?|palettes?|health\s+records?|ehr|emr|registry|registries|licensing|screening|incidents?|tickets?|requests?|approvals?|onboarding|backups?|accessibility|localization|internationalization|scripting|packaging|containers?|virtualization|networking|routing|storage|compute|identity|authentication|calculations?|cycles?|renewals?|safety|quality|sourcing|procurement|logistics|inventory|forecast(?:ing)?|reconciliation|policies|standards|guidelines|engineers?|developers?|analysts?|managers?|technicians?|specialists?|users?|invoices?|payroll|billing|accounts?|orders?|typescript|javascript|python|java|sql|c#|c\+\+|react|docker|kubernetes|terraform|ansible|aws|azure|linux|windows|git|jira|servicenow|salesforce|itsm|crm|excel|golang|rust|ci\s+cd|ci\/cd)\b/i;
const cSymbolTech = /(?<!\w)c(?:\+\+|#)(?!\w)/i;
const singleTechToken = /^[A-Za-z][A-Za-z0-9+#./-]{1,30}$/;

const healthTopic = /\b(?:asthma|epilepsy|seizures?|diabetes|cancer\w*|depression|anxiety|adhd|mental\s+(?:health|illness|condition|disorder)|pregnan\w*|hospitaliz\w*|medical\s+(?:condition|history|diagnosis|treatment|issue)|diagnos\w*|illness\w*|disease\w*|medication\w*|treatment\w*|blood\s+pressure|migraines?|disabilit\w*|chronic\s+pain|fatigue|recovery|symptoms?|tumou?r\w*|chemotherapy|being\s+treated|treated\s+(?:for|with))\b/i;
const professionalHealthContext = /\b(?:medical\s+software|ehr|emr|electronic\s+health\s+records?|health\s+records?|patients?|clinical|clinic|research|stud(?:y|ies)|trials?|registry|registries|epidemiolog\w*|public\s+health|mental\s+health\s+(?:software|ehr|emr|platforms?|tools?|systems?|records?|data))\b/i;
const payTopic = /\b(?:salary|pay|compensation|wage|income|earnings|day\s+rate|daily\s+rate|hourly\s+rate|weekly\s+rate|monthly\s+rate|annual\s+rate|minimum\s+acceptable\s+salary|total\s+compensation|earn(?:s|ed|ing)?|paid|remuneration|stipend|usd|dollars?)\b/i;
const credentialTopic = /\b(?:attorney|lawyer|cpa|pe\s+license|professional\s+license|licensed\s+(?:attorney|lawyer|cpa|nurse|physician|doctor|therapist|engineer|electrician|plumber|architect|accountant|teacher|pharmacist|social\s+worker|psychologist|dentist|veterinarian|realtor)|licensed\s+to\s+practice|admitted\s+to\s+(?:the\s+)?(?:state\s+)?bar|member\s+of\s+(?:the\s+)?(?:state\s+)?bar|bar\s+(?:admission|membership|exam)|professional\s+certification|legal\s+certifications?|certified\s+public\s+accountant|admitted\s+to\s+practice|(?:i\s+am|i['’]m)\s+(?:an?\s+)?(?:certified|licensed))\b/i;
const ageBirthTopic = /\b(?:born|birthdate|birthday|birth\s+date|date\s+of\s+birth|birth\s+year|year\s+of\s+birth|how\s+old\s+are\s+you|your\s+age|my\s+age|minimum\s+age|age\s+requirement|(?:i\s+am|i['’]m|being|aged?)\s+\d{1,3}\s+years?\s+old|(?:are|were)\s+you\s+\d{1,3}\s+years?\s+old|being\s+(?:1[3-9]|2[0-1])|(?:i\s+am|i['’]m|aged?)\s+\d{1,3}\b(?!\s*(?:years?\s+of\s+experience|years?\s+experienced|people|engineers|projects|servers|users|clients)))\b/i;
const citizenshipTopic = /\b(?:citizenship|citizen|green\s+card|permanent\s+residen\w*|work\s+authorization|authorized\s+to\s+work|eligible\s+to\s+work|right\s+to\s+work|legally\s+authorized|visa|sponsorship|national\s+origin|work\s+permit|residency\s+status|immigration\s+status|nationality|naturalized)\b/i;
const firstPersonCredentialStatement = /\b(?:i\s+(?:have|hold|held|possess|obtained|received|earned)|i['’]m)\b[^.!?]{0,40}\b(?:licen[cs]e|licen[cs]ed|certification|certified|credential|degree|diploma|bachelors?|masters?|ph\.?d)\b/i;

export const isRestrictedPersonalContent = (text: unknown): boolean => {
  if (typeof text !== 'string' || !text.trim() || text.length > 4000) return true;
  if (credentialTopic.test(text)) return true;
  if (firstPersonCredentialStatement.test(text)) return true;
  if (ageBirthTopic.test(text)) return true;
  if (citizenshipTopic.test(text)) return true;
  if (healthTopic.test(text)) {
    if (firstPerson.test(text) || !professionalHealthContext.test(text)) return true;
  }
  if (payTopic.test(text) && firstPerson.test(text)) return true;
  return false;
};

export const isSafeProfessionalTopic = (text: unknown): boolean => {
  if (typeof text !== 'string' || !text.trim() || text.length > 2000) return false;
  const normalized = text.trim().replace(/\s+/g, ' ');
  if (safeProfessionalTopic.test(normalized) || cSymbolTech.test(normalized)) return true;
  return singleTechToken.test(normalized) && !/^\d+$/.test(normalized);
};

export const isAutomaticQuestionAllowed = (question: unknown): boolean => {
  if (typeof question !== 'string' || !question.trim()) return false;
  if (isSensitiveSavedAnswerQuestion(question) || isRestrictedPersonalContent(question)) return false;
  return isSafeProfessionalTopic(question);
};

export const isAutomaticFactAllowed = (factText: unknown): boolean => {
  if (typeof factText !== 'string' || !factText.trim()) return false;
  if (isSensitiveSavedAnswerQuestion(factText) || isRestrictedPersonalContent(factText)) return false;
  return isSafeProfessionalTopic(factText);
};

// Check ability wording independently so "not unable" still differs from "unable".
const abilityNegation = /\b(?:unable|incapable|lack(?:s|ed|ing)?)\b/i;
const questionNegation = /\b(?:no|not|never|without|neither|nor|unavailable|cannot|can['’]t|won['’]t|wouldn['’]t|shouldn['’]t|couldn['’]t|didn['’]t|doesn['’]t|don['’]t|isn['’]t|aren['’]t|wasn['’]t|weren['’]t|haven['’]t|hasn['’]t|hadn['’]t|mustn['’]t)\b/i;
const fuzzyFillerWords=new Set(['a','an','the','please']);

const isNegatedQuestion = (value:string) => questionNegation.test(value);

export const normalizeAnswerQuestion = (value:string) => value.toLowerCase().match(/[a-z0-9]+/g)?.join(' ')||'';

const semanticQuestionKey = (value:string) => {
  const normalized=normalizeAnswerQuestion(value);
  // Normalize before curated rewrites to match the backend matcher ordering.
  return normalizeAnswerQuestion(normalized
    // Curate only ordinary weekend-availability paraphrases. Weekday, negated,
    // and sensitive/legal questions stay outside this equivalence.
    .replace(/\b(?:are you available (?:to work )?(?:on )?weekends|can you work (?:on )?weekends)\b/gi,'can you work weekends')
    // Keep relocation willingness distinct from travel and location terms.
    .replace(/\b(?:are you open to relocation|are you willing to relocate)\b/gi,'are you willing to relocate')
    .replace(/\b(coding|software development)\s+languages?\b/gi,'programming languages')
    // A narrow ordinary-question synonym; this is not a general semantic model.
    .replace(/\bcloud providers\b/gi,'cloud platforms')
    // Expand only the standard ITSM acronym, not adjacent service-desk wording.
    .replace(/\bitsm\b/gi,'it service management')
    // Expand this specific business-software acronym, not other CRM meanings.
    .replace(/\bcrm\b/gi,'customer relationship management')
    // Keep current, targeted, and desired role wording distinct by normalizing
    // the job-title synonym only within the role phrase.
    .replace(/\bjob titles\b/gi,'positions')
    .replace(/\bjob title\b/gi,'position')
    // These full question forms ask about a completed bachelor's credential;
    // studying toward it remains a different answer.
    .replace(/\bhave you (?:earned|completed) (?:a|your) bachelor(?:'|\s)?s degree\b/gi,'have you earned a bachelors degree')
    // Match only when the skill and every contextual word remain identical.
    .replace(/\bdo you have experience (?:with|using)\b/gi,'have you used')
    .replace(/\b(what|which)\b/gi,'which')
    .replace(/\bworked with\b/gi,'used')
    // Whole-phrase shorthand only, matching the backend matcher.
    .replace(/\btech stack\b/gi,'technology stack'));
};

// Symbols such as + and #, and non-ASCII letters, can carry meaning. Keep this
// set identical to the server's sentence punctuation.
const onlyPresentationDiffers = (question:string,savedQuestion:string) => {
  const fold=(value:string)=>value.toLowerCase().replace(/[\s.,;:?!'"’‘“”()\[\]{}\-–—_*\/…¿¡？！。，：；]+/g,' ').trim();
  return fold(question)===fold(savedQuestion);
};

export function savedAnswerConfidence(match:AnswerQuestionMatch|null|undefined):AnswerConfidence {
  if(match&&match.method==='EXACT_NORMALIZATION'&&match.score===1)
    return {tier:'EXACT_APPROVED',score:1,reason:'IDENTICAL_QUESTION'};
  if(match&&match.method==='EXACT_NORMALIZATION'&&match.score===0.99)
    return {tier:'NORMALIZED_APPROVED',score:0.99,reason:'CASE_SPACING_OR_PUNCTUATION_VARIANT'};
  if(match&&match.method==='CURATED_SEMANTIC'&&match.score===0.95)
    return {tier:'STRONG_SEMANTIC',score:0.95,reason:'CURATED_PARAPHRASE'};
  if(match&&match.method==='FUZZY'&&Number.isFinite(match.score)&&match.score>0&&match.score<0.99)
    return {tier:'FUZZY_APPROVED',score:match.score,reason:'HIGH_WORDING_OVERLAP'};
  return {tier:'UNKNOWN',score:0.30,reason:'NO_MATCH_EVIDENCE'};
}

export function normalizeAnswerTierThresholds(value:Partial<AnswerTierThresholds>|undefined):AnswerTierThresholds {
  const thresholds={...DEFAULT_ANSWER_TIER_THRESHOLDS};
  if(!value||typeof value!=='object')return thresholds;
  for(const tier of Object.keys(DEFAULT_ANSWER_TIER_THRESHOLDS) as AnswerConfidenceTier[]) {
    const configured=value[tier];
    if(typeof configured==='number'&&Number.isFinite(configured)&&configured>=0&&configured<=1)
      thresholds[tier]=configured;
  }
  return thresholds;
}

export function answerConfidenceAllowed(confidence:AnswerConfidence,
  policy:Pick<AnswerSuggestionPolicy,'tier_thresholds'>,):boolean {
  if(confidence.tier==='UNKNOWN')return false;
  const thresholds=normalizeAnswerTierThresholds(policy.tier_thresholds);
  return confidence.score>=thresholds[confidence.tier];
}

const tokenEditDistance = (left:string[],right:string[]) => {
  let previous=Array.from({length:right.length+1},(_,index)=>index);
  for(let row=1;row<=left.length;row++) {
    const current=[row];
    for(let column=1;column<=right.length;column++) {
      current.push(Math.min(
        current[current.length-1]+1,
        previous[column]+1,
        previous[column-1]+(left[row-1]===right[column-1]?0:1),
      ));
    }
    previous=current;
  }
  return previous[previous.length-1];
};

export function matchAnswerQuestion(question:string,savedQuestion:string):AnswerQuestionMatch|null {
  if(!isAutomaticQuestionAllowed(question)||!isAutomaticQuestionAllowed(savedQuestion))return null;
  const normalized=normalizeAnswerQuestion(question);
  const saved=normalizeAnswerQuestion(savedQuestion);
  if(!normalized||!saved)return null;
  // Edit distance can hide a one-token polarity reversal behind a high score.
  if(isNegatedQuestion(question)!==isNegatedQuestion(savedQuestion))return null;
  if(abilityNegation.test(question)!==abilityNegation.test(savedQuestion))return null;
  // Identical text scores 1.00; a presentation-only variant scores 0.99.
  if(normalized===saved)return onlyPresentationDiffers(question,savedQuestion)
    ?{method:'EXACT_NORMALIZATION',score:question.trim()===savedQuestion.trim()?1:0.99}:null;
  if(semanticQuestionKey(question)===semanticQuestionKey(savedQuestion))
    return {method:'CURATED_SEMANTIC',score:0.95};

  const left=normalized.split(' ');
  const right=saved.split(' ');
  const leftCore=left.filter(word=>!fuzzyFillerWords.has(word));
  const rightCore=right.filter(word=>!fuzzyFillerWords.has(word));
  // Fuzzy matching allows only no-meaning filler word differences; token
  // substitutions, insertions and deletions of anything else are rejected.
  if(!leftCore.length||leftCore.length!==rightCore.length||
     leftCore.some((word,index)=>word!==rightCore[index]))return null;
  const length=Math.max(left.length,right.length);
  if(length>40)return null;
  const distance=tokenEditDistance(left,right);
  // Round half up at three decimals identically to the Python matcher.
  const thousandths=Math.floor(((length-distance)*2000+length)/(2*length));
  const score=thousandths/1000;
  if(score<0.75)return null;
  return {method:'FUZZY',score};
}

export function suggestAnswers(question:string,answers:ReusableAnswerCandidate[],policy:AnswerSuggestionPolicy={
  minimum_saved_answer_confidence:80,minimum_question_match_confidence:0.75,
}):SuggestedAnswer[] {
  if(!isAutomaticQuestionAllowed(question))return [];
  const minimumConfidence=policy.minimum_saved_answer_confidence;
  const minimumMatch=policy.minimum_question_match_confidence;
  if(!Number.isInteger(minimumConfidence)||minimumConfidence<80||minimumConfidence>100||
     !Number.isFinite(minimumMatch)||minimumMatch<0.75||minimumMatch>1)return [];
  const matches=answers.flatMap(answer=>{
    if(!answer.question?.trim()||!answer.text.trim()||!answer.source.trim()||
       answer.verified!==true||answer.user_approved!==true||
       !Number.isFinite(answer.confidence)||answer.confidence<minimumConfidence||answer.confidence>100||
       !isAutomaticQuestionAllowed(answer.question)||isRestrictedPersonalContent(answer.text))return [];
    const match=matchAnswerQuestion(question,answer.question);
    return match&&match.score>=minimumMatch&&answerConfidenceAllowed(savedAnswerConfidence(match),policy)
      ?[{answer,match}]:[];
  });
  // Different approved values require review even when the conflicting match
  // would fall outside the three suggestions shown by the legacy picker.
  if(new Set(matches.map(({answer})=>answer.text.trim().replace(/\s+/g,' '))).size>1)return [];
  return matches.sort((left,right)=>right.match.score-left.match.score||left.answer.id.localeCompare(right.answer.id)).slice(0,3);
}
