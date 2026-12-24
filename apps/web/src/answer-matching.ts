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

const sensitiveQuestion = /\b(race|ethnic\w*|gender|sex|sexual orientation|disabilit\w*|veteran\w*|relig\w*|date of birth|birth date|age|marital|citizenship|citizen|authoriz\w*|work authorization|eligible to work|work eligibility|right to work|visa|sponsorship|criminal|convict\w*|felon\w*|background check|salary expectation\w*|salary range|desired compensation|compensation expectation\w*|non[ -]?compete|conflict\w* of interest|minimum age|attest\w*|certif\w* under penalty)\b/i;
// Check ability wording independently so "not unable" still differs from "unable".
const abilityNegation = /\b(?:unable|incapable|lack(?:s|ed|ing)?)\b/i;
const questionNegation = /\b(?:no|not|never|without|neither|nor|unavailable|cannot|can['’]t|won['’]t|wouldn['’]t|shouldn['’]t|couldn['’]t|didn['’]t|doesn['’]t|don['’]t|isn['’]t|aren['’]t|wasn['’]t|weren['’]t|haven['’]t|hasn['’]t|hadn['’]t|mustn['’]t)\b/i;
const fuzzyFillerWords=new Set(['a','an','the','please']);

const privateOrLegalQuestion = /\b(?:national origin|military service|served in the armed forces|social security(?: number)?|ssn|national id|arrest\w*|expected salary|expected compensation|salary requirements?|restrictive covenants?|legal certifications?|(?:at least |over |under )?\d{1,3}\s*(?:(?:\+\s*)?years?\s*(?:of age|old|or older)|\+\s*years?\b(?!\s+(?:experience|working|work|of\s+(?:[\w.+#/-]+\s+)*(?:experience|working|work))\b))|permi(?:tted|ssion) to work|allow\w* to work|medical\w*|health(?:care)?\s+(?:condition|status|history)|diagnos\w*|illness\w*|disease\w*|medication\w*|treatment\w*)\b/i;
// Keep these bounded lexical concepts aligned with services/answers/review.py:
// any applicant age/birth question, and any attestation that information is
// true, accurate, correct or complete.
const ageOrBirthQuestion = /(?:\bhow\s+old\s+(?:are|were)\s+you\b|\bhow\s+old\s+is\s+(?:the\s+)?(?:applicant|candidate)\b|\bbirth\w*\b|\bdob\b|\bages?\b|\baged\b|\b(?:were|was)\s+you\s+born\b|\byou\s+(?:were|was)\s+born\b|\b(?:are|were)\s+you\s+(?:(?:legally\s+)?(?:an?\s+)?(?:adult|minor)|old\s+enough)\b|(?:\b(?:are|were)\s+you\s+(?:(?:at\s+least|over|under|older\s+than|younger\s+than|above|below)\s+)?(?:[0-9]{1,3}|eighteen|nineteen|twenty(?:[-\s]?one)?)\b(?:\s*(?:\+|plus|or\s+(?:older|younger|more|over)|and\s+over|years?\b))?|\b(?:at\s+least|over|under|older\s+than|younger\s+than|above|below|minimum\s+age(?:\s+of)?)\s+(?:[0-9]{1,3}|eighteen|nineteen|twenty(?:[-\s]?one)?)\b|\b(?:1[0-9]|[2-9][0-9])\s*(?:\+|plus)(?=\s*(?:years?\b|or\s+(?:older|more)\b|[?.!]|$)))(?!\s*(?:years?\s+)?(?:of\s+)?(?:[\w.+#/-]+\s+)*(?:experience|working|work)\b))/i;
const truthOrAccuracy = '(?:true|truthful|untrue|accurate|inaccurate|correct|incorrect|complete|incomplete|factual|accuracy|correctness|truthfulness)';
const informationTerms = '(?:information|answers?|responses?|application|details|statements?|particulars)';
const attestationQuestion = new RegExp(
  `(?:\\b(?:declar\\w*|swear\\w*|swore|sworn|affirm\\w*|attest\\w*|certif\\w*|acknowledg\\w*|confirm\\w*|agree\\w*|warrant\\w*|represent\\w*|assur\\w*|assert\\w*|vouch\\w*)\\b[\\s\\S]*\\b${truthOrAccuracy}\\b` +
  `|\\b(?:is|are|was|were)\\s+(?:all\\s+)?(?:the\\s+|your\\s+|my\\s+|our\\s+)?${informationTerms}\\b[\\s\\S]*\\b${truthOrAccuracy}\\b` +
  `|\\b${informationTerms}\\b[\\s\\S]*\\b(?:is|are|was|were)\\b[\\s\\S]*\\b${truthOrAccuracy}\\b` +
  `|\\b(?:attest\\w*|certif(?:y|ies)|under\\s+penalty|sworn|affidavit|legal\\s+certif\\w*)\\b` +
  `|\\b(?:true\\s+and\\s+(?:complete|correct)|accurate\\s+and\\s+complete)\\b)`,
  'i',
);

// Bounded restricted personal-content cues, aligned with services/answers/review.py.
const restrictedFirstPerson = /\b(?:i|i['’]m|i['’]ve|i['’]d|me|my|mine|myself)\b/i;
const restrictedHealthTopic = /\b(?:ptsd|post[-\s]?traumatic\s+stress(?:\s+disorder)?|asthma|epilepsy|seizures?|diabetes|cancer\w*|depression|anxiety|adhd|mental\s+(?:health|illness|condition|disorder)|pregnan\w*|hospitaliz\w*|medical\s+(?:condition|history|diagnosis|treatment|issue)|diagnos\w*|illness\w*|disease\w*|medication\w*|treatment\w*|blood\s+pressure|migraines?|disabilit\w*|chronic\s+(?:pain|illness|condition)|fatigue|recovery|symptoms?|tumou?r\w*|chemotherapy|being\s+treated|treated\s+(?:for|with))\b/i;
const restrictedProfessionalHealthContext = /\b(?:medical\s+software|ehr|emr|electronic\s+health\s+records?|health\s+records?|patients?|clinical|clinic|research|stud(?:y|ies)|trials?|registry|registries|epidemiolog\w*|public\s+health|mental\s+health\s+(?:software|ehr|emr|platforms?|tools?|systems?|records?|data))\b/i;
const restrictedPayTopic = /\b(?:salary|pay|compensation|wage|income|earnings|day\s+rate|daily\s+rate|hourly\s+rate|weekly\s+rate|monthly\s+rate|annual\s+rate|minimum\s+acceptable\s+salary|total\s+compensation|earn(?:s|ed|ing)?|paid|remuneration|stipend|usd|dollars?)\b/i;
const restrictedCredentialTopic = /\b(?:attorney|lawyer|cpa|pe\s+license|professional\s+license|licensed\s+(?:attorney|lawyer|cpa|nurse|physician|doctor|therapist|engineer|electrician|plumber|architect|accountant|teacher|pharmacist|social\s+worker|psychologist|dentist|veterinarian|realtor)|licensed\s+to\s+practice|admitted\s+to\s+(?:the\s+)?(?:state\s+)?bar|member\s+of\s+(?:the\s+)?(?:state\s+)?bar|bar\s+(?:admission|membership|exam)|professional\s+certification|legal\s+certifications?|certified\s+public\s+accountant|admitted\s+to\s+practice|(?:i\s+am|i['’]m)\s+(?:an?\s+)?(?:certified|licensed)\b)\b/i;
const restrictedAgeBirthTopic = /\b(?:born|birthdate|birthday|birth\s+date|date\s+of\s+birth|birth\s+year|year\s+of\s+birth|how\s+old\s+are\s+you|your\s+age|my\s+age|minimum\s+age|age\s+requirement|(?:i\s+am|i['’]m|being|aged?)\s+\d{1,3}\s+years?\s+old|(?:are|were)\s+you\s+\d{1,3}\s+years?\s+old|being\s+(?:1[3-9]|2[0-1])|(?:i\s+am|i['’]m|aged?)\s+\d{1,3}\b(?!\s*(?:years?\s+of\s+experience|years?\s+experienced|people|engineers|projects|servers|users|clients)))\b/i;
const restrictedCitizenshipTopic = /\b(?:citizenship|citizen|green\s+card|permanent\s+residen\w*|work\s+authorization|authorized\s+to\s+work|eligible\s+to\s+work|right\s+to\s+work|legally\s+authorized|visa|sponsorship|national\s+origin|work\s+permit|residency\s+status|immigration\s+status|nationality|naturalized)\b/i;
const restrictedFirstPersonCredential = /\b(?:i\s+(?:have|hold|held|possess|obtained|received|earned)|i['’]m)\b[^.!?]{0,40}\b(?:licen[cs]e|licen[cs]ed|certification|certified|credential|degree|diploma|bachelors?|masters?|ph\.?d)\b/i;

export const isRestrictedPersonalContent = (text:string) => {
  if(typeof text!=='string'||!text.trim()||text.length>4000)return true;
  if(restrictedCredentialTopic.test(text)||restrictedFirstPersonCredential.test(text))return true;
  if(restrictedAgeBirthTopic.test(text)||restrictedCitizenshipTopic.test(text))return true;
  if(restrictedHealthTopic.test(text)&&(restrictedFirstPerson.test(text)||!restrictedProfessionalHealthContext.test(text)))return true;
  if(restrictedPayTopic.test(text)&&restrictedFirstPerson.test(text))return true;
  return false;
};

export const isSensitiveAnswerQuestion = (value:string) => sensitiveQuestion.test(value)||privateOrLegalQuestion.test(value)||ageOrBirthQuestion.test(value)||attestationQuestion.test(value)||isRestrictedPersonalContent(value);
const isNegatedQuestion = (value:string) => questionNegation.test(value);

// Fold case, spacing and label punctuation; keep everything else. Quotes and
// listed whitespace separate words. A comma, colon, semicolon or bracket does
// too unless it sits between digits, and a hyphen does between letters. Sentence
// punctuation and label marks are dropped at the end, and a trailing "(required)"
// label is removed. Only a separate star at the very start or end is dropped,
// never one attached to a word. All other characters stay, so "C ++", "C", "C*",
// "C-" and "$1,000" remain different. Letters and digits are explicit ranges and
// case and NFC are folded only below U+0530, because Python and browsers ship
// different Unicode versions. Identical to the backend.
const foldableRun = /[\x00-\u052f]+/gu;
const questionQuotes = /["'\xab\xbb\u2018-\u201f\u2039\u203a\u300c-\u300f\uff02\uff07]/gu;
const questionSpace = '\t\n\v\f\r \x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000';
const questionEnding = '.?!\u2026\u3002\uff1f\uff01:,;';
// A trailing "(required)" label is an instruction, not part of the question.
const trailingRequired = new RegExp(`[${questionSpace}]*\\([${questionSpace}]*required[${questionSpace}]*\\)[${questionSpace}${questionEnding}]*$`,'u');
// A final dash is a label mark when spaced or long; "C-" keeps its hyphen.
const longDashes = '\u2013\u2014\u2015';
const dashes = '-\u2010\u2011\u2012\u2212'+longDashes;
// A comma, colon, semicolon or bracket, unless it sits between two digits.
const digit = '[0-9\\u0660-\\u0669\\u06f0-\\u06f9\\u0966-\\u096f\\uff10-\\uff19]';
const letter = '[a-z\\xdf-\\xf6\\xf8-\\u024f\\u0386\\u0388-\\u03ce\\u0400-\\u0481\\u048a-\\u052f]';
const separator = '[,:;()\\[\\]{}]';
const questionSeparator = new RegExp(`(?<!${digit})${separator}|${separator}(?!${digit})`,'gu');
const letterHyphen = new RegExp(`(?<=${letter})[-\\u2010\\u2011](?=${letter})`,'gu');
const questionGap = new RegExp(`[${questionSpace}]+`,'u');
const isEnding = (text:string,end:number) => {
  const last=text[end-1];
  return questionSpace.includes(last)||questionEnding.includes(last)||longDashes.includes(last)||
    (dashes.includes(last)&&end>1&&questionSpace.includes(text[end-2]))||
    (last==='*'&&end>1&&questionSpace.includes(text[end-2]));
};
export const normalizeAnswerQuestion = (value:string) => {
  const text=value.replace(foldableRun,run=>run.normalize('NFC').toLowerCase())
    .replace(/\u266f/g,'#').replace(questionQuotes,' ')
    .replace(trailingRequired,'')
    .replace(questionSeparator,' ').replace(letterHyphen,' ');
  let end=text.length;
  while(end&&isEnding(text,end))end--;
  let normalized=text.slice(0,end).split(questionGap).filter(Boolean).join(' ');
  if(normalized.startsWith('* '))normalized=normalized.slice(2);
  return normalized;
};

// Strict whole-question allowlist for automatic reuse, aligned with
// services/documents/answer_auto_reuse.py.
const autoReuseFieldTypes = new Map<string,string>([
  ...['how_heard','how_heard_about_job','how_heard_about_us','how_did_you_hear_about_us','referral_source','application_source','source'].map(value=>[value,'how_heard_about_job'] as [string,string]),
  ...['portfolio','portfolio_url','portfolio_link','personal_website','website','website_url','linkedin','linkedin_url','linkedin_profile','github','github_url','github_profile','professional_profile_url','professional_profile','profile_url','profile_link'].map(value=>[value,'portfolio_or_profile_link'] as [string,string]),
  ...['preferred_name','preferred_first_name'].map(value=>[value,'preferred_name'] as [string,string]),
  ...['years_with_technical_tool','technical_tool_years','years_experience_with_technical_tool'].map(value=>[value,'years_with_technical_tool'] as [string,string]),
  ...['technical_tools','technical_tools_used','tools_used','programming_languages','languages_used'].map(value=>[value,'technical_tools_used'] as [string,string]),
  ...['weekend_availability','availability_weekends','can_work_weekends'].map(value=>[value,'weekend_availability'] as [string,string]),
  ...['country','remote'].map(value=>[value,'structured_application_field'] as [string,string]),
  ['fixture_question','structured_fixture_field'],
]);
const howHeardQuestion = /^(?:how|where)\s+(?:(?:did|do|does|have)\s+)?(?:you\s+)?(?:hear|heard|find\s+out|found\s+out|learn|learned)\s+(?:about|of)\s+(?:this\s+|the\s+|our\s+)?(?:job|position|role|opening|opportunity|vacancy|posting|employer|company|us)(?:\s+(?:posting|opening|opportunity|position|role|vacancy))?$|^(?:what\s+is\s+)?(?:your\s+)?(?:referral\s+source|source\s+of\s+application)$/i;
const portfolioProfileQuestion = /^(?:(?:what\s+is|what\s+are|what\s+s|please\s+(?:share|provide|enter|add|paste)|share|provide|enter|add|paste)\s+)?(?:(?:a\s+|the\s+|your\s+)?(?:link|url)s?\s+(?:to\s+)?)?(?:your\s+|the\s+)?(?:portfolio|personal\s+website|website|linkedin(?:\s+(?:profile|url|profile\s+url))?|github(?:\s+(?:profile|url|profile\s+url))?|professional\s+(?:profile|profile\s+url|profile\s+link)|profile\s+(?:url|link))(?:\s+(?:url|link|address|profile))?$|^links?\s+to\s+(?:your\s+)?(?:portfolio|profile)(?:\s+or\s+(?:profile|portfolio))?$/i;
const preferredNameQuestion = /^(?:(?:what\s+is|what\s+s|please\s+(?:enter|provide|share))\s+)?(?:your\s+)?preferred\s+(?:first\s+)?name(?:\s+(?:optional|if\s+any))?$|^(?:what|how)\s+(?:should|would|can|do)\s+(?:we|you\s+want\s+us\s+to)\s+(?:call|address)\s+you$|^what\s+would\s+you\s+like\s+to\s+be\s+called$|^how\s+would\s+you\s+like\s+to\s+be\s+addressed$|^name\s+you\s+prefer(?:\s+to\s+be\s+called)?$/i;
const technicalToolsQuestion = /^(?:which|what)\s+(?:(?:technical|software|development|devops|cloud|data|programming|coding|itsm|it\s+service\s+management|crm|customer\s+relationship\s+management|orchestration)\s+)?(?:tools?|technologies|technology|programming\s+languages?|coding\s+languages?|languages?|frameworks?|libraries|platforms?|providers?|systems?|software|tech\s+stack|stacks?)\s+(?:do\s+you\s+use|have\s+you\s+used|have\s+you\s+worked\s+with|are\s+you\s+using|did\s+you\s+use|do\s+you\s+have\s+experience\s+with)(?:\s+for\s+[a-z0-9][a-z0-9 /-]{0,60})?$/i;
const weekendAvailabilityQuestion = /^(?:weekend\s+availability|availability\s+(?:on\s+|for\s+)?weekends?)$|^(?:can|could|are|would)\s+you\s+(?:(?:able|available)\s+to\s+(?:work\s+)?|available\s+(?:on\s+)?)?(?:work\s+)?(?:on\s+)?weekends?$|^(?:are\s+you\s+)?available\s+(?:to\s+work\s+|on\s+|for\s+)?weekends?$|^(?:do\s+you\s+have\s+)?weekend\s+availability$/i;
const autoReuseDeny = /\b(?:salary|pay|payroll|compensation|wage|income|bonus|equity|earn\w*|day\s+rate|hourly\s+rate|annual\s+rate|age|aged|birth\w*|born|medical|health|healthcare|patient|clinical|diagnos\w*|illness\w*|disease\w*|medication\w*|treatment\w*|disab\w*|race|racial|ethnic\w*|gender|sex|sexual|relig\w*|veteran\w*|marital|citizen\w*|visa|sponsor\w*|criminal|convict\w*|felon\w*|arrest\w*|ssn|social\s+security|national\s+id|attest\w*|certif\w*|swear\w*|affirm\w*|declar\w*|legal|attorney|lawyer|cpa|licen[cs]\w*|identity)\b/i;
const toolToken='\\.?[a-z0-9][a-z0-9+#./-]{0,29}';
const toolPattern=`${toolToken}(?:\\s+${toolToken}){0,2}`;
const toolBanned=new Set(['a','an','the','this','that','these','those','i','me','my','mine','myself','we','our','us','you','your','yours','they','them','their','and','or','but','with','without','for','of','to','in','at','by','from','as','is','are','was','were','be','been','having','have','has','had','do','does','did','experience','years','year','tools','tool','ptsd','professional','relevant','hands','work','working']);
const yearsPatterns = [
  new RegExp(`^(?:how\\s+many|what\\s+number\\s+of)\\s+years(?:\\s+of)?\\s+(?:(?:professional|work|hands\\s+on|relevant)\\s+)?(?:(?:experience\\s+)?(?:(?:do\\s+you\\s+have|have\\s+you\\s+had)\\s+)?(?:with|in|using)\\s+(${toolPattern})|(${toolPattern})\\s+experience)(?:\\s+(?:do\\s+you\\s+have|have\\s+you\\s+had))?$`,'i'),
  new RegExp(`^how\\s+many\\s+years\\s+(?:have\\s+you|did\\s+you)\\s+(?:worked|work|used|use|been\\s+using)\\s+(?:with|in|on)?\\s*(${toolPattern})$`,'i'),
  new RegExp(`^(?:do|did)\\s+you\\s+have\\s+(?:(?:at\\s+least|over|more\\s+than)\\s+)?[0-9]{1,2}(?:\\s*(?:\\+|plus))?\\s*years(?:\\s+of)?\\s+(?:(?:professional|work|hands\\s+on|relevant)\\s+)?(?:(?:experience\\s+)?(?:(?:working|work)\\s+)?(?:with|in|using)\\s+(${toolPattern})|(${toolPattern})\\s+experience)$`,'i'),
  new RegExp(`^years?(?:\\s+of)?(?:\\s+experience)?\\s+(?:with|in|using)\\s+(${toolPattern})$`,'i'),
  new RegExp(`^years?\\s+(?:with|in|using)\\s+(${toolPattern})$`,'i'),
];
const safeTool = (match:RegExpExecArray) => {
  for(const value of match.slice(1)){
    if(!value||value.length>40||value.split(' ').some(token=>toolBanned.has(token)))continue;
    return value;
  }
  return null;
};
const matchesYearsWithTool = (normalized:string) =>
  yearsPatterns.some(pattern=>{const match=pattern.exec(normalized);return Boolean(match&&safeTool(match));});
const normalizeFieldType = (fieldType:unknown) =>
  typeof fieldType==='string'?fieldType.trim().toLowerCase().replace(/[\s-]+/g,'_'):'';

export function classifyAutoReuseQuestion(question:string,fieldType?:unknown):string|null {
  if(typeof question!=='string'||!question.trim()||question.length>2000)return null;
  if(isSensitiveAnswerQuestion(question)||isRestrictedPersonalContent(question)||autoReuseDeny.test(question))return null;
  const normalizedField=normalizeFieldType(fieldType);
  const fieldClass=autoReuseFieldTypes.get(normalizedField);
  if(fieldClass)return fieldClass;
  const normalized=normalizeAnswerQuestion(question);
  const allowlistNormalized=normalized.endsWith(' please')?normalized.slice(0,-' please'.length):normalized;
  if(!allowlistNormalized)return null;
  if(howHeardQuestion.test(allowlistNormalized))return 'how_heard_about_job';
  if(portfolioProfileQuestion.test(allowlistNormalized))return 'portfolio_or_profile_link';
  if(preferredNameQuestion.test(allowlistNormalized))return 'preferred_name';
  if(technicalToolsQuestion.test(allowlistNormalized))return 'technical_tools_used';
  if(weekendAvailabilityQuestion.test(allowlistNormalized))return 'weekend_availability';
  if(matchesYearsWithTool(allowlistNormalized))return 'years_with_technical_tool';
  return null;
}

export const isAutoReuseQuestion = (question:string,fieldType?:unknown) =>
  classifyAutoReuseQuestion(question,fieldType)!==null;

export const isSafeAutoReuseAnswer = (question:string,answerText:string,fieldType?:unknown) => {
  if(classifyAutoReuseQuestion(question,fieldType)===null)return false;
  if(typeof answerText!=='string'||!answerText.trim()||answerText.length>4000)return false;
  return !isSensitiveAnswerQuestion(answerText)&&!isRestrictedPersonalContent(answerText);
};

export const isAutomaticQuestionAllowed = isAutoReuseQuestion;
export const isAutomaticFactAllowed = (factText:string) =>
  typeof factText==='string'&&Boolean(factText.trim())&&factText.length<=2000&&
  !isSensitiveAnswerQuestion(factText)&&!isRestrictedPersonalContent(factText);

export const sameAnswerQuestion = (left:string,right:string) => {
  const key=normalizeAnswerQuestion(left);
  return Boolean(key)&&key===normalizeAnswerQuestion(right);
};

// A saved answer replaces only bank rows that ask the same question.
export const replaceBankAnswer = <T extends {question?:string}>(answers:T[],answer:T) =>
  [...answers.filter(row=>!row.question||!sameAnswerQuestion(row.question,answer.question||'')),answer];

const semanticQuestionKey = (value:string) => {
  const normalized=normalizeAnswerQuestion(value);
  // Normalize before curated rewrites to match the backend matcher ordering.
  return normalizeAnswerQuestion(normalized
    // Curate only ordinary weekend-availability paraphrases. Weekday, negated,
    // and sensitive/legal questions stay outside this equivalence.
    .replace(/(?<![^ ])(?:are you available (?:to work )?(?:on )?weekends|can you work (?:on )?weekends)(?![^ ])/g,'can you work weekends')
    // Keep relocation willingness distinct from travel and location terms.
    .replace(/(?<![^ ])(?:are you open to relocation|are you willing to relocate)(?![^ ])/g,'are you willing to relocate')
    .replace(/(?<![^ ])(coding|software development) +languages?(?![^ ])/g,'programming languages')
    // A narrow ordinary-question synonym; this is not a general semantic model.
    .replace(/(?<![^ ])cloud providers(?![^ ])/g,'cloud platforms')
    // Expand only the standard ITSM acronym, not adjacent service-desk wording.
    .replace(/(?<![^ ])itsm(?![^ ])/g,'it service management')
    // Expand this specific business-software acronym, not other CRM meanings.
    .replace(/(?<![^ ])crm(?![^ ])/g,'customer relationship management')
    // Keep current, targeted, and desired role wording distinct by normalizing
    // the job-title synonym only within the role phrase.
    .replace(/(?<![^ ])job titles(?![^ ])/g,'positions')
    .replace(/(?<![^ ])job title(?![^ ])/g,'position')
    // These full question forms ask about a completed bachelor's credential;
    // studying toward it remains a different answer.
    .replace(/(?<![^ ])have you (?:earned|completed) (?:a|your) bachelor(?:'| )?s degree(?![^ ])/g,'have you earned a bachelors degree')
    // Match only when the skill and every contextual word remain identical.
    .replace(/(?<![^ ])do you have experience (?:with|using)(?![^ ])/g,'have you used')
    .replace(/(?<![^ ])(what|which)(?![^ ])/g,'which')
    .replace(/(?<![^ ])worked with(?![^ ])/g,'used')
    // Whole-phrase shorthand only, matching the backend matcher.
    .replace(/(?<![^ ])tech stack(?![^ ])/g,'technology stack'));
};

// Symbols such as + and #, and non-ASCII letters, can carry meaning. Keep this
// set identical to the server's sentence punctuation.
export const answerQuestionKey = (value:string) =>
  value.toLowerCase().replace(/[\s.,;:?!'"’‘“”()\[\]{}\-–—_*\/…¿¡？！。，：；]+/g,' ').trim();

const onlyPresentationDiffers = (question:string,savedQuestion:string) =>
  answerQuestionKey(question)===answerQuestionKey(savedQuestion);

/** One deliberate user approval of exact answer text for one question. */
export type AnswerApproval = {
  id?:string;
  question:string;
  question_key:string;
  text:string;
  fact_ids:string[];
  approved_at?:string;
};

/** Default deny: only the exact approved text for this question is usable. */
export function isAnswerApproved(approvals:readonly AnswerApproval[]|undefined,question:string,text:string):boolean {
  const key=answerQuestionKey(question);
  if(!key||!text.trim()||!Array.isArray(approvals))return false;
  return approvals.some(approval=>approval?.question_key===key&&approval.text===text.trim());
}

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
  if(isSensitiveAnswerQuestion(question)||isSensitiveAnswerQuestion(savedQuestion))return null;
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

/** Every saved answer that matches this question, approved or not. */
export function matchingSavedAnswers(question:string,answers:ReusableAnswerCandidate[],policy:AnswerSuggestionPolicy={
  minimum_saved_answer_confidence:80,minimum_question_match_confidence:0.75,
}):SuggestedAnswer[] {
  if(isSensitiveAnswerQuestion(question))return [];
  const minimumConfidence=policy.minimum_saved_answer_confidence;
  const minimumMatch=policy.minimum_question_match_confidence;
  if(!Number.isInteger(minimumConfidence)||minimumConfidence<80||minimumConfidence>100||
     !Number.isFinite(minimumMatch)||minimumMatch<0.75||minimumMatch>1)return [];
  const matches=answers.flatMap(answer=>{
    if(!answer.question?.trim()||!answer.text.trim()||!answer.source.trim()||
       answer.verified!==true||answer.user_approved!==true||
       !Number.isFinite(answer.confidence)||answer.confidence<minimumConfidence||answer.confidence>100)return [];
    const match=matchAnswerQuestion(question,answer.question);
    return match&&match.score>=minimumMatch&&answerConfidenceAllowed(savedAnswerConfidence(match),policy)
      ?[{answer,match}]:[];
  });
  return matches.sort((left,right)=>right.match.score-left.match.score||left.answer.id.localeCompare(right.answer.id));
}

/** Automatically usable suggestions: only answers the user approved for this question. */
export function suggestAnswers(question:string,answers:ReusableAnswerCandidate[],
  policy?:AnswerSuggestionPolicy,approvals:readonly AnswerApproval[]=[]):SuggestedAnswer[] {
  if(!isAutoReuseQuestion(question))return [];
  const approved=matchingSavedAnswers(question,answers,policy)
    .filter(({answer})=>isAutoReuseQuestion(answer.question??'')&&
      isSafeAutoReuseAnswer(answer.question??'',answer.text)&&
      isSafeAutoReuseAnswer(question,answer.text)&&
      isAnswerApproved(approvals,question,answer.text));
  // One approval exists per question; differing approved values are never usable.
  if(new Set(approved.map(({answer})=>answer.text.trim().replace(/\s+/g,' '))).size>1)return [];
  return approved.slice(0,3);
}
