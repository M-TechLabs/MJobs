import legalQuestionClassifier from '../../../contracts/legal_question_classifier.v1.json' with { type: 'json' };

export const safeAnswerQuestions = Object.freeze(legalQuestionClassifier.safe_answer_questions);
// Historical marks and contact labels confer no authority.
export function safeQuestionKey(_value: string): string {
  return '';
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
export const isSensitiveAnswerQuestion = (value:string) => !/^ *country[ .?!,:;*]*$/i.test(value) &&
  (sharedSensitiveQuestion.test(value)||medicalQuestion.test(value)||sharedLegalQuestionPatterns.some(pattern=>pattern.test(value)));
const manualDraftExclusions = compileQuestionPattern(legalQuestionClassifier.manual_draft_exclusions);
export function mayDraftAnswer(question:string):boolean {
  return !!question.trim() && question.length<=2000 && classifyAnswerQuestion(question)!=='SENSITIVE'
    && !manualDraftExclusions.test(question);
}
export type AnswerQuestionClassification='SENSITIVE'|'ORDINARY'|'UNKNOWN';
export function classifyAnswerQuestion(value:string,_legacyMarks:readonly string[]=[]):AnswerQuestionClassification {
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
  // Preserve distinct bank labels such as "Country (required)" when editing.
  if (/\(required\)/i.test(left)!==/\(required\)/i.test(right))return false;
  const key=normalizeAnswerQuestion(left);
  return Boolean(key)&&key===normalizeAnswerQuestion(right);
};

// A saved answer replaces only bank rows that ask the same question.
export const replaceBankAnswer = <T extends {question?:string}>(answers:T[],answer:T) =>
  [...answers.filter(row=>!row.question||!sameAnswerQuestion(row.question,answer.question||'')),answer];

export function matchAnswerQuestion(question:string,savedQuestion:string,
  _legacyMarks:readonly string[]=[]):AnswerQuestionMatch|null {
  return null;
}

export function suggestAnswers(question:string,answers:ReusableAnswerCandidate[],policy:AnswerSuggestionPolicy={
  minimum_saved_answer_confidence:80,minimum_question_match_confidence:0.75,
},reviewedOrdinaryQuestions:readonly string[]=[]):SuggestedAnswer[] {
  return [];
}
