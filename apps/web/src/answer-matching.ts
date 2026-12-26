import legalQuestionClassifier from '../../../contracts/legal_question_classifier.v1.json' with { type: 'json' };

export const safeAnswerQuestions = Object.freeze(legalQuestionClassifier.safe_answer_questions);
const keys = new Set(safeAnswerQuestions.map(label => label.toLowerCase()));

// Mirror safe_question_key. Never use the bank's broader duplicate detection here.
export function safeQuestionKey(value: string): string {
  if (typeof value !== 'string' || value.length > 2000 || value.indexOf('*') !== value.lastIndexOf('*')) return '';
  const label = value.replace(/^ +| +$/g, '').replace(/^\*|\*$/g, '').replace(/^ +| +$/g, '')
    .replace(/[.?!,:;]+$/, '').replace(/ +$/, '');
  if (/[^A-Za-z]/.test(label)) return '';
  const key = label.toLowerCase();
  return keys.has(key) ? key : '';
}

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

const tokenClass = legalQuestionClassifier.token_class;
const compileQuestionPattern = (pattern:string) => new RegExp(pattern.replaceAll('{TOKEN}',tokenClass),'i');
const sharedSensitiveQuestion = compileQuestionPattern(legalQuestionClassifier.patterns.sensitive_terms);
const sharedLegalQuestionPatterns = [
  ...Object.values(legalQuestionClassifier.legal_classes),
  ...Object.values(legalQuestionClassifier.fallback_sensitive_signals ?? {}),
  ...Object.entries(legalQuestionClassifier.patterns)
    .filter(([name]) => name !== 'sensitive_terms')
    .map(([, pattern]) => pattern),
].map(compileQuestionPattern);
const alwaysHeldQuestionPatterns = [
  ...Object.entries(legalQuestionClassifier.patterns)
    .filter(([name])=>name!=='sensitive_terms')
    .map(([,pattern])=>pattern),
  ...Object.values(legalQuestionClassifier.legal_classes),
  ...Object.entries(legalQuestionClassifier.fallback_sensitive_signals ?? {})
    .filter(([name])=>!['demographic_country','demographic_faith'].includes(name))
    .map(([,pattern])=>pattern),
].map(compileQuestionPattern);
// Browser active-question gates keep medical wording conservative; the saved
// prompt policy applies the professional-software exception separately.
const medicalQuestion = /\b(?:medical(?!\s+software\b)\w*|health(?:care)?\s+(?:condition|status|history)|(?:your|my)\s+(?:own\s+)?blood\s+pressure|diagnos\w*|illness\w*|disease\w*|medication\w*|treatment\w*)\b/i;
// Check ability wording independently so "not unable" still differs from "unable".
export const isSensitiveAnswerQuestion = (value:string) => !safeQuestionKey(value) &&
  (sharedSensitiveQuestion.test(value)||medicalQuestion.test(value)||sharedLegalQuestionPatterns.some(pattern=>pattern.test(value)));
export type AnswerQuestionClassification='SENSITIVE'|'ORDINARY'|'UNKNOWN';
export function classifyAnswerQuestion(value:string,_legacyMarks:readonly string[]=[]):AnswerQuestionClassification {
  if(safeQuestionKey(value))return 'ORDINARY';
  if(isSensitiveAnswerQuestion(value)||alwaysHeldQuestionPatterns.some(pattern=>pattern.test(value)))return 'SENSITIVE';
  return 'UNKNOWN';
}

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

export const sameAnswerQuestion = (left:string,right:string) => {
  // Never replace a held bank row just because the broader duplicate key
  // drops a suffix such as "(required)" from the question.
  if(safeQuestionKey(left)||safeQuestionKey(right))return matchAnswerQuestion(left,right)!==null;
  const key=normalizeAnswerQuestion(left);
  return Boolean(key)&&key===normalizeAnswerQuestion(right);
};

// A saved answer replaces only bank rows that ask the same question.
export const replaceBankAnswer = <T extends {question?:string}>(answers:T[],answer:T) =>
  [...answers.filter(row=>!row.question||!sameAnswerQuestion(row.question,answer.question||'')),answer];

export function matchAnswerQuestion(question:string,savedQuestion:string,
  _legacyMarks:readonly string[]=[]):AnswerQuestionMatch|null {
  const key=safeQuestionKey(question);
  return key && key===safeQuestionKey(savedQuestion)?{method:'EXACT_NORMALIZATION',score:1}:null;
}

export function suggestAnswers(question:string,answers:ReusableAnswerCandidate[],policy:AnswerSuggestionPolicy={
  minimum_saved_answer_confidence:80,minimum_question_match_confidence:0.75,
},reviewedOrdinaryQuestions:readonly string[]=[]):SuggestedAnswer[] {
  if(!safeQuestionKey(question))return [];
  const minimumConfidence=policy.minimum_saved_answer_confidence;
  const minimumMatch=policy.minimum_question_match_confidence;
  if(!Number.isInteger(minimumConfidence)||minimumConfidence<80||minimumConfidence>100||
     !Number.isFinite(minimumMatch)||minimumMatch<0.75||minimumMatch>1)return [];
  const matches=answers.flatMap(answer=>{
    if(!answer.question?.trim()||!answer.text.trim()||!answer.source.trim()||
       answer.verified!==true||answer.user_approved!==true||
       !Number.isFinite(answer.confidence)||answer.confidence<minimumConfidence||answer.confidence>100)return [];
    const match=matchAnswerQuestion(question,answer.question,reviewedOrdinaryQuestions);
    return match&&match.score>=minimumMatch?[{answer,match}]:[];
  });
  // Different approved values require review even when the conflicting match
  // would fall outside the three suggestions shown by the legacy picker.
  if(new Set(matches.map(({answer})=>answer.text.trim().replace(/\s+/g,' '))).size>1)return [];
  return matches.sort((left,right)=>right.match.score-left.match.score||left.answer.id.localeCompare(right.answer.id)).slice(0,3);
}
