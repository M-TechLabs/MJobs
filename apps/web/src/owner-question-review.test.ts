import {describe, expect, it} from 'vitest';
import {safeAnswerQuestions, safeQuestionKey} from './owner-question-review';
import {classifyAnswerQuestion, matchAnswerQuestion, suggestAnswers} from './answer-matching';
import examples from '../../../tests/fixtures/legal_question_sensitivity.json' with { type: 'json' };

describe('fixed contact-label policy',()=>{
  it('matches only the complete label on both sides',()=>{
    expect(safeAnswerQuestions).toEqual(['Name','Email','Phone','Country']);
    for(const label of safeAnswerQuestions){
      for(const spelling of [label.toUpperCase(), ' '+label+'? * ', '* '+label+':',label+'*'])
        expect(matchAnswerQuestion(spelling,label)).toEqual({method:'EXACT_NORMALIZATION',score:1});
      for(const other of safeAnswerQuestions.filter(item=>item!==label))
        expect(matchAnswerQuestion(label,other)).toBeNull();
    }
  });
  it.each([...examples.one_use_questions,'Email address','E-mail','Count ry','Country (required)',
    'Country**','Country\\n','Country/','Remote role','Approved fixture answer'])('holds %s even with historical marks',question=>{
    expect(safeQuestionKey(question)).toBe('');
    expect(classifyAnswerQuestion(question,[question])).not.toBe('ORDINARY');
    expect(matchAnswerQuestion(question,question,[question])).toBeNull();
    expect(suggestAnswers(question,[{question,id:'saved',source:'fixture',text:'private',
      verified:true,user_approved:true,confidence:100}],undefined,[question])).toEqual([]);
  });
});
