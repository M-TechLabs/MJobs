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
// Check ability wording independently so "not unable" still differs from "unable".
const abilityNegation = /\b(?:unable|incapable|lack(?:s|ed|ing)?)\b/i;
const questionNegation = /\b(?:no|not|never|without|neither|nor|unavailable|cannot|can['’]t|won['’]t|wouldn['’]t|shouldn['’]t|couldn['’]t|didn['’]t|doesn['’]t|don['’]t|isn['’]t|aren['’]t|wasn['’]t|weren['’]t|haven['’]t|hasn['’]t|hadn['’]t|mustn['’]t)\b/i;
const fuzzyFillerWords=new Set(['a','an','the','please']);
const privateOrLegalQuestion = /\b(?:national origin|military service|served in the armed forces|social security(?: number)?|ssn|national id|arrest\w*|restrictive covenants?|legal certifications?|permi(?:tted|ssion) to work|allow\w* to work|medical\w*|health(?:care)?\s+(?:condition|status|history)|diagnos\w*|illness\w*|disease\w*|medication\w*|treatment\w*|cancer\w*\b(?!\s*(?:registry|registries|research|data|database|datasets?|analytics|screening|statistics|report|reports|policy|program|programs|center|centre|institute|trial|trials))|tumou?r\w*|chemotherapy|being\s+treated|treated\s+(?:for|with)|depression|anxiety|adhd|(?<!patient )(?<!patients )(?<!patient with )(?<!patients with )diabetes\b(?!\s*(?:registry|registries|research|data|database|datasets?|software|platforms?|tools?|systems?|management))|hospitaliz\w*|pregnan\w*|mental\s+(?:health|illness|condition|disorder)(?!\s*(?:software|platforms?|apps?|tools?|systems?|records?|data|services?|clinic|ehr|emr|electronic\s+health\s+records?|health\s+records?|practice\s+management|interoperability|billing|documentation|vendors?|products?|solutions?|registry|registries|research)))\b/i;
const sensitiveSalaryQuestion = /\b(?:(?:expected|desired|target|current|required|requested|anticipated|preferred|minimum|maximum|base|annual|hourly|starting|asking|offered)\s+(?:(?:annual|hourly|base|total|monthly|gross|net)\s+)?(?:salary|pay|compensation|wage|rate)\b(?!\s*(?:trend|equity|benchmark|analysis|audit|survey|data|report|reports|adjustment|adjustments|adjusting|planning|plans?|strategy|strategies|structure|structures|framework|frameworks|policy|policies|philosophy|program|programs|cycle|cycles|model|models|modeling|budget|budgets))|(?:salary|pay|compensation|wage)\s+(?:expectation\w*|requirements?|needs?|history|range|desired|expected|requested|preferred|target)\b(?!\s*(?:trend|equity|benchmark|analysis|audit|survey|data|report|reports|adjustment|adjustments|adjusting|planning|plans?|strategy|strategies|structure|structures|framework|frameworks|policy|policies|philosophy|program|programs|cycle|cycles|model|models|modeling|budget|budgets))|total\s+(?:compensation|rewards|pay|remuneration)\b(?!\s*(?:trend|equity|benchmark|analysis|audit|survey|data|report|reports|adjustment|adjustments|adjusting|planning|plans?|strategy|strategies|structure|structures|framework|frameworks|policy|policies|philosophy|program|programs|cycle|cycles|model|models|modeling|budget|budgets))|(?:what|how\s+much)\s+(?:are|do)\s+you\s+(?:looking\s+to|expect\s+to|hoping\s+to|want\s+to|planning\s+to)\s+(?:make|earn)\b|(?:your|my)\s+(?:salary|pay|compensation|wage)\b(?!\s*(?:adjustment|adjustments|adjusting|analysis|analytics|audit|audits|equity|trend|trends|benchmark|benchmarking|survey|data|report|reports))|(?:salary|pay|compensation|wage)\s+(?:are|is|would|will|do|did)\s+you\s+(?:currently\s+)?(?:looking\s+for|seeking|expecting|expect|desiring|desire|wanting|want|requiring|require|needing|need|requesting|request|anticipating|anticipate|considering|consider|asking(?:\s+for)?|hoping\s+for|preferring|prefer|liking|like)\b|(?:looking\s+for|seeking|expecting|expect|desiring|desire|wanting|want|requiring|require|needing|need|requesting|request|anticipating|anticipate|preferring|prefer)\s+(?:in\s+terms\s+of\s+|as\s+)?(?:a\s+|your\s+)?(?:salary|pay|compensation|wage|hourly\s+rate)\b(?!\s*(?:trend|equity|benchmark|analysis|audit|survey|data|report|course|training|negotiat))|how\s+much\s+(?:do\s+you\s+(?:currently\s+)?(?:earn|make|expect|require|need|want)|are\s+you\s+(?:looking\s+for|seeking|expecting)|(?:salary|pay|compensation|wage)\s+do\s+you\s+(?:expect|require|need|want)))\b/i;
const sensitiveLicenseQuestion = /\b(?:(?:professional|occupational|state|government|federal|driver'?s?|law|legal|medical|nursing|teaching|engineering|architect(?:ure)?|accounting|cpa|pe|attorney|bar|real\s+estate|insurance|financial|securities|pilot|pharmacist|dental|electrician|plumber|hvac|mechanic|contractor|cosmetologist|barber)\b(?:\s+[\w-]+){0,3}\s+licens(?:e|es|ure|ed)\b|licens(?:ed|ure)\s+(?:[\w-]+\s+){0,2}(?:attorney|lawyer|counsel|nurse|physician|doctor|therapist|counselor|pharmacist|architect|engineer|accountant|cpa|teacher|social\s+worker|psychologist|dentist|veterinarian|realtor|insurance\s+agent|financial\s+advisor|electrician|plumber|hvac|mechanic|contractor|cosmetologist|barber)\b|(?:admitted|member)\s+(?:to|of)\s+(?:the\s+)?bar\b|bar\s+(?:admission|membership|exam)\b|(?:are|were)\s+you\s+(?:currently\s+)?(?:a\s+|an\s+)?(?:[\w-]+\s+){0,3}licens(?:ed|ure)\b(?!\s+to\s+(?:use|run|access|install|deploy|operate)\b)|(?:do|does|did|will|would|can)\s+you\s+(?:currently\s+)?(?:hold|possess|obtain|maintain|have|need|require)\s+(?!.*\b(?:software|product|application|open[ -]?source|trade\s+show)\b)(?:a\s+|an\s+|any\s+|your\s+)?(?:[\w'-]+\s+){0,3}licens(?:e|es|ure)\b(?!\s+(?:for\b|management\b|compliance\b|plate\b|agreement\b|terms?\b|fees?\b|keys?\b|to\s+(?:use|run|access|install|deploy|operate)\b))|licens(?:e|es|ure)\s+(?:do|did)\s+you\s+(?:currently\s+)?(?:hold|have|possess|need|require)\b|licens(?:e|es|ure|ed)\s+to\s+(?:practice|work\s+as|provide|perform|operate|teach|drive|sell)\b)\b/i;
const sensitiveAgeQuestion = /\b(?:how\s+old\s+are\s+you\b|(?:are|were)\s+you\s+(?:at\s+least\s+|over\s+|under\s+)?\d{1,3}(?=\s*(?:\+|plus)?\s*(?:years?\s*)?(?:of\s+age\s*)?(?:old\s*)?(?:or\s+(?:older|over|younger)|and\s+(?:older|over))?\s*[?.!]*(?:\s|$))|(?:are|were)\s+you\s+(?:older|younger)\s+than\s+(?:1[3-9]|2[0-1])\b|(?:1[3-9]|2[0-1])\s*(?:or\s+(?:older|younger)|and\s+(?:older|over))\b|(?:1[3-9]|2[0-1])\s*(?:\+\s*|plus\s*)?years?\s+(?:old|of\s+age)\b|(?:i\s+am|i['’]m|being|aged?)\s+(?:1[3-9]|2[0-1])\b|(?:i\s+am|i['’]m|being|aged?)\s+\d{1,3}\s+years?\s+(?:old|of\s+age)\b)\b/i;

export const isSensitiveAnswerQuestion = (value:string) => sensitiveQuestion.test(value)||privateOrLegalQuestion.test(value)||sensitiveSalaryQuestion.test(value)||sensitiveLicenseQuestion.test(value)||sensitiveAgeQuestion.test(value);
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

export function suggestAnswers(question:string,answers:ReusableAnswerCandidate[],policy:AnswerSuggestionPolicy={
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
  // Different approved values require review even when the conflicting match
  // would fall outside the three suggestions shown by the legacy picker.
  if(new Set(matches.map(({answer})=>answer.text.trim().replace(/\s+/g,' '))).size>1)return [];
  return matches.sort((left,right)=>right.match.score-left.match.score||left.answer.id.localeCompare(right.answer.id)).slice(0,3);
}
