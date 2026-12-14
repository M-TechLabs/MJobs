import {useEffect, useRef, useState} from 'react';
import {api} from './api';

type ShapeObservation={question_id:string;kind:'OPTIONAL'|'REPEAT';group:string};
type Snapshot={profile_id:string;application_id:string;ready:boolean;fingerprint:string;
  fields:{question_id:string;label:string;value:string|null}[];observations:ShapeObservation[];
  blockers:string[];latest_review:{fingerprint:string}|null;submission_enabled:false};
type Props={profileId:string;applicationId:string;applicationState:string;disabled?:boolean};
type ViewProps={profileId:string;applicationId:string;snapshot:Snapshot|null;checked:boolean;busy:boolean;
  disabled:boolean;error:string;notice:string;
  onChecked:(value:boolean)=>void;onSave:()=>void;onRefresh:()=>void};

const SAFE_SHAPE_ID=/^[A-Za-z0-9_-]{1,80}$/;
const FINGERPRINT=/^[a-f0-9]{64}$/;

function validObservations(value:unknown):value is ShapeObservation[] {
  if(!Array.isArray(value)||value.length>20)return false;
  const seen=new Set<string>();
  return value.every(item=>{
    if(!item||typeof item!=='object')return false;
    const observation=item as Record<string,unknown>;
    if(Object.keys(observation).sort().join(',')!=='group,kind,question_id'||
      typeof observation.question_id!=='string'||!SAFE_SHAPE_ID.test(observation.question_id)||
      typeof observation.group!=='string'||!SAFE_SHAPE_ID.test(observation.group)||
      (observation.kind!=='OPTIONAL'&&observation.kind!=='REPEAT')||seen.has(observation.question_id))return false;
    seen.add(observation.question_id);
    return true;
  });
}

function currentSnapshot(value:unknown,profileId:string,applicationId:string):value is Snapshot {
  if(!value||typeof value!=='object')return false;
  const snapshot=value as Record<string,unknown>;
  if(snapshot.profile_id!==profileId||snapshot.application_id!==applicationId||
    snapshot.submission_enabled!==false||typeof snapshot.ready!=='boolean'||
    typeof snapshot.fingerprint!=='string'||!FINGERPRINT.test(snapshot.fingerprint)||
    !Array.isArray(snapshot.blockers)||snapshot.blockers.some(blocker=>typeof blocker!=='string')||
    !Array.isArray(snapshot.fields)||snapshot.fields.length>20||!validObservations(snapshot.observations))return false;
  if(!snapshot.fields.every(field=>!!field&&typeof field==='object'&&
    typeof (field as Record<string,unknown>).question_id==='string'&&
    typeof (field as Record<string,unknown>).label==='string'&&
    ((field as Record<string,unknown>).value===null||typeof (field as Record<string,unknown>).value==='string')))return false;
  const review=snapshot.latest_review;
  return review===null||!!review&&typeof review==='object'&&
    typeof (review as Record<string,unknown>).fingerprint==='string'&&
    FINGERPRINT.test((review as Record<string,string>).fingerprint);
}

export function MockDynamicReviewView(props:ViewProps) {
  const snapshot=props.snapshot&&currentSnapshot(props.snapshot,props.profileId,props.applicationId)
    ?props.snapshot:null;
  if(snapshot?.blockers.includes('NO_OBSERVED_CONDITIONAL_FIELDS')&&!snapshot.observations.length)return null;
  const locked=props.busy||props.disabled;
  if(props.snapshot&&!snapshot)return <section className="panel" aria-label="Conditional dry-run review">
    <h3>Review conditional answers</h3>
    <p role="alert">The review does not match the selected application or contains unsupported shape data. Refresh before reviewing.</p>
    <button type="button" disabled={locked} onClick={props.onRefresh}>Refresh conditional review</button>
  </section>;
  return <section className="panel" aria-label="Conditional dry-run review">
    <h3>Review conditional answers</h3>
    <p>{snapshot?.fields.length
      ? 'The local form revealed additional required fields. Review these approved answers before a dry-run only. This does not permit submission.'
      : 'The local form may contain optional or repeatable sections. Review any observed shapes manually; this does not permit submission.'}</p>
    {snapshot&&<>
      {snapshot.observations.length>0&&<section aria-label="Observed optional and repeatable controls">
        <h4>Observed optional and repeatable controls</h4>
        <p>Review these shapes manually. They describe section and group markers only; they do not verify how hiding a section or adding and removing rows behaves. No field values are included here.</p>
        <ul>{snapshot.observations.map(observation=><li key={observation.question_id}>
          <strong>{observation.kind==='OPTIONAL'?'Optional section':'Repeatable group'}</strong>
          {' · '}Control ID <code>{observation.question_id}</code>
          {' · '}Group ID <code>{observation.group}</code>
        </li>)}</ul>
      </section>}
      <dl>{snapshot.fields.map(field=><div key={field.question_id}><dt>{field.label}</dt><dd>{field.value??'Needs a verified answer'}</dd></div>)}</dl>
      {snapshot.blockers.includes('MOCK_DYNAMIC_FIELDS_UNSUPPORTED')&&<p role="status">These optional or repeatable shapes are read-only observations. MJobs cannot validate their behavior automatically.</p>}
      {!snapshot.ready&&!snapshot.blockers.includes('MOCK_DYNAMIC_FIELDS_UNSUPPORTED')&&<p role="status">The current form or inputs need a fresh dry-run inspection, or a verified matching answer. Earlier review cannot be reused.</p>}
      {snapshot.ready&&snapshot.latest_review?.fingerprint===snapshot.fingerprint&&<p role="status">Conditional review saved. Choose a new reviewed dry-run in the controls below to continue.</p>}
      {snapshot.fields.length>0&&<>
        <label><input type="checkbox" checked={props.checked} disabled={locked||!snapshot.ready}
          onChange={event=>props.onChecked(event.currentTarget.checked)}/>I reviewed these conditional answers for a dry-run only</label>
        <button type="button" disabled={locked||!snapshot.ready||!props.checked} onClick={props.onSave}>Save conditional-field review</button>
      </>}
    </>}
    <button type="button" disabled={locked} onClick={props.onRefresh}>Refresh conditional review</button>
    {props.error&&<p role="alert">{props.error}</p>}
    {props.notice&&<p role="status">{props.notice}</p>}
  </section>;
}

export function MockDynamicReview(props:Props) {
  return <Controller key={`${props.profileId}\u0000${props.applicationId}`} {...props}/>;
}

function Controller(props:Props) {
  const path=`/profiles/${encodeURIComponent(props.profileId)}/applications/${encodeURIComponent(props.applicationId)}/mock-dynamic-review`;
  const [snapshot,setSnapshot]=useState<Snapshot|null>(null),[checked,setChecked]=useState(false);
  const [busy,setBusy]=useState(false),[error,setError]=useState(''),[notice,setNotice]=useState('');
  const alive=useRef(false),generation=useRef(0),working=useRef(false);
  const pending=useRef<{request_id:string;fingerprint:string}|null>(null);

  async function refresh() {
    const current=++generation.current;
    setChecked(false);setSnapshot(null);setError('');
    try {
      const result=await api<unknown>(path);
      if(!currentSnapshot(result,props.profileId,props.applicationId))
        throw new Error('Conditional review response is incompatible with the current application.');
      if(alive.current&&generation.current===current)setSnapshot(result);
    } catch {
      if(alive.current&&generation.current===current)setError('Could not verify the current conditional fields. Refresh before reviewing.');
    }
  }
  useEffect(()=>{
    alive.current=true;void refresh();
    return ()=>{alive.current=false;generation.current++;};
  },[path,props.applicationState]);

  async function save() {
    if(working.current||props.disabled||!snapshot?.ready||!checked)return;
    working.current=true;setBusy(true);setChecked(false);setError('');setNotice('');
    if(pending.current?.fingerprint!==snapshot.fingerprint)
      pending.current={request_id:crypto.randomUUID(),fingerprint:snapshot.fingerprint};
    try {
      await api(path,{method:'POST',body:JSON.stringify({...pending.current,acknowledged:true})});
      if(!alive.current)return;
      pending.current=null;
      await refresh();
    } catch(failure) {
      if(!alive.current)return;
      await refresh();
      if(alive.current)setNotice((failure as {status?:number}).status===409
        ?'The form or inputs changed. Review the refreshed values before continuing.'
        :'The acknowledgement could not be confirmed. Refresh the saved review; retrying retains the same request.');
    } finally {
      working.current=false;
      if(alive.current)setBusy(false);
    }
  }
  return <MockDynamicReviewView profileId={props.profileId} applicationId={props.applicationId}
    snapshot={snapshot} checked={checked} busy={busy} disabled={!!props.disabled}
    error={error} notice={notice} onChecked={setChecked} onSave={()=>void save()} onRefresh={()=>void refresh()}/>;
}
