import type { ApplicationAnswerReview } from './application-review-answers';

export type OwnerAnswerApprovalResult = {
  application_id:string;
  state:string;
  remaining_question_ids?:string[];
  question_id:string;
  form_fingerprint:string;
  external_submission_enabled:false;
};

function endpoint(profileId:string,applicationId:string,suffix:string):string {
  return `/profiles/${encodeURIComponent(profileId)}/applications/${encodeURIComponent(applicationId)}/${suffix}`;
}

async function jsonResponse(response:Response):Promise<Record<string,unknown>> {
  let body:unknown=null;
  try { body=await response.json(); } catch { /* rejected below */ }
  if(!body||typeof body!=='object'||Array.isArray(body))throw new Error('Owner confirmation returned an invalid response.');
  const value=body as Record<string,unknown>;
  if(!response.ok) {
    const detail=value.detail;
    const code=detail&&typeof detail==='object'&&'code' in detail
      ?String((detail as {code:unknown}).code):`HTTP_${response.status}`;
    throw Object.assign(new Error(code),{code,status:response.status});
  }
  return value;
}

export async function confirmHeldAnswerOnce(
  request:typeof fetch,
  profileId:string,
  applicationId:string,
  review:ApplicationAnswerReview,
  answer:string,
  submit:boolean,
):Promise<OwnerAnswerApprovalResult> {
  if(review.profile_id!==profileId||review.application_id!==applicationId
      ||!review.question.question_id||review.question.text.trim()!==review.question.text
      ||!review.form_fingerprint||!review.profile_version||!answer.trim())
    throw new Error('Confirming a held answer needs the current application, exact question, and a nonempty answer.');
  const headers={
    'Content-Type':'application/json',
    'X-MJobs-Owner-Screen-Action':'confirm-held-answer',
  };
  const challenge=await jsonResponse(await request(
    endpoint(profileId,applicationId,'owner-answer-challenges'),{
      method:'POST',headers,body:JSON.stringify({
        question_id:review.question.question_id,
        question:review.question.text,
        form_fingerprint:review.form_fingerprint,
        expected_profile_version:review.profile_version,
        answer,
      }),
    },
  ));
  if(typeof challenge.challenge_id!=='string'||challenge.challenge_id.length<32)
    throw new Error('Owner confirmation did not return a one-use challenge.');
  const result=await jsonResponse(await request(
    endpoint(profileId,applicationId,'owner-answer-approvals'),{
      method:'POST',headers,body:JSON.stringify({
        challenge_id:challenge.challenge_id,
        answer,
        submit,
      }),
    },
  ));
  if(result.application_id!==applicationId||result.question_id!==review.question.question_id
      ||result.form_fingerprint!==review.form_fingerprint||result.external_submission_enabled!==false
      ||(result.remaining_question_ids!==undefined&&(!Array.isArray(result.remaining_question_ids)
        ||result.remaining_question_ids.some(id=>typeof id!=='string'||!/^[A-Za-z0-9_-]{1,80}$/.test(id))))
      ||typeof result.state!=='string')
    throw new Error('Owner confirmation did not match this exact held question and application.');
  return result as OwnerAnswerApprovalResult;
}
