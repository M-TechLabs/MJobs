import React from 'react';

export type CompanyClaimSource={
  origin:'PAGE'|'EMPLOYER_STATEMENT';sentence:string;preceding:string[];cut_off:boolean;
};
export type CompanyClaim={
  field:'summary'|'industry'|'key_signal'|'user_provided';text:string;sources:CompanyClaimSource[];
};

const fieldLabels={summary:'Summary',industry:'Industry',key_signal:'Key signal',user_provided:'Text you typed'} as const;

function isText(value:unknown):value is string{
  return typeof value==='string'&&!!value.trim()&&value.length<=20000;
}
function isRecord(value:unknown):value is Record<string,unknown>{
  return !!value&&typeof value==='object'&&!Array.isArray(value);
}

/** Returns null unless every company claim in the letter can be reviewed: a
 * generated claim needs a source sentence, and typed text never has one. */
export function parseCompanyClaims(value:unknown,origin:'USER_PROVIDED'|'GENERATED'|null):CompanyClaim[]|null{
  if(origin===null)return value===undefined||(Array.isArray(value)&&!value.length)?[]:null;
  if(!Array.isArray(value)||!value.length||value.length>50)return null;
  const claims:CompanyClaim[]=[];
  for(const claim of value){
    if(!isRecord(claim)||!isText(claim.text)||!Array.isArray(claim.sources))return null;
    const field=claim.field;
    if(origin==='USER_PROVIDED'){
      if(field!=='user_provided'||claim.sources.length)return null;
    }else if((field!=='summary'&&field!=='industry'&&field!=='key_signal')||!claim.sources.length)return null;
    const sources:CompanyClaimSource[]=[];
    for(const source of claim.sources){
      if(!isRecord(source)||(source.origin!=='PAGE'&&source.origin!=='EMPLOYER_STATEMENT')||
        !isText(source.sentence)||!Array.isArray(source.preceding)||!source.preceding.every(isText)||
        typeof source.cut_off!=='boolean')return null;
      sources.push({origin:source.origin,sentence:source.sentence,preceding:[...source.preceding],cut_off:source.cut_off});
    }
    claims.push({field:field as CompanyClaim['field'],text:claim.text,sources});
  }
  return claims;
}

export function CompanyClaimSources({claims,sourceUrl}:{claims:readonly CompanyClaim[];sourceUrl:string}){
  return <section aria-label="Company claim source sentences">
    <h4>Check each company claim against its source sentence</h4>
    <p>MJobs checks only that the quoted words appear on the source. It does not check meaning.
      Read each whole sentence for words such as “not”, “only” or “planned” that the quote leaves out.</p>
    <ul>{claims.map((claim,index)=><li key={index}>
      <p>{fieldLabels[claim.field]}: <strong>{claim.text}</strong></p>
      {claim.field==='user_provided'
        ?<p>No source sentence was captured for text you typed. Check it yourself at {sourceUrl}.</p>
        :claim.sources.map((source,position)=><div key={position}>
          {source.preceding.map((text,line)=><p key={line}>Text just before: {text}</p>)}
          <p>Source sentence ({source.origin==='PAGE'?'captured page':'employer statement on the page'}):</p>
          <blockquote>{source.sentence}</blockquote>
          {source.cut_off&&<p role="alert">The captured page text ends here, so this sentence may be incomplete. Check {sourceUrl}.</p>}
        </div>)}
    </li>)}</ul>
  </section>;
}

export type SavedLetterWithClaims={
  generation_context?:unknown;company_claims?:unknown;
};

/** Origin and address of the company context saved with a letter, if it used any.
 * Older letters may record it only in the job snapshot; the server counts both. */
export function savedCompanyContext(generationContext:unknown):{origin:'USER_PROVIDED'|'GENERATED';sourceUrl:string}|null{
  const saved=isRecord(generationContext)?generationContext:{};
  const snapshot=isRecord(saved.job_snapshot)?saved.job_snapshot:{};
  const attributes=isRecord(snapshot.attributes)?snapshot.attributes:{};
  const used=saved.company_context||attributes.approved_company_context;
  if(!used)return null;
  const context=isRecord(used)?used:{};
  return {origin:context.content_origin==='USER_PROVIDED'?'USER_PROVIDED':'GENERATED',
    sourceUrl:isText(context.source_url)?context.source_url:'the company source'};
}

/** Source sentences for a saved letter, wherever that letter's text is shown. */
export function SavedLetterClaimSources({letter}:{letter:SavedLetterWithClaims}){
  const context=savedCompanyContext(letter.generation_context);
  // A null list is the server saying company text was used and cannot be shown.
  if(!context&&letter.company_claims!==null)return null;
  const claims=context&&parseCompanyClaims(letter.company_claims,context.origin);
  if(!context||!claims)return <p role="alert">The source sentences for the company claims in this letter are unavailable.
    Do not use this letter until you prepare a new version.</p>;
  return <CompanyClaimSources claims={claims} sourceUrl={context.sourceUrl}/>;
}
