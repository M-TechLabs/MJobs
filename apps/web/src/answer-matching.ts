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

const privateOrLegalQuestion = /\b(?:national origin|military service|served in the armed forces|social security(?: number)?|ssn|national id|arrest\w*|expected salary|expected compensation|salary requirements?|restrictive covenants?|legal certifications?|(?:at least |over |under )?\d{1,3}\s*(?:years?\s*(?:of age|old|or older)|\+\s*years?)|permi(?:tted|ssion) to work|allow\w* to work|medical\w*|health(?:care)?\s+(?:condition|status|history)|diagnos\w*|illness\w*|disease\w*|medication\w*|treatment\w*)\b/i;

export const isSensitiveAnswerQuestion = (value:string) => sensitiveQuestion.test(value)||privateOrLegalQuestion.test(value);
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
  const approved=matchingSavedAnswers(question,answers,policy)
    .filter(({answer})=>isAnswerApproved(approvals,question,answer.text));
  // One approval exists per question; differing approved values are never usable.
  if(new Set(approved.map(({answer})=>answer.text.trim().replace(/\s+/g,' '))).size>1)return [];
  return approved.slice(0,3);
}
