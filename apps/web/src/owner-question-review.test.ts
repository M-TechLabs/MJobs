import {describe, expect, it} from 'vitest';
import {markQuestionOrdinaryFromOwnerScreen} from './owner-question-review';

describe('owner ordinary-question screen action',()=>{
  it('sends the explicit screen action header and exact wording',async()=>{
    const calls:Array<{url:string;init?:RequestInit}>=[];
    const request:typeof fetch=async(input,init)=>{
      const url=new URL(input instanceof Request?input.url:String(input),'http://local.test');
      calls.push({url:url.pathname,init});
      return Response.json({
        profile_id:'profile-a',
        profile_version:'v2',
        question_fingerprint:'a'.repeat(64),
        classification:'REVIEWED_ORDINARY',
        changed:true,
      });
    };
    const result=await markQuestionOrdinaryFromOwnerScreen(
      request,'profile-a','Tell us more about your approach','v1',
    );
    expect(calls).toHaveLength(1);
    expect(calls[0].url).toBe('/profiles/profile-a/answer-question-reviews/ordinary');
    expect(calls[0].init?.method).toBe('POST');
    expect(calls[0].init?.headers).toMatchObject({
      'X-MJobs-Owner-Screen-Action':'mark-question-ordinary',
    });
    expect(JSON.parse(String(calls[0].init?.body))).toEqual({
      question:'Tell us more about your approach',
      expected_profile_version:'v1',
    });
    expect(result.changed).toBe(true);
    expect(result.classification).toBe('REVIEWED_ORDINARY');
  });

  it('refuses a response for another profile or missing version',async()=>{
    const request:typeof fetch=async()=>Response.json({
      profile_id:'profile-b',profile_version:'v2',
      question_fingerprint:'a'.repeat(64),classification:'REVIEWED_ORDINARY',changed:true,
    });
    await expect(markQuestionOrdinaryFromOwnerScreen(
      request,'profile-a','Country','v1',
    )).rejects.toThrow();
    await expect(markQuestionOrdinaryFromOwnerScreen(
      request,'profile-a','Country','',
    )).rejects.toThrow();
  });
});
