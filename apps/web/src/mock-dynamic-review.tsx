import {useEffect, useRef, useState} from 'react';
import {api} from './api';

type ShapeObservation={question_id:string;kind:'OPTIONAL'|'REPEAT';group:string};
type ShapeSlot={question_id:string;answer_id:string;control_id:string;control_name:string;
  tag:'select';input_type:'select-one';required:boolean;visible:true;conditional:true;optional:boolean;repeatable:boolean};
type ShapeChoice={version:1;fingerprint:string;optional_sections:{id:string;visible:true;slots:ShapeSlot[]}[];
  repeatable_groups:{id:string;minimum_rows:number;maximum_rows:number;required:boolean;
    rows:{id:string;order:number;slots:ShapeSlot[]}[]}[]};
type ShapeSelection={version:1;optional_sections:string[];repeatable_groups:{id:string;row_ids:string[]}[]};
type ShapeReview={version:1;request_id:string;fingerprint:string;choice:ShapeChoice;acknowledged:true;reviewed_at:string};
type Snapshot={profile_id:string;application_id:string;ready:boolean;fingerprint:string;
  fields:{question_id:string;label:string;value:string|null}[];observations:ShapeObservation[];
  shape_choice:ShapeChoice|null;latest_shape_review:ShapeReview|null;
  blockers:string[];latest_review:{fingerprint:string}|null;submission_enabled:false};
type Props={profileId:string;applicationId:string;applicationState:string;disabled?:boolean};
type ViewProps={profileId:string;applicationId:string;snapshot:Snapshot|null;checked:boolean;busy:boolean;
  shapeChecked:boolean;shapeSelection:ShapeSelection;disabled:boolean;error:string;notice:string;
  onChecked:(value:boolean)=>void;onShapeChecked:(value:boolean)=>void;
  onShapeSelection:(value:ShapeSelection)=>void;onSave:()=>void;onSaveShape:()=>void;onRefresh:()=>void};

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

function validShapeSlot(value:unknown):value is ShapeSlot {
  if(!value||typeof value!=='object')return false;
  const slot=value as Record<string,unknown>;
  return Object.keys(slot).sort().join(',')===
    'answer_id,conditional,control_id,control_name,input_type,optional,question_id,repeatable,required,tag,visible'&&
    ['answer_id','control_id','control_name','question_id'].every(key=>
      typeof slot[key]==='string'&&SAFE_SHAPE_ID.test(slot[key] as string))&&
    slot.tag==='select'&&slot.input_type==='select-one'&&typeof slot.required==='boolean'&&
    slot.visible===true&&slot.conditional===true&&typeof slot.optional==='boolean'&&
    typeof slot.repeatable==='boolean'&&slot.optional!==slot.repeatable;
}

function validShapeChoice(value:unknown):value is ShapeChoice {
  if(!value||typeof value!=='object')return false;
  const choice=value as Record<string,unknown>;
  if(Object.keys(choice).sort().join(',')!=='fingerprint,optional_sections,repeatable_groups,version'||
    choice.version!==1||typeof choice.fingerprint!=='string'||!FINGERPRINT.test(choice.fingerprint)||
    !Array.isArray(choice.optional_sections)||choice.optional_sections.length>20||
    !Array.isArray(choice.repeatable_groups)||choice.repeatable_groups.length>20)return false;
  const sections=choice.optional_sections as unknown[],groups=choice.repeatable_groups as unknown[];
  const ids=new Set<string>(),questions=new Set<string>(),answers=new Set<string>();
  for(const raw of sections){
    if(!raw||typeof raw!=='object')return false;
    const section=raw as Record<string,unknown>;
    if(Object.keys(section).sort().join(',')!=='id,slots,visible'||typeof section.id!=='string'||
      !SAFE_SHAPE_ID.test(section.id)||section.visible!==true||ids.has(section.id)||
      !Array.isArray(section.slots)||!section.slots.length)return false;
    ids.add(section.id);
    for(const slot of section.slots){
      if(!validShapeSlot(slot)||slot.optional!==true||slot.repeatable!==false||
        questions.has(slot.question_id)||answers.has(slot.answer_id))return false;
      questions.add(slot.question_id);answers.add(slot.answer_id);
    }
  }
  for(const raw of groups){
    if(!raw||typeof raw!=='object')return false;
    const group=raw as Record<string,unknown>;
    if(Object.keys(group).sort().join(',')!=='id,maximum_rows,minimum_rows,required,rows'||typeof group.id!=='string'||
      !SAFE_SHAPE_ID.test(group.id)||ids.has(group.id)||!Array.isArray(group.rows)||
      group.rows.length>2||typeof group.minimum_rows!=='number'||
      !Number.isInteger(group.minimum_rows)||group.minimum_rows<0||group.minimum_rows>2||
      typeof group.maximum_rows!=='number'||!Number.isInteger(group.maximum_rows)||
      group.maximum_rows<group.minimum_rows||group.maximum_rows>2||
      typeof group.required!=='boolean'||group.rows.length<group.minimum_rows||
      group.rows.length>group.maximum_rows)return false;
    ids.add(group.id);
    const rowIds=new Set<string>();
    for(let index=0;index<group.rows.length;index++){
      const rawRow=group.rows[index];
      if(!rawRow||typeof rawRow!=='object')return false;
      const row=rawRow as Record<string,unknown>;
      if(Object.keys(row).sort().join(',')!=='id,order,slots'||typeof row.id!=='string'||
        !SAFE_SHAPE_ID.test(row.id)||rowIds.has(row.id)||row.order!==index||
        !Array.isArray(row.slots)||!row.slots.length)return false;
      rowIds.add(row.id);
      for(const slot of row.slots){
        if(!validShapeSlot(slot)||slot.optional!==false||slot.repeatable!==true||
          questions.has(slot.question_id)||answers.has(slot.answer_id))return false;
        questions.add(slot.question_id);answers.add(slot.answer_id);
      }
    }
  }
  return groups.reduce<number>((total,raw)=>total+((raw as Record<string,unknown>).rows as unknown[]).length,0)<=2;
}

function validReviewedShape(value:unknown,candidate:ShapeChoice):value is ShapeChoice {
  if(!validShapeChoice(value))return false;
  const reviewed=value as ShapeChoice;
  if(reviewed.fingerprint!==candidate.fingerprint)return false;
  const optionalIds=candidate.optional_sections.map(section=>section.id);
  if(reviewed.optional_sections.some(section=>!optionalIds.includes(section.id)||
    JSON.stringify(section)!==JSON.stringify(candidate.optional_sections.find(item=>item.id===section.id)))||
    reviewed.optional_sections.map(section=>section.id).join('\u0000')!==
      optionalIds.filter(id=>reviewed.optional_sections.some(section=>section.id===id)).join('\u0000'))return false;
  if(reviewed.repeatable_groups.length!==candidate.repeatable_groups.length)return false;
  return reviewed.repeatable_groups.every((group,index)=>{
    const current=candidate.repeatable_groups[index];
    return group.id===current.id&&group.minimum_rows===current.minimum_rows&&
      group.maximum_rows===current.maximum_rows&&group.required===current.required&&
      group.rows.length<=current.rows.length&&group.rows.every((row,rowIndex)=>
        JSON.stringify(row)===JSON.stringify(current.rows[rowIndex]));
  });
}

function shapeSelectionFromReceipt(choice:ShapeChoice):ShapeSelection {
  return {version:1,optional_sections:choice.optional_sections.map(section=>section.id),
    repeatable_groups:choice.repeatable_groups.map(group=>({id:group.id,
      row_ids:group.rows.map(row=>row.id)}))};
}

function validShapeSelection(value:unknown,candidate:ShapeChoice):value is ShapeSelection {
  if(!value||typeof value!=='object')return false;
  const selection=value as Record<string,unknown>;
  if(Object.keys(selection).sort().join(',')!=='optional_sections,repeatable_groups,version'||
    selection.version!==1||!Array.isArray(selection.optional_sections)||
    !Array.isArray(selection.repeatable_groups))return false;
  const sectionIds=candidate.optional_sections.map(section=>section.id);
  const selectedSections=selection.optional_sections;
  if(selectedSections.some(id=>typeof id!=='string'||!sectionIds.includes(id))||
    new Set(selectedSections).size!==selectedSections.length||
    selectedSections.join('\u0000')!==sectionIds.filter(id=>selectedSections.includes(id)).join('\u0000'))return false;
  const groupIds=candidate.repeatable_groups.map(group=>group.id);
  const selectedGroups=selection.repeatable_groups as unknown[];
  if(selectedGroups.some(item=>!item||typeof item!=='object'||
    Object.keys(item as Record<string,unknown>).sort().join(',')!=='id,row_ids'||
    typeof (item as Record<string,unknown>).id!=='string'||
    !groupIds.includes((item as Record<string,string>).id)||
    !Array.isArray((item as Record<string,unknown>).row_ids))||
    new Set(selectedGroups.map(item=>(item as Record<string,unknown>).id)).size!==selectedGroups.length||
    selectedGroups.map(item=>(item as Record<string,string>).id).join('\u0000')!==
      groupIds.filter(id=>selectedGroups.some(item=>(item as Record<string,string>).id===id)).join('\u0000'))return false;
  return selectedGroups.reduce<number>((total,item)=>total+(item as {row_ids:string[]}).row_ids.length,0)<=2&&
    selectedGroups.every(item=>{
    const selected=item as {id:string;row_ids:string[]};
    const current=candidate.repeatable_groups.find(group=>group.id===selected.id)!;
    const rowIds=current.rows.map(row=>row.id);
    return selected.row_ids.length>=current.minimum_rows&&selected.row_ids.length<=current.maximum_rows&&
      selected.row_ids.every((id,index)=>id===rowIds[index]);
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
  if((snapshot.shape_choice!==null&&!validShapeChoice(snapshot.shape_choice))||
    (snapshot.shape_choice===null&&snapshot.latest_shape_review!==null))return false;
  if(snapshot.latest_shape_review!==null){
    if(!snapshot.latest_shape_review||typeof snapshot.latest_shape_review!=='object')return false;
    const review=snapshot.latest_shape_review as Record<string,unknown>;
    if(Object.keys(review).sort().join(',')!=='acknowledged,choice,fingerprint,request_id,reviewed_at,version'||
      review.version!==1||review.acknowledged!==true||typeof review.request_id!=='string'||
      !SAFE_SHAPE_ID.test(review.request_id)||typeof review.fingerprint!=='string'||
      review.fingerprint!==((snapshot.shape_choice as ShapeChoice|null)?.fingerprint)||
      typeof review.reviewed_at!=='string'||
      !validReviewedShape(review.choice,snapshot.shape_choice as ShapeChoice))return false;
  }
  if(!snapshot.fields.every(field=>!!field&&typeof field==='object'&&
    typeof (field as Record<string,unknown>).question_id==='string'&&
    typeof (field as Record<string,unknown>).label==='string'&&
    ((field as Record<string,unknown>).value===null||typeof (field as Record<string,unknown>).value==='string')))return false;
  const review=snapshot.latest_review;
  return review===null||!!review&&typeof review==='object'&&
    typeof (review as Record<string,unknown>).fingerprint==='string'&&
    FINGERPRINT.test((review as Record<string,string>).fingerprint);
}

function emptyShapeSelection(choice:ShapeChoice|null):ShapeSelection {
  return {version:1,optional_sections:[],repeatable_groups:
    (choice?.repeatable_groups??[]).map(group=>({id:group.id,row_ids:[]}))};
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
      {snapshot.blockers.includes('MOCK_DYNAMIC_FIELDS_UNSUPPORTED')&&<p role="status">Optional and repeatable controls remain excluded from field filling, even after shape consent.</p>}
      {snapshot.shape_choice&&<section aria-label="Manual shape choice">
        <h4>Review the observed form shape</h4>
        <p>Choose the visible optional sections and ordered known rows to include in this shape review. This records shape consent only; it does not fill fields or permit submission.</p>
        {snapshot.shape_choice.optional_sections.map(section=><label key={`optional-${section.id}`}>
          <input type="checkbox" aria-label={`Include optional section ${section.id}`} checked={props.shapeSelection.optional_sections.includes(section.id)}
            disabled={locked} onChange={event=>props.onShapeSelection({...props.shapeSelection,
              optional_sections:event.currentTarget.checked
                ?snapshot.shape_choice!.optional_sections.filter(item=>props.shapeSelection.optional_sections.includes(item.id)||item.id===section.id).map(item=>item.id)
                :props.shapeSelection.optional_sections.filter(id=>id!==section.id)})}/>
          Include visible optional section <code>{section.id}</code>
        </label>)}
        {snapshot.shape_choice.repeatable_groups.map(group=><fieldset key={`repeat-${group.id}`}>
          <legend>Ordered rows for <code>{group.id}</code> ({group.minimum_rows} to {group.maximum_rows})</legend>
          {group.rows.map(row=>{
            const selected=props.shapeSelection.repeatable_groups.find(item=>item.id===group.id)?.row_ids??[];
            const selectedCount=props.shapeSelection.repeatable_groups.reduce((total,item)=>total+item.row_ids.length,0);
            return <label key={row.id}>
              <input type="checkbox" aria-label={`Include row ${row.order+1} from ${group.id}`} checked={selected.includes(row.id)}
                disabled={locked||(!selected.includes(row.id)&&(row.order>selected.length||selectedCount>=2))}
                onChange={event=>props.onShapeSelection({...props.shapeSelection,
                  repeatable_groups:snapshot.shape_choice!.repeatable_groups.map(item=>({id:item.id,
                    row_ids:item.id!==group.id?(props.shapeSelection.repeatable_groups.find(choice=>choice.id===item.id)?.row_ids??[]):
                      item.rows.slice(0,event.currentTarget.checked?row.order+1:row.order).map(candidate=>candidate.id)}))})}/>
              Include row {row.order+1}
            </label>;
          })}
        </fieldset>)}
        <label><input type="checkbox" checked={props.shapeChecked} disabled={locked}
          onChange={event=>props.onShapeChecked(event.currentTarget.checked)}/>
          I reviewed this exact shape for this profile and application
        </label>
        <button type="button" disabled={locked||!props.shapeChecked||!validShapeSelection(props.shapeSelection,snapshot.shape_choice)}
          onClick={props.onSaveShape}>Save manual shape choice</button>
        {snapshot.latest_shape_review?.fingerprint===snapshot.shape_choice.fingerprint&&
          JSON.stringify(shapeSelectionFromReceipt(snapshot.latest_shape_review.choice))===
            JSON.stringify(props.shapeSelection)&&<p role="status">
          Manual shape choice saved for this current form shape. It does not authorize field filling or submission.
        </p>}
      </section>}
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
  const [shapeChecked,setShapeChecked]=useState(false),[shapeSelection,setShapeSelection]=useState<ShapeSelection>(emptyShapeSelection(null));
  const [busy,setBusy]=useState(false),[error,setError]=useState(''),[notice,setNotice]=useState('');
  const alive=useRef(false),generation=useRef(0),working=useRef(false);
  const pending=useRef<{request_id:string;fingerprint:string}|null>(null);
  const pendingShape=useRef<{request_id:string;fingerprint:string;key:string}|null>(null);

  async function refresh() {
    const current=++generation.current;
    setChecked(false);setShapeChecked(false);setShapeSelection(emptyShapeSelection(null));setSnapshot(null);setError('');
    try {
      const result=await api<unknown>(path);
      if(!currentSnapshot(result,props.profileId,props.applicationId))
        throw new Error('Conditional review response is incompatible with the current application.');
      if(alive.current&&generation.current===current){
        setSnapshot(result);setShapeSelection(result.latest_shape_review
          ?shapeSelectionFromReceipt(result.latest_shape_review.choice):emptyShapeSelection(result.shape_choice));
      }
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
  async function saveShape() {
    if(working.current||props.disabled||!snapshot?.shape_choice||!shapeChecked)return;
    if(!validShapeSelection(shapeSelection,snapshot.shape_choice))return;
    working.current=true;setBusy(true);setShapeChecked(false);setError('');setNotice('');
    const key=JSON.stringify({fingerprint:snapshot.shape_choice.fingerprint,choice:shapeSelection});
    if(pendingShape.current?.key!==key)
      pendingShape.current={request_id:crypto.randomUUID(),fingerprint:snapshot.shape_choice.fingerprint,key};
    try {
      await api(`${path}/shape-choice`,{method:'POST',body:JSON.stringify({
        request_id:pendingShape.current.request_id,fingerprint:pendingShape.current.fingerprint,
        choice:shapeSelection,acknowledged:true})});
      if(!alive.current)return;
      pendingShape.current=null;
      await refresh();
    } catch(failure) {
      if(!alive.current)return;
      await refresh();
      if(alive.current)setNotice((failure as {status?:number}).status===409
        ?'The observed form shape or inputs changed. Refresh and review the current shape.'
        :'The shape acknowledgement could not be confirmed. Refresh before retrying.');
    } finally {
      working.current=false;
      if(alive.current)setBusy(false);
    }
  }
  return <MockDynamicReviewView profileId={props.profileId} applicationId={props.applicationId}
    snapshot={snapshot} checked={checked} busy={busy} shapeChecked={shapeChecked} shapeSelection={shapeSelection}
    disabled={!!props.disabled} error={error} notice={notice} onChecked={setChecked}
    onShapeChecked={setShapeChecked} onShapeSelection={setShapeSelection}
    onSave={()=>void save()} onSaveShape={()=>void saveShape()} onRefresh={()=>void refresh()}/>;
}
