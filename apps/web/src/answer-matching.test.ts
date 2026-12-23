import {describe,expect,it} from 'vitest';
import {isSensitiveAnswerQuestion,matchAnswerQuestion,suggestAnswers} from './answer-matching';

describe('application answer question matching',()=>{
  it('normalizes punctuation and case without upgrading the match method',()=>{
    expect(matchAnswerQuestion('How many years of experience?','HOW MANY YEARS OF EXPERIENCE!'))
      .toEqual({method:'EXACT_NORMALIZATION',score:1});
  });

  it('labels a small question wording edit as a scored fuzzy match',()=>{
    expect(matchAnswerQuestion(
      'How many years of professional experience have you had?',
      'How many years of professional experience do you have?',
    )).toEqual({method:'FUZZY',score:0.778});
  });

  it('does not fuzzy-match skill experience against its opposite lack polarity',()=>{
    const positive='Do you have experience administering Linux servers in production?';
    const negative='Do you lack experience administering Linux servers in production?';
    expect(matchAnswerQuestion(positive,negative)).toBeNull();
    expect(matchAnswerQuestion(negative,positive)).toBeNull();
    expect(suggestAnswers(positive,[{
      id:'lack-linux-experience',question:negative,
      text:'I lack Linux administration experience.',source:'Synthetic profile',
      confidence:95,verified:true,user_approved:true,
    }])).toEqual([]);
  });

  it('blocks explicit inability wording from reusing a positive skill answer',()=>{
    const positive='Are you able to administer Linux servers in a production environment?';
    const negative='Are you not able to administer Linux servers in a production environment?';
    const unable='Are you unable to administer Linux servers in a production environment?';
    expect(matchAnswerQuestion(negative,positive)).toBeNull();
    expect(suggestAnswers(negative,[{
      id:'linux-admin',question:positive,text:'I administer Linux servers.',
      source:'Synthetic profile',confidence:95,verified:true,user_approved:true,
    }])).toEqual([]);
    expect(matchAnswerQuestion(unable,positive)).toBeNull();
    expect(matchAnswerQuestion(positive,unable)).toBeNull();
    expect(suggestAnswers(unable,[{
      id:'linux-admin',question:positive,text:'I administer Linux servers.',
      source:'Synthetic profile',confidence:95,verified:true,user_approved:true,
    }])).toEqual([]);
  });

  it('does not fuzzy-match capable and incapable skill statements',()=>{
    const positive='Are you capable of administering Linux servers in production?';
    const negative='Are you incapable of administering Linux servers in production?';
    expect(matchAnswerQuestion(positive,negative)).toBeNull();
    expect(matchAnswerQuestion(negative,positive)).toBeNull();
    expect(suggestAnswers(positive,[{
      id:'incapable-linux-admin',question:negative,
      text:'I am not capable of administering Linux servers.',source:'Synthetic profile',
      confidence:95,verified:true,user_approved:true,
    }])).toEqual([]);
  });


  it('preserves exact wording, neutral names, and the original negation guard',()=>{
    const question='Are you unable to administer Linux servers in a production environment?';
    expect(matchAnswerQuestion(question,question)).toEqual({method:'EXACT_NORMALIZATION',score:1});
    expect(matchAnswerQuestion(question,question.replace('unable','not unable'))).toBeNull();
    expect(matchAnswerQuestion(
      'Have you supported clients in Lackawanna County offices?',
      'Have you supported clients in county offices?',
    )).not.toBeNull();
  });

  it('does not fuzzy-match prompts with opposite positive and negative polarity',()=>{
    expect(matchAnswerQuestion(
      'Have you supported production systems?',
      'Have you not supported production systems?',
    )).toBeNull();
    expect(matchAnswerQuestion(
      'Have you managed Linux servers in production?',
      'Have you never managed Linux servers in production?',
    )).toBeNull();
    expect(matchAnswerQuestion(
      'Can you support production systems?',
      'Can you not support production systems?',
    )).toBeNull();
    expect(matchAnswerQuestion(
      'Can you administer Linux servers?',
      "Can't you administer Linux servers?",
    )).toBeNull();
    expect(suggestAnswers('Have you not supported production systems?',[{
      id:'production-systems',question:'Have you supported production systems?',
      text:'I have supported synthetic production systems.',source:'Synthetic profile',
      confidence:95,verified:true,user_approved:true,
    }])).toEqual([]);
  });

  it('labels only the explicit programming-language synonym set as curated semantic',()=>{
    expect(matchAnswerQuestion(
      'What coding languages have you worked with?',
      'Which programming languages have you used?',
    )).toEqual({method:'CURATED_SEMANTIC',score:0.95});
  });

  it('labels a safe cloud provider/platform paraphrase as curated semantic',()=>{
    expect(matchAnswerQuestion(
      'What cloud providers have you used?',
      'Which cloud platforms have you worked with?',
    )).toEqual({method:'CURATED_SEMANTIC',score:0.95});
  });

  it('labels the ITSM acronym expansion as curated semantic and rejects a service-desk near miss',()=>{
    expect(matchAnswerQuestion(
      'Which ITSM tools have you used?',
      'Which IT service management tools have you used?',
    )).toEqual({method:'CURATED_SEMANTIC',score:0.95});
    expect(matchAnswerQuestion(
      'Which ITSM tools have you used?',
      'Which IT service desk tools have you used?',
    )).toBeNull();
    expect(suggestAnswers('Which ITSM tools have you used?',[{
      id:'itsm-tools',question:'Which IT service management tools have you used?',
      text:'Synthetic reviewed answer',source:'Synthetic IT operations inventory',
      confidence:93,verified:true,user_approved:true,
    }])).toMatchObject([{answer:{id:'itsm-tools'},match:{method:'CURATED_SEMANTIC',score:0.95}}]);
  });

  it('labels equivalent weekend availability wording and rejects weekday and legal near misses',()=>{
    expect(matchAnswerQuestion(
      'Are you available to work weekends?',
      'Can you work weekends?',
    )).toEqual({method:'CURATED_SEMANTIC',score:0.95});
    expect(matchAnswerQuestion(
      'Are you available to work weekends?',
      'Can you work on weekends?',
    )).toEqual({method:'CURATED_SEMANTIC',score:0.95});
    expect(matchAnswerQuestion(
      'Are you available to work weekends?',
      'Are you unavailable to work weekends?',
    )).toBeNull();
    expect(matchAnswerQuestion(
      'Are you available to work weekends?',
      'Can you work weekdays?',
    )).toBeNull();
    expect(matchAnswerQuestion(
      'Can you work weekends?',
      'Are you legally authorized to work in the United States?',
    )).toBeNull();
    expect(matchAnswerQuestion(
      'Can you work weekends?',
      'Will you now or in the future require visa sponsorship?',
    )).toBeNull();
  });

  it('rejects a near miss and every sensitive or legal prompt',()=>{
    expect(matchAnswerQuestion(
      'How many years of education?',
      'How many years of professional experience do you have?',
    )).toBeNull();
    expect(matchAnswerQuestion(
      'Are you legally authorized for employment in the United States?',
      'Are you authorized to work in the US?',
    )).toBeNull();
  });

  it('rejects age and truthfulness attestation paraphrases without over-classifying ordinary controls',()=>{
    for(const question of [
      'Are you 18 or older?',
      'Are you eighteen and over?',
      'Are you 18+?',
      'Are you 18?',
      'Are you 21 or older?',
      'Are you at least eighteen (18) years old?',
      'Are you 18 years of age or older?',
      'Do you meet the minimum age requirement of 18?',
      'Have you ever been convicted of a misdemeanor?',
      'Are you eligible for employment in the United States?',
      'Do you certify that the information provided is true and complete?',
      'Do you certify that the information provided is truthful?',
      'Are you certifying that the information in this application is accurate and complete?',
      'I certify that all information provided is true and complete.',
      'Do you attest that the information provided is accurate and complete?',
      'Do you confirm that the information provided is true and complete?',
      'Under penalty of perjury, is the information provided true and complete?',
      'Can you legally work in the United States?',
      'Are you older than 18?',
      'Have you ever been found guilty of a crime?',
      'Will you need immigration support?',
      'Are you currently subject to any non-competition agreement?',
    ]){
      expect(isSensitiveAnswerQuestion(question)).toBe(true);
      expect(matchAnswerQuestion(question,question)).toBeNull();
      expect(suggestAnswers(question,[{
        id:'legal',question,text:'Synthetic legal answer',source:'Synthetic fixture',
        confidence:100,verified:true,user_approved:true,
      }])).toEqual([]);
    }
    for(const question of [
      'Do you have over 18 years of experience?',
      'Do you have 18+ years of Python experience?',
      'Do you have 18 years or more of experience?',
      'Please confirm the information in your profile is current',
      'Do you have 5+ years of Python experience?',
      'Can you work weekends?',
      'Are you able to work weekends?',
      'How many years of professional work experience do you have?',
    ]){
      expect(isSensitiveAnswerQuestion(question)).toBe(false);
      expect(matchAnswerQuestion(question,question)).toEqual({method:'EXACT_NORMALIZATION',score:1});
    }
  });

  it('suggests only eligible answers and ranks exact matches before weaker matches',()=>{
    const bank=[
      {id:'fuzzy',question:'How many years of professional experience do you have?',text:'seven years',source:'synthetic profile',confidence:91,verified:true,user_approved:true},
      {id:'exact',question:'How many years of professional experience have you had?',text:'seven years',source:'synthetic profile',confidence:88,verified:true,user_approved:true},
      {id:'unverified',question:'How many years of professional experience have you had?',text:'unreviewed',source:'synthetic profile',confidence:99,verified:false,user_approved:true},
      {id:'low-confidence',question:'How many years of professional experience have you had?',text:'uncertain',source:'synthetic profile',confidence:79,verified:true,user_approved:true},
    ];
    const suggestions=suggestAnswers('How many years of professional experience have you had?',bank);
    expect(suggestions.map(item=>[item.answer.id,item.match.method,item.match.score])).toEqual([
      ['exact','EXACT_NORMALIZATION',1],
      ['fuzzy','FUZZY',0.778],
    ]);
    expect(suggestAnswers('Are you authorized to work in the US?',bank)).toEqual([]);
    expect(suggestAnswers('Have you ever been convicted of a crime?',bank)).toEqual([]);
  });
});
