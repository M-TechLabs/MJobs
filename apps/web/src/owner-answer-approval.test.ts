import {describe, expect, it} from 'vitest';
import {confirmHeldAnswerOnce} from './owner-answer-approval';
import type {ApplicationAnswerReview} from './application-review-answers';

const review:ApplicationAnswerReview={
  profile_id:'profile-a',application_id:'application-a',profile_version:'v1',
  form_fingerprint:'a'.repeat(64),
  question:{question_id:'country',fingerprint:'b'.repeat(64),text:'Country',reason:'SENSITIVE'},
  answer_bank:[],
};

describe('one-use owner answer confirmation',()=>{
  it('sends the exact held scope and answer only from the explicit screen action',async()=>{
    const calls:Array<{url:string;init?:RequestInit}> = [];
    const request:typeof fetch=async(input,init)=>{
      const url=new URL(input instanceof Request?input.url:String(input),'http://local.test');
      calls.push({url:url.pathname,init});
      return calls.length===1
        ?Response.json({challenge_id:'c'.repeat(48),expires_in_seconds:120},{status:201})
        :Response.json({application_id:'application-a',state:'SUBMISSION_UNCONFIRMED',
          question_id:'country',form_fingerprint:'a'.repeat(64),external_submission_enabled:false});
    };

    const result=await confirmHeldAnswerOnce(
      request,'profile-a','application-a',review,'United States',true,
    );

    expect(calls.map(call=>call.url)).toEqual([
      '/profiles/profile-a/applications/application-a/owner-answer-challenges',
      '/profiles/profile-a/applications/application-a/owner-answer-approvals',
    ]);
    expect(calls[0].init?.headers).toMatchObject({
      'X-MJobs-Owner-Screen-Action':'confirm-held-answer',
    });
    expect(JSON.parse(String(calls[0].init?.body))).toMatchObject({
      question_id:'country',question:'Country',answer:'United States',
    });
    expect(JSON.parse(String(calls[1].init?.body))).toEqual({
      challenge_id:'c'.repeat(48),answer:'United States',submit:true,
    });
    expect(result.external_submission_enabled).toBe(false);
    expect(result.state).toBe('SUBMISSION_UNCONFIRMED');
  });

  it('does not request approval for another application or changed wording',async()=>{
    let calls=0;
    const request:typeof fetch=async()=>{
      calls++;
      return Response.json({detail:'unexpected request'},{status:500});
    };
    await expect(confirmHeldAnswerOnce(
      request,'profile-a','application-b',review,'United States',true,
    )).rejects.toThrow();
    expect(calls).toBe(0);
  });
});
