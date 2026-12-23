export type AnswerMatchMethod = 'EXACT_NORMALIZATION' | 'FUZZY' | 'CURATED_SEMANTIC';

export type AnswerQuestionMatch = {method:AnswerMatchMethod;score:number};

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
};

const sensitiveQuestion = /\b(race|ethnic\w*|gender|sex|sexual orientation|disabilit\w*|veteran\w*|relig\w*|date of birth|birth date|age|marital|citizenship|citizen|authoriz\w*|work authorization|eligible to work|work eligibility|right to work|visa|sponsorship|criminal|convict\w*|felon\w*|background check|salary expectation\w*|salary range|desired compensation|compensation expectation\w*|non[ -]?compete|conflict\w* of interest|minimum age|attest\w*|certif\w* under penalty)\b/i;
// Check ability wording independently so "not unable" still differs from "unable".
const abilityNegation = /\b(?:unable|incapable|lack(?:s|ed|ing)?)\b/i;
const questionNegation = /\b(?:no|not|never|without|neither|nor|unavailable|cannot|can['’]t|won['’]t|wouldn['’]t|shouldn['’]t|couldn['’]t|didn['’]t|doesn['’]t|don['’]t|isn['’]t|aren['’]t|wasn['’]t|weren['’]t|haven['’]t|hasn['’]t|hadn['’]t|mustn['’]t)\b/i;
const fuzzyFunctionWords=new Set((
  'a an the and or but nor if then than so as of in on at to for from by with without about '+
  'into over under between through during before after above below up down out off again '+
  'further once here there when where why how what which who whom whose this that these those '+
  'it its i me my mine myself we us our ours ourselves you your yours yourself yourselves he him '+
  'his himself she her hers herself they them their theirs themselves am is are was were be been '+
  'being have has had having do does did doing done can could will would shall should may might '+
  'must s t not no never also very too just only any all some each every both either neither many '+
  'much more most few less least such own same other'
).split(' '));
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
  if(normalized===saved)return {method:'EXACT_NORMALIZATION',score:1};
  if(semanticQuestionKey(question)===semanticQuestionKey(savedQuestion))
    return {method:'CURATED_SEMANTIC',score:0.95};

  const left=normalized.split(' ');
  const right=saved.split(' ');
  const leftWords=new Set(left),rightWords=new Set(right);
  const leftOnly=[...leftWords].filter(word=>!rightWords.has(word));
  const rightOnly=[...rightWords].filter(word=>!leftWords.has(word));
  // Only function-word substitutions are safe fuzzy edits. Content swaps can
  // turn Python into Java, weekends into weekdays, or current into desired.
  if(leftOnly.length&&rightOnly.length&&
     (!leftOnly.every(word=>fuzzyFunctionWords.has(word))||
      !rightOnly.every(word=>fuzzyFunctionWords.has(word))))return null;
  if(Math.max(left.length,right.length)>40||Math.min(left.length,right.length)<5)return null;
  let overlap=0;
  for(const word of leftWords)if(rightWords.has(word))overlap++;
  const union=new Set([...leftWords,...rightWords]).size;
  const score=1-tokenEditDistance(left,right)/Math.max(left.length,right.length);
  if(overlap/union<0.7||score<0.75)return null;
  return {method:'FUZZY',score:Number(score.toFixed(3))};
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
    return match&&match.score>=minimumMatch?[{answer,match}]:[];
  });
  // Different approved values require review even when the conflicting match
  // would fall outside the three suggestions shown by the legacy picker.
  if(new Set(matches.map(({answer})=>answer.text.trim().replace(/\s+/g,' '))).size>1)return [];
  return matches.sort((left,right)=>right.match.score-left.match.score||left.answer.id.localeCompare(right.answer.id)).slice(0,3);
}
