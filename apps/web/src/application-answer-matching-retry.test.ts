import {afterEach,describe,expect,it,vi} from 'vitest';
import {
  AnswerMatchClientError,
  isRetryableAnswerMatchError,
  matchApplicationAnswers,
} from './application-answer-matching-client';

const scope={profileId:'profile-a',applicationId:'application-a',question:'How many years of experience do you have with Linux?'};
const reference={story_id:'story-a',revision:2,current_revision:2,is_current:true,
  title:'Synthetic deployment',text:'User authored source, separate from the answer.',allowed_use:'APPLICATION_ANSWER',
  fact_provenance:[{fact_id:'fact-a',fingerprint:'a'.repeat(64)}],review_status:'APPROVED'};
const response={profile_id:scope.profileId,application_id:scope.applicationId,question:scope.question,
  candidates:[],story_references:[reference]};

afterEach(()=>{vi.useRealTimers();vi.restoreAllMocks();});

describe('advisory answer lookup retry classification',()=>{
  it.each([400,401,403,404,409,422])('does not offer transient retry for HTTP %i or retain its response body',async status=>{
    const body=Response.json({detail:'private diagnostic',candidate:{text:'private answer'}},{status});
    const read=vi.spyOn(body,'json');
    const fetcher=vi.fn<typeof fetch>().mockResolvedValue(body);
    let failure:unknown;
    try{await matchApplicationAnswers(scope,()=>scope,fetcher);}catch(error){failure=error;}
    expect(failure).toBeInstanceOf(AnswerMatchClientError);
    expect(failure).toMatchObject({status,retryable:false,code:status===409?'STALE_SCOPE':'REQUEST_FAILED'});
    expect(isRetryableAnswerMatchError(failure)).toBe(false);
    expect(String(failure)).not.toContain('private');
    expect(failure).not.toHaveProperty('response');
    expect(read).not.toHaveBeenCalled();
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it.each([408,429,500,503,599])('allows only a deliberate retry after HTTP %i, retaining story provenance',async status=>{
    const fetcher=vi.fn<typeof fetch>()
      .mockResolvedValueOnce(new Response('non-JSON diagnostic',{status}))
      .mockResolvedValueOnce(Response.json(response));
    let failure:unknown;
    try{await matchApplicationAnswers(scope,()=>scope,fetcher);}catch(error){failure=error;}
    expect(failure).toMatchObject({status,retryable:true,code:'REQUEST_FAILED'});
    expect(isRetryableAnswerMatchError(failure)).toBe(true);
    expect(fetcher).toHaveBeenCalledTimes(1);
    const result=await matchApplicationAnswers(scope,()=>scope,fetcher);
    expect(result.story_references).toEqual([reference]);
    expect(result.candidates).toEqual([]);
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(fetcher.mock.calls.every(([,init])=>init?.body===JSON.stringify({question:scope.question}))).toBe(true);
  });

  it('classifies network failures without exposing transport detail or retrying automatically',async()=>{
    const fetcher=vi.fn<typeof fetch>().mockRejectedValue(new TypeError('private transport detail'));
    let failure:unknown;
    try{await matchApplicationAnswers(scope,()=>scope,fetcher);}catch(error){failure=error;}
    expect(failure).toMatchObject({code:'NETWORK_ERROR',status:null,retryable:true});
    expect(isRetryableAnswerMatchError(failure)).toBe(true);
    expect(String(failure)).not.toContain('private transport');
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it('does not label malformed successful responses or unknown errors transient',async()=>{
    for(const body of [new Response('not JSON'),Response.json({...response,story_references:undefined})]){
      const fetcher=vi.fn<typeof fetch>().mockResolvedValue(body);
      let failure:unknown;
      try{await matchApplicationAnswers(scope,()=>scope,fetcher);}catch(error){failure=error;}
      expect(failure).toMatchObject({code:'INVALID_RESPONSE',retryable:false});
      expect(isRetryableAnswerMatchError(failure)).toBe(false);
      expect(fetcher).toHaveBeenCalledTimes(1);
    }
    expect(isRetryableAnswerMatchError(new Error('unknown failure'))).toBe(false);
    expect(isRetryableAnswerMatchError({retryable:true})).toBe(false);
  });

  it.each(['fetch','body'])('preserves the existing %s deadline and permits an explicit read retry',async stage=>{
    vi.useFakeTimers();
    const body=new Response();
    vi.spyOn(body,'json').mockReturnValue(new Promise(()=>undefined));
    const fetcher=vi.fn<typeof fetch>().mockImplementation(()=>stage==='fetch'
      ?new Promise(()=>undefined):Promise.resolve(body));
    const observed=matchApplicationAnswers(scope,()=>scope,fetcher).catch(error=>error);
    await vi.advanceTimersByTimeAsync(30_000);
    const failure=await observed;
    expect(failure).toMatchObject({code:'REQUEST_TIMEOUT'});
    expect(isRetryableAnswerMatchError(failure)).toBe(true);
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect((fetcher.mock.calls[0][1]?.signal as AbortSignal).aborted).toBe(true);
  });

  it('prefers stale scope over a transient network failure after a selection change',async()=>{
    let active=scope;
    let reject!:(error:Error)=>void;
    const fetcher=vi.fn<typeof fetch>().mockReturnValue(new Promise((_resolve,fail)=>{reject=fail;}));
    const observed=matchApplicationAnswers(scope,()=>active,fetcher).catch(error=>error);
    active={...scope,applicationId:'application-b'};
    reject(new Error('offline'));
    const failure=await observed;
    expect(failure).toMatchObject({code:'STALE_SCOPE',retryable:false});
    expect(isRetryableAnswerMatchError(failure)).toBe(false);
    expect(fetcher).toHaveBeenCalledTimes(1);
  });
});
