import {describe,expect,it} from 'vitest';
import {
  answerConfidenceAllowed,answerQuestionKey,classifyAutoReuseQuestion,isAutoReuseQuestion,
  isAutomaticFactAllowed,isAutomaticQuestionAllowed,isSafeAutoReuseAnswer,
  isSensitiveAnswerQuestion,matchAnswerQuestion,matchingSavedAnswers,savedAnswerConfidence,
  suggestAnswers,
  type AnswerApproval,type AnswerSuggestionPolicy,type ReusableAnswerCandidate,
} from './answer-matching';
import sensitivityCases from './answer-sensitivity-cases.json';
import legalQuestionSensitivity from '../../../tests/fixtures/legal_question_sensitivity.json';

const approval=(question:string,text:string):AnswerApproval=>
  ({question,question_key:answerQuestionKey(question),text:text.trim(),fact_ids:[]});
// Advisory question matches remain suggestions, never automatically reusable answers.
const approvedSuggestions=(question:string,answers:ReusableAnswerCandidate[],policy?:AnswerSuggestionPolicy)=>
  matchingSavedAnswers(question,answers,policy);


describe('application answer question matching',()=>{
  it('normalizes punctuation and case without upgrading the match method',()=>{
    expect(matchAnswerQuestion('How many years of experience?','HOW MANY YEARS OF EXPERIENCE!'))
      .toEqual({method:'EXACT_NORMALIZATION',score:0.99});
  });

  it('keeps names for confidence tiers and their thresholds',()=>{
    const confidence=savedAnswerConfidence(matchAnswerQuestion('Which tools do you use?','which tools do you use?'));
    expect(confidence).toEqual({tier:'NORMALIZED_APPROVED',score:0.99,reason:'CASE_SPACING_OR_PUNCTUATION_VARIANT'});
    expect(answerConfidenceAllowed(confidence,{tier_thresholds:{NORMALIZED_APPROVED:1}})).toBe(false);
    expect(answerConfidenceAllowed({tier:'UNKNOWN',score:0.30,reason:'NO_MATCH_EVIDENCE'},
      {tier_thresholds:{UNKNOWN:0}})).toBe(false);
    expect(matchAnswerQuestion('Do you know C++?','Do you know C#?')).toBeNull();
  });

  it.each([
    ['Which tools do you use?','Terraform'],
  ])('never automatically reuses even an approved saved answer: %s / %s',(question,text)=>{
    const bank=[{id:'saved',question,text,source:'synthetic',confidence:95,verified:true,user_approved:true}];
    expect(suggestAnswers(question,bank)).toEqual([]);
    expect(suggestAnswers(question,bank,undefined,[])).toEqual([]);
    expect(suggestAnswers(question,bank,undefined,[approval(question,text+' changed')])).toEqual([]);
    expect(suggestAnswers(question,bank,undefined,[approval('Another question?',text)])).toEqual([]);
    expect(suggestAnswers(question.toUpperCase(),bank,undefined,[approval(question,text)])).toEqual([]);
    expect(matchingSavedAnswers(question,bank).map(item=>item.answer.id)).toEqual(['saved']);
  });

  it.each([
    'Are you over 18?',
    'Are you 18+?',
    'Do you certify that the information provided is true and complete?',
    'Do you confirm that the information provided is true and complete?',
  ])('never suggests sensitive or legal wording even with an exact approval: %s',question=>{
    const bank=[{id:'saved',question,text:'Yes',source:'synthetic',confidence:95,verified:true,user_approved:true}];
    expect(suggestAnswers(question,bank,undefined,[approval(question,'Yes')])).toEqual([]);
    expect(matchAnswerQuestion(question,question)).toBeNull();
  });

  it('follows the age and attestation sensitivity table shared with the backend',()=>{
    for(const question of sensitivityCases.sensitive){
      expect(isSensitiveAnswerQuestion(question),question).toBe(true);
      expect(matchAnswerQuestion(question,question),question).toBeNull();
      const bank=[{id:'saved',question,text:'Yes',source:'synthetic',confidence:95,verified:true,user_approved:true}];
      expect(suggestAnswers(question,bank,undefined,[approval(question,'Yes')]),question).toEqual([]);
    }
    for(const question of sensitivityCases.ordinary){
      expect(isSensitiveAnswerQuestion(question),question).toBe(false);
      expect(matchAnswerQuestion(question,question),question).toEqual({method:'EXACT_NORMALIZATION',score:1});
    }
  });

  it('retires the safe-question allowlist and never auto-reuses any question',()=>{
    const previouslyAllowed=[
      'How did you hear about this job?','Preferred name','Which tools do you use?',
      'Can you work weekends?','How many years of experience do you have with Python?',
    ];
    for(const question of [...previouslyAllowed,...sensitivityCases.sensitive]){
      expect(isAutoReuseQuestion(question),question).toBe(false);
      expect(isAutomaticQuestionAllowed(question),question).toBe(false);
      expect(classifyAutoReuseQuestion(question),question).toBeNull();
      const bank=[{id:'saved',question,text:'Synthetic safe answer',source:'synthetic',confidence:95,verified:true,user_approved:true}];
      expect(suggestAnswers(question,bank,undefined,[approval(question,'Synthetic safe answer')]),question)
        .toEqual([]);
    }
    for(const question of previouslyAllowed){
      expect(isSensitiveAnswerQuestion(question),question).toBe(false);
      const bank=[{id:'saved',question,text:'Synthetic safe answer',source:'synthetic',confidence:95,verified:true,user_approved:true}];
      expect(matchingSavedAnswers(question,bank),question).toHaveLength(1);
    }
    const retiredPairs:{question:string;text?:string;field_type?:string}[]=[
      {question:'How did you hear about this job?',text:'LinkedIn'},
      {question:'Which tools do you use?',text:'Synthetic safe answer'},
      {question:'Country',field_type:'country'},
      {question:'Approved fixture answer',field_type:'fixture_question'},
    ];
    for(const pair of retiredPairs){
      const text=pair.text??'';
      expect(isSafeAutoReuseAnswer(pair.question,text),pair.question).toBe(false);
      expect(isAutomaticFactAllowed(text),pair.question).toBe(false);
      expect(classifyAutoReuseQuestion(pair.question,pair.field_type)).toBeNull();
    }
  });

  it('keeps symbol-bearing and non-ASCII subjects apart in every matching tier',()=>{
    for(const [question,saved] of [
      ['Have you used C++?','Have you used C#?'],
      ['Have you used C++?','Have you used C?'],
      ['Have you used .NET?','Have you used NET?'],
      ['Do you speak fran\u00e7ais?','Do you speak fran ais?'],
      ['Do you have experience with C++?','Have you used C#?'],
      ['Have you used the C++?','Have you used C#?'],
    ]){
      expect(matchAnswerQuestion(question,saved)).toBeNull();
      expect(matchAnswerQuestion(saved,question)).toBeNull();
    }
    expect(matchAnswerQuestion('Do you have experience with C++?','Have you used C++?'))
      .toEqual({method:'CURATED_SEMANTIC',score:0.95});
  });

  it('matches fuzzily only when the remaining tokens match after dropping fillers',()=>{
    const cases: [string,string,number][] = [
      [
        'How many years of professional experience have you had?',
        'How many years of professional experience have you had, please?',
        0.9,
      ],
      [
        'Please describe the tools and skills that you use.',
        'Describe tools and skills that you use.',
        0.778,
      ],
      [
        'Have you used a Python framework?',
        'Have you used Python framework?',
        0.833,
      ],
      [
        'Please describe the tools and skills that you have used in the modern web production environments.',
        'Describe tools and skills that you have used in modern web production environments.',
        0.813,
      ],
    ];
    for (const [question,saved,score] of cases) {
      expect(matchAnswerQuestion(question,saved)).toEqual({method:'FUZZY',score});
    }
  });

  it('uses half-up score rounding at the configured match threshold',()=>{
    const question='Please describe the tools and skills that you have used in the modern web production environments.';
    const savedQuestion='Describe tools and skills that you have used in modern web production environments.';
    const bank=[{
      id:'rounded',question:savedQuestion,text:'Synthetic answer',
      source:'Synthetic profile',confidence:95,verified:true,user_approved:true,
    }];
    expect(matchAnswerQuestion(question,savedQuestion))
      .toEqual({method:'FUZZY',score:0.813});
    expect(approvedSuggestions(question,bank,{
      minimum_saved_answer_confidence:80,minimum_question_match_confidence:0.813,
    }).map(item=>[item.answer.id,item.match.score])).toEqual([['rounded',0.813]]);
    expect(approvedSuggestions(question,bank,{
      minimum_saved_answer_confidence:80,minimum_question_match_confidence:0.814,
    })).toEqual([]);
  });

  it('does not fuzzy-match non-filler token changes',()=>{
    const cases: [string,string][] = [
      ['What is your current job title?','What is your desired job title?'],
      ['Are you available to work weekends?','Are you available to work weekdays?'],
      ['Have you used Python in production?','Have you used Java in production?'],
      [
        'Do you have experience with Python in production?',
        'Do you have experience with Java in production?',
      ],
      [
        'Do you have experience with cats and dogs?',
        'Do you have experience with cats or dogs?',
      ],
      [
        'Have you delivered projects before launch?',
        'Have you delivered projects after launch?',
      ],
      ['Did you migrate from SQLite?','Did you migrate to SQLite?'],
      [
        'Can you work onsite five days a week?',
        'Must you work onsite five days a week?',
      ],
      [
        'Have you tested all modules in production?',
        'Have you tested some modules in production?',
      ],
      [
        'Have you not used Python in production?',
        'Have you never used Python in production?',
      ],
      [
        'Are you available to work weekends and holidays?',
        'Are you available to work weekends?',
      ],
      [
        'How many years of professional experience have you had?',
        'How many years of professional experience do you have?',
      ],
      [
        'Have you supported clients in Lackawanna County offices?',
        'Have you supported clients in county offices?',
      ],
    ];
    for (const [question,saved] of cases) {
      expect(matchAnswerQuestion(question,saved)).toBeNull();
      expect(matchAnswerQuestion(saved,question)).toBeNull();
    }
  });

  it('does not fuzzy-match skill experience against its opposite lack polarity',()=>{
    const positive='Do you have experience administering Linux servers in production?';
    const negative='Do you lack experience administering Linux servers in production?';
    expect(matchAnswerQuestion(positive,negative)).toBeNull();
    expect(matchAnswerQuestion(negative,positive)).toBeNull();
    expect(approvedSuggestions(positive,[{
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
    expect(approvedSuggestions(negative,[{
      id:'linux-admin',question:positive,text:'I administer Linux servers.',
      source:'Synthetic profile',confidence:95,verified:true,user_approved:true,
    }])).toEqual([]);
    expect(matchAnswerQuestion(unable,positive)).toBeNull();
    expect(matchAnswerQuestion(positive,unable)).toBeNull();
    expect(approvedSuggestions(unable,[{
      id:'linux-admin',question:positive,text:'I administer Linux servers.',
      source:'Synthetic profile',confidence:95,verified:true,user_approved:true,
    }])).toEqual([]);
  });

  it('does not fuzzy-match capable and incapable skill statements',()=>{
    const positive='Are you capable of administering Linux servers in production?';
    const negative='Are you incapable of administering Linux servers in production?';
    expect(matchAnswerQuestion(positive,negative)).toBeNull();
    expect(matchAnswerQuestion(negative,positive)).toBeNull();
    expect(approvedSuggestions(positive,[{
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
      'Have you supported clients in Lackawanna County offices?',
    )).toEqual({method:'EXACT_NORMALIZATION',score:1});
    expect(matchAnswerQuestion(
      'Have you supported clients in Lackawanna County offices?',
      'Have you supported clients in county offices?',
    )).toBeNull();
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
    expect(approvedSuggestions('Have you not supported production systems?',[{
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

  it('normalizes punctuation before curated semantic rewrites like the backend',()=>{
    const cases: [string,string][] = [
      [
        'Have you completed your bachelor\u2019s degree?',
        "Have you earned a bachelor's degree?",
      ],
      [
        'Have you completed your bachelor\u2019s degree?',
        'Have you earned a bachelor\u2019s degree?',
      ],
      [
        'What tech-stack have you worked with?',
        'Which technology stack have you used?',
      ],
      [
        'What job-title do you currently have?',
        'What position do you currently have?',
      ],
      [
        'Do you have experience, with Python in production?',
        'Have you used Python in production?',
      ],
      [
        'Do you have experience, using Python in production?',
        'Have you used Python in production?',
      ],
    ];
    for (const [question,saved] of cases) {
      expect(matchAnswerQuestion(question,saved))
        .toEqual({method:'CURATED_SEMANTIC',score:0.95});
    }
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
    expect(approvedSuggestions('Which ITSM tools have you used?',[{
      id:'itsm-tools',question:'Which IT service management tools have you used?',
      text:'Synthetic reviewed answer',source:'Synthetic IT operations inventory',
      confidence:93,verified:true,user_approved:true,
    }])).toMatchObject([{answer:{id:'itsm-tools'},match:{method:'CURATED_SEMANTIC',score:0.95}}]);
  });

  it('labels tech stack shorthand as curated semantic and rejects a different stack topic',()=>{
    expect(matchAnswerQuestion(
      'What tech stack have you worked with?',
      'Which technology stack have you used?',
    )).toEqual({method:'CURATED_SEMANTIC',score:0.95});
    expect(matchAnswerQuestion(
      'What tech stack have you worked with?',
      'Which software license stack have you used?',
    )).toBeNull();
  });

  it('labels the CRM acronym expansion as curated semantic and rejects a different expansion',()=>{
    const query='What CRM systems have you used?';
    const expanded='Which customer relationship management systems have you used?';
    expect(matchAnswerQuestion(query,expanded)).toEqual({method:'CURATED_SEMANTIC',score:0.95});
    expect(matchAnswerQuestion(query,'Which customer response management systems have you used?')).toBeNull();
    expect(approvedSuggestions(query,[{
      id:'crm-tools',question:expanded,text:'Synthetic reviewed answer',
      source:'Synthetic software inventory',confidence:93,verified:true,user_approved:true,
    }],{minimum_saved_answer_confidence:80,minimum_question_match_confidence:0.97})).toEqual([]);
  });

  it('matches held job-title wording with positions but keeps desired roles separate',()=>{
    expect(matchAnswerQuestion(
      'Which job titles have you held?',
      'Which positions have you held?',
    )).toEqual({method:'CURATED_SEMANTIC',score:0.95});
    expect(matchAnswerQuestion(
      'What job title do you currently have?',
      'What position do you currently have?',
    )).toEqual({method:'CURATED_SEMANTIC',score:0.95});
    expect(matchAnswerQuestion(
      'Which job titles are you targeting?',
      'Which positions have you held?',
    )).toBeNull();
  });

  it('matches completed bachelors-degree phrasing but excludes in-progress study',()=>{
    expect(matchAnswerQuestion(
      "Have you completed your bachelor's degree?",
      "Have you earned a bachelor's degree?",
    )).toEqual({method:'CURATED_SEMANTIC',score:0.95});
    expect(matchAnswerQuestion(
      "Have you completed your bachelor's degree?",
      "Are you currently pursuing a bachelor's degree?",
    )).toBeNull();
  });

  it('matches skill-use and experience stems only with the same skill and context',()=>{
    expect(matchAnswerQuestion(
      'Have you used Python in production?',
      'Do you have experience with Python in production?',
    )).toEqual({method:'CURATED_SEMANTIC',score:0.95});
    expect(matchAnswerQuestion(
      'Have you used Python in production?',
      'Do you have experience using Python in production?',
    )).toEqual({method:'CURATED_SEMANTIC',score:0.95});
    expect(matchAnswerQuestion(
      'Have you used Python in production?',
      'Do you have experience with Linux in production?',
    )).toBeNull();
    expect(matchAnswerQuestion(
      'Have you used Python in production?',
      'Do you have experience teaching Python in production?',
    )).toBeNull();
    expect(matchAnswerQuestion(
      'Have you used Python in production?',
      'Do you have no experience with Python in production?',
    )).toBeNull();
  });

  it('matches direct relocation-preference wording but rejects travel and office questions',()=>{
    expect(matchAnswerQuestion(
      'Are you open to relocation?',
      'Are you willing to relocate?',
    )).toEqual({method:'CURATED_SEMANTIC',score:0.95});
    expect(matchAnswerQuestion(
      'Are you open to relocation?',
      'Are you willing to travel?',
    )).toBeNull();
    expect(matchAnswerQuestion(
      'Are you open to relocation?',
      'Are you willing to work in the office?',
    )).toBeNull();
    expect(approvedSuggestions('Are you open to relocation?',[{
      id:'relocation',question:'Are you willing to relocate?',
      text:'Synthetic preference answer',source:'Synthetic profile',
      confidence:93,verified:true,user_approved:true,
    }])).toMatchObject([{answer:{id:'relocation'},match:{method:'CURATED_SEMANTIC',score:0.95}}]);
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
      'Are you available on weekends?',
      'Can you work on weekends?',
    )).toEqual({method:'CURATED_SEMANTIC',score:0.95});
    expect(matchAnswerQuestion(
      'Are you available to work on weekends?',
      'Can you work weekends?',
    )).toEqual({method:'CURATED_SEMANTIC',score:0.95});
    expect(matchAnswerQuestion(
      'Are you available weekends?',
      'Can you work weekends?',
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

  it('shares the legal and salary sensitivity table with the Python gates',()=>{
    const sensitive = [
      ...Object.values(legalQuestionSensitivity.preflight_classes).flat(),
      ...legalQuestionSensitivity.extra_sensitive_questions,
    ];
    for(const question of sensitive){
      expect(isSensitiveAnswerQuestion(question),question).toBe(true);
      expect(matchAnswerQuestion(question,question),question).toBeNull();
      expect(suggestAnswers(question,[{
        id:'legal',question,text:'Synthetic legal answer',source:'Synthetic fixture',
        confidence:100,verified:true,user_approved:true,
      }]),question).toEqual([]);
    }
    for(const question of legalQuestionSensitivity.ordinary_questions){
      expect(isSensitiveAnswerQuestion(question),question).toBe(false);
      expect(matchAnswerQuestion(question,question),question)
        .toEqual({method:'EXACT_NORMALIZATION',score:1});
    }
  });

  it('suggests only eligible answers and ranks exact matches before weaker matches',()=>{
    const bank=[
      {id:'fuzzy',question:'How many years of professional experience have you had, please?',text:'seven years',source:'synthetic profile',confidence:91,verified:true,user_approved:true},
      {id:'exact',question:'How many years of professional experience have you had?',text:'seven years',source:'synthetic profile',confidence:88,verified:true,user_approved:true},
      {id:'unverified',question:'How many years of professional experience have you had?',text:'unreviewed',source:'synthetic profile',confidence:99,verified:false,user_approved:true},
      {id:'low-confidence',question:'How many years of professional experience have you had?',text:'uncertain',source:'synthetic profile',confidence:79,verified:true,user_approved:true},
    ];
    const suggestions=approvedSuggestions('How many years of professional experience have you had?',bank);
    expect(suggestions.map(item=>[item.answer.id,item.match.method,item.match.score])).toEqual([
      ['exact','EXACT_NORMALIZATION',1],
      ['fuzzy','FUZZY',0.9],
    ]);
    expect(approvedSuggestions('Are you authorized to work in the US?',bank)).toEqual([]);
    expect(approvedSuggestions('Have you ever been convicted of a crime?',bank)).toEqual([]);
  });
});
