import {describe,expect,it} from 'vitest';
import {matchAnswerQuestion,normalizeAnswerQuestion,replaceBankAnswer,sameAnswerQuestion} from './answer-matching';
import cases from './answer-question-key-cases.json';

describe('Answer Bank question identity',()=>{
  it('follows the key table shared with the backend',()=>{
    for(const [left,right] of cases.different){
      expect(normalizeAnswerQuestion(left),`${left} | ${right}`).not.toBe(normalizeAnswerQuestion(right));
      if((left==='*Country'||left==='Country*')&&right==='Country'){
        expect(matchAnswerQuestion(left,right)).toEqual({method:'EXACT_NORMALIZATION',score:1});
        expect(matchAnswerQuestion(right,left)).toEqual({method:'EXACT_NORMALIZATION',score:1});
      }else{
        expect(matchAnswerQuestion(left,right)).toBeNull();
        expect(matchAnswerQuestion(right,left)).toBeNull();
      }
    }
    for(const [left,right] of cases.same)
      expect(normalizeAnswerQuestion(left),`${left} | ${right}`).toBe(normalizeAnswerQuestion(right));
  });

  it('never replaces a held question with a similar contact label',()=>{
    const bank=[{id:'held',question:'Country (required)'},{id:'exact',question:'Country*'}];
    expect(replaceBankAnswer(bank,{id:'current',question:'COUNTRY?'}).map(row=>row.id)).toEqual(['held','current']);
  });

  it('keeps rows about different subjects when saving or deduplicating',()=>{
    const bank=['C++','C#','C','.NET','\u{2ebf0}'].map(name=>({id:name,question:`Have you used ${name}?`}));
    const saved={id:'new',question:'HAVE YOU USED C#'};
    expect(replaceBankAnswer(bank,saved).map(row=>row.id)).toEqual(['C++','C','.NET','\u{2ebf0}','new']);
    expect(sameAnswerQuestion('Have you used C++?','Have you used C#?')).toBe(false);
    expect(sameAnswerQuestion('Have you used \u{2ebf0}?','Have you used \u{2ebf1}?')).toBe(false);
    expect(sameAnswerQuestion('???','!!!')).toBe(false);
    expect(sameAnswerQuestion('?','?')).toBe(false);
    expect(sameAnswerQuestion(' *',' *')).toBe(false);
    expect(matchAnswerQuestion('?','?')).toBeNull();
    expect(matchAnswerQuestion(' *','*')).toBeNull();
    expect(normalizeAnswerQuestion(' *')).toBe('');
    expect(normalizeAnswerQuestion('* ?')).toBe('*');
    expect(sameAnswerQuestion('Have you used C#?','have you used  c#')).toBe(true);
  });
});
