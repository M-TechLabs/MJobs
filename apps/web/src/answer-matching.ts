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
const restrictedHealthTopic = /\b(?:hiv|aids|ptsd|post[-\s]?traumatic\s+stress(?:\s+disorder)?|asthma|epilepsy|seizures?|diabetes|cancer\w*|depression|anxiety|adhd|mental\s+(?:health|illness|condition|disorder)|pregnan\w*|hospitaliz\w*|medical\s+(?:condition|history|diagnosis|treatment|issue)|diagnos\w*|illness\w*|disease\w*|medication\w*|treatment\w*|blood\s+pressure|migraines?|disabilit\w*|chronic\s+(?:pain|illness|condition)|fatigue|recovery|symptoms?|tumou?r\w*|chemotherapy|being\s+treated|treated\s+(?:for|with))\b/i;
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

// Strict finite exact-question allowlist for automatic reuse, aligned with
// services/documents/answer_auto_reuse.py. No open-ended question slots.
const exactAutoReuseQuestions = new Map<string,string>();
const autoReuseDeny = /\b(?:hiv|aids|ptsd|post[-\s]?traumatic\s+stress(?:\s+disorder)?|asthma|epilepsy|seizures?|diabetes|cancer\w*|depression|anxiety|adhd|mental\s+(?:health|illness|condition|disorder)|pregnan\w*|hospitaliz\w*|medical|health|healthcare|patient|clinical|diagnos\w*|illness\w*|disease\w*|medication\w*|treatment\w*|blood\s+pressure|migraines?|disab\w*|chronic\s+(?:pain|illness|condition)|fatigue|recovery|symptoms?|tumou?r\w*|chemotherapy|being\s+treated|treated\s+(?:for|with)|salary|pay|payroll|compensation|wage|income|bonus|equity|earn\w*|day\s+rate|hourly\s+rate|annual\s+rate|usd|dollars?|age|aged|birth\w*|born|race|racial|ethnic\w*|gender|sex|sexual|relig\w*|veteran\w*|marital|citizen\w*|visa|sponsor\w*|criminal|convict\w*|felon\w*|arrest\w*|ssn|social\s+security|national\s+id|attest\w*|certif\w*|swear\w*|affirm\w*|declar\w*|legal|attorney|lawyer|cpa|licen[cs]\w*|identity)\b/i;
const addAutoReuseQuestions = (type:string,values:Iterable<string>) => {
  for(const value of values){
    const key=normalizeAnswerQuestion(value);
    if(key)exactAutoReuseQuestions.set(key,type);
  }
};
addAutoReuseQuestions('how_heard_about_job',[
  'How did you hear about this job?','How did you hear about this position?','How did you hear about this role?',
  'How did you hear about this opening?','How did you hear about this opportunity?','How did you hear about this vacancy?',
  'How did you hear about the job?','How did you hear about the position?','How did you hear about the role?',
  'How did you hear about the opening?','How did you hear about the opportunity?','How did you hear about the vacancy?',
  'How did you hear about us?','How did you hear about our company?','How did you hear about the company?',
  'How did you hear about this company?','How did you hear about the employer?','How did you hear of this job?',
  'How did you hear of us?','Where did you hear about this job?','Where did you hear about this position?',
  'Where did you hear about this role?','Where did you hear about the job?','Where did you hear about us?',
  'Where did you hear about our company?','How did you find out about this job?','How did you find out about this position?',
  'How did you find out about this opening?','How did you find out about this role?','How did you learn about this job?',
  'How did you learn about the role?','How did you learn about this role?','How did you learn about this opening?','How did you learn about this position?',
  'What is your referral source?','Referral source','Source of application',
]);
const portfolioBases=[
  'portfolio','portfolio url','portfolio link','portfolio or profile','personal website','personal website url',
  'website','website url','linkedin','linkedin profile','linkedin url','linkedin profile url','github',
  'github profile','github url','github profile url','professional profile','professional profile url',
  'professional profile link','profile url','profile link',
];
const portfolioPrefixes=[
  '','your ','what is your ','what s your ','please share your ','please provide your ','please enter your ',
  'share your ','provide your ','enter your ','paste your ','link to your ','link to ','links to ',
];
addAutoReuseQuestions('portfolio_or_profile_link',
  portfolioPrefixes.flatMap(prefix=>portfolioBases.map(base=>`${prefix}${base}`)));
addAutoReuseQuestions('preferred_name',[
  'Preferred name','Preferred first name','Preferred name optional','Preferred name if any',
  'What is your preferred name?',"What's your preferred name?",'What is your preferred first name?',
  'Please enter your preferred name','Please provide your preferred name','Please share your preferred name',
  'What should we call you?','How should we address you?','How should we call you?',
  'What would you like to be called?','How would you like to be addressed?',
  'How would you like us to address you?','What name would you like to be called?',
  'Name you prefer','Name you prefer to be called',
]);
addAutoReuseQuestions('technical_tools_used',[
  'Which tools do you use?','What tools do you use?','Which tools have you used?','What tools have you used?',
  'Which tools are you using?','What tools are you using?','Which technologies have you used?',
  'What technologies have you used?','Which programming languages have you used?',
  'What programming languages have you used?','Which programming languages do you use?',
  'What programming languages do you use?','What coding languages have you worked with?',
  'Which coding languages have you worked with?','Which ITSM tools have you used?',
  'Which IT service management tools have you used?','Which CRM tools have you used?',
  'What CRM systems have you used?','Which customer relationship management systems have you used?',
  'What cloud providers have you used?','Which cloud platforms have you worked with?',
  'Which cloud platforms have you used?','Which software have you used?','What software have you used?',
  'Which frameworks have you used?','What frameworks have you used?',
]);
addAutoReuseQuestions('weekend_availability',[
  'Weekend availability','Availability on weekends','Availability for weekends','Availability weekends',
  'Can you work weekends?','Could you work weekends?','Can you work on weekends?',
  'Are you available to work weekends?','Are you available to work on weekends?',
  'Are you available on weekends?','Are you available for weekends?','Are you available weekends?',
  'Would you be available to work weekends?','Are you able to work weekends?',
  'Do you have weekend availability?',
]);
const autoReuseTools=[
  'python','java','javascript','typescript','c','c++','c#','f#','.net','vb.net','objective-c','sql','nosql',
  'go','golang','rust','ruby','ruby on rails','php','kotlin','swift','scala','r','bash','powershell','perl',
  'lua','dart','flutter','elixir','erlang','haskell','julia','matlab','sas','spss','react','react native',
  'angular','vue','vue.js','next.js','node.js','express','django','flask','fastapi','spring','spring boot',
  'rails','docker','kubernetes','helm','terraform','ansible','puppet','chef','jenkins','github actions',
  'gitlab ci','circleci','argocd','git','github','gitlab','aws','amazon web services','azure','google cloud',
  'google cloud platform','gcp','linux','unix','windows','postgresql','postgres','mysql','sql server',
  'microsoft sql server','oracle','mongodb','redis','elasticsearch','cassandra','dynamodb','kafka',
  'rabbitmq','spark','apache spark','hadoop','airflow','apache airflow','databricks','snowflake','bigquery',
  'graphql','rest','rest apis','html','css','sass','tailwind css','webpack','vite','jest','pytest','selenium',
  'playwright','jira','confluence','servicenow','salesforce','workday','hubspot','zendesk','asana','trello',
  'notion','excel','microsoft excel','tableau','power bi','looker','datadog','splunk','prometheus','grafana',
  'nginx','apache','iam','oauth','okta','active directory','sharepoint','microsoft teams','slack','zoom',
  'figma','photoshop','illustrator','sap','quickbooks','netsuite','ci/cd',
];
const autoReuseNumbers=[...Array.from({length:10},(_,index)=>String(index+1)),'15','20'];
const yearsTemplates=[
  'how many years of experience do you have with {tool}',
  'how many years of experience have you had with {tool}',
  'how many years of experience with {tool} do you have',
  'how many years of {tool} experience do you have',
  'how many years of professional experience do you have with {tool}',
  'how many years of professional experience have you had with {tool}',
  'how many years of relevant experience do you have with {tool}',
  'how many years of hands on experience do you have with {tool}',
  'how many years have you worked with {tool}',
  'how many years have you used {tool}',
  'how many years have you been using {tool}',
  'how many years did you work with {tool}',
  'how many years did you use {tool}',
  'what number of years of experience do you have with {tool}',
  'years of experience with {tool}',
  'years of experience in {tool}',
  'years of experience using {tool}',
  'years with {tool}',
  'years using {tool}',
  'years of {tool} experience',
  'years {tool} experience',
];
const yearsNumberTemplates=[
  'do you have {n} years of {tool} experience',
  'do you have {n}+ years of {tool} experience',
  'do you have {n} + years of {tool} experience',
  'do you have {n}+years of {tool} experience',
  'do you have {n} years of experience with {tool}',
  'do you have {n}+ years of experience with {tool}',
  'do you have {n} + years of experience with {tool}',
  'do you have at least {n} years of experience with {tool}',
  'do you have at least {n} years of {tool} experience',
  'do you have over {n} years of experience with {tool}',
  'do you have more than {n} years of experience with {tool}',
  'do you have {n} years working with {tool}',
  'do you have {n}+ years working with {tool}',
  'do you have {n} years working in {tool}',
  'do you have {n}+ years working in {tool}',
];
for(const tool of autoReuseTools){
  addAutoReuseQuestions('years_with_technical_tool',
    yearsTemplates.map(template=>template.replace('{tool}',tool)));
  for(const number of autoReuseNumbers){
    addAutoReuseQuestions('years_with_technical_tool',
      yearsNumberTemplates.map(template=>template.replace('{tool}',tool).replace('{n}',number)));
  }
}
const fixedStructuredSlot=(labels:string[])=>new Set(labels.map(label=>normalizeAnswerQuestion(label)));
const fixedStructuredSlots=new Map<string,Set<string>>([
  ['country',fixedStructuredSlot(['Country'])],
  ['remote',fixedStructuredSlot(['Remote role','Remote work'])],
  ['fixture_question',fixedStructuredSlot(['Approved fixture answer','Fictional test question'])],
  ['region',fixedStructuredSlot(['State or province'])],
  ['state',fixedStructuredSlot(['State or province'])],
  ['weekend_availability',fixedStructuredSlot(['Can you work weekends?','Are you available to work weekends?','Weekend availability'])],
  ['availability_weekends',fixedStructuredSlot(['Can you work weekends?','Are you available to work weekends?','Weekend availability'])],
  ['can_work_weekends',fixedStructuredSlot(['Can you work weekends?','Are you available to work weekends?','Weekend availability'])],
]);
const normalizeFieldType = (fieldType:unknown) =>
  typeof fieldType==='string'?fieldType.trim().toLowerCase().replace(/[\s-]+/g,'_'):'';

export function classifyAutoReuseQuestion(question:string,fieldType?:unknown):string|null {
  if(typeof question!=='string'||!question.trim()||question.length>2000)return null;
  if(isSensitiveAnswerQuestion(question)||isRestrictedPersonalContent(question)||autoReuseDeny.test(question))return null;
  const normalized=normalizeAnswerQuestion(question);
  const key=normalized.endsWith(' please')?normalized.slice(0,-' please'.length):normalized;
  if(!key)return null;
  const derived=exactAutoReuseQuestions.get(key);
  if(derived)return derived;
  const labels=fixedStructuredSlots.get(normalizeFieldType(fieldType));
  if(labels?.has(key))return 'structured_fixed_slot';
  return null;
}

export const isAutoReuseQuestion = (question:string,fieldType?:unknown) =>
  classifyAutoReuseQuestion(question,fieldType)!==null;

const safeAutoReuseText = (value:string,maxLength:number) =>
  typeof value==='string'&&Boolean(value.trim())&&value.length<=maxLength&&
  !isSensitiveAnswerQuestion(value)&&!isRestrictedPersonalContent(value)&&!autoReuseDeny.test(value);

export const isSafeAutoReuseAnswer = (question:string,answerText:string,fieldType?:unknown) =>
  classifyAutoReuseQuestion(question,fieldType)!==null&&safeAutoReuseText(answerText,4000);

export const isAutomaticQuestionAllowed = isAutoReuseQuestion;
export const isAutomaticFactAllowed = (factText:string) => safeAutoReuseText(factText,2000);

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
