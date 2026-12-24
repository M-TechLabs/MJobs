import {describe,expect,it} from 'vitest';
import {replaceBankAnswer,sameAnswerQuestion} from './answer-matching';

describe('Answer Bank question identity',()=>{
  it('keeps rows about different subjects when saving or deduplicating',()=>{
    const bank=['C++','C#','C','.NET','\u{2ebf0}'].map(name=>({id:name,question:`Have you used ${name}?`}));
    const saved={id:'new',question:'HAVE YOU USED C#'};
    expect(replaceBankAnswer(bank,saved).map(row=>row.id)).toEqual(['C++','C','.NET','\u{2ebf0}','new']);
    expect(sameAnswerQuestion('Have you used C++?','Have you used C#?')).toBe(false);
    expect(sameAnswerQuestion('Have you used \u{2ebf0}?','Have you used \u{2ebf1}?')).toBe(false);
    expect(sameAnswerQuestion('???','!!!')).toBe(false);
    expect(sameAnswerQuestion('Have you used C#?','have you used  c#')).toBe(true);
  });
});
