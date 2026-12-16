import {describe,expect,it,vi} from 'vitest';
import {createProfileSectionRecommendationsClient,type ProfileSectionApiCall} from './profile-section-recommendations-client';

describe('profile section recommendations client',()=>{
  it('scopes reads and append-only generation/decision requests to one encoded profile',async()=>{
    const apiMock=vi.fn(async<T>(path:string,init?:RequestInit):Promise<T>=>({path,init} as T));
    const api=apiMock as unknown as ProfileSectionApiCall;
    const client=createProfileSectionRecommendationsClient(api);
    await client.load('profile/a');
    await client.create('profile/a',{expected_version:0,expected_profile_version:'profile-v1',
      selected_goals:['Systems Administrator'],sections:[{section:'headline',before_text:'Old headline'}],request_id:'generate-1'});
    await client.saveDecisions('profile/a',{expected_version:1,
      changes:[{recommendation_id:'headline-1',decision:'ACCEPTED',edited_text:null}],request_id:'decision-1'});

    expect(apiMock.mock.calls.map(([path])=>path)).toEqual([
      '/profiles/profile%2Fa/section-recommendations',
      '/profiles/profile%2Fa/section-recommendations',
      '/profiles/profile%2Fa/section-recommendations/decisions',
    ]);
    expect(apiMock.mock.calls.map(([,init])=>[init?.method,init?.cache,init?.credentials])).toEqual([
      ['GET','no-store','same-origin'],
      ['POST','no-store','same-origin'],
      ['POST','no-store','same-origin'],
    ]);
    expect((apiMock.mock.calls[1][1] as RequestInit).method).toBe('POST');
    expect(JSON.parse(String((apiMock.mock.calls[1][1] as RequestInit).body))).toMatchObject({
      expected_version:0,expected_profile_version:'profile-v1',request_id:'generate-1',
    });
    expect((apiMock.mock.calls[2][1] as RequestInit).method).toBe('POST');
  });

  it('keeps empty and stale-save errors visible to the connected reviewer',async()=>{
    const api=vi.fn().mockRejectedValue(new Error('stale revision'));
    const client=createProfileSectionRecommendationsClient(api);
    await expect(client.load('profile-1')).rejects.toThrow('stale revision');
  });
});
