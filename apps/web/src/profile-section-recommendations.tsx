import React, {useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState} from 'react';
import {
  PROFILE_SECTION_KEYS,
  createProfileSectionRecommendationsClient,
  type ProfileSectionApiCall,
  type ProfileSectionKey,
  type ProfileSectionRecommendation,
  type ProfileSectionRecommendationRevision,
  type ProfileSectionRecommendationsClient,
  type ProfileSectionRecommendationsSnapshot,
} from './profile-section-recommendations-client';
import { Button, ErrorState, Field, LedgerSection, SkeletonRows, StatusChip } from './ui/components';
import './career-stories.css';

const LABELS:Record<ProfileSectionKey,string>={headline:'Headline',about:'About',experience:'Experience',skills:'Skills'};
const EMPTY_SECTIONS:Record<ProfileSectionKey,string>={headline:'',about:'',experience:'',skills:''};
type ProfileSnapshot={id:string;version:string;preferences?:{desired_roles?:unknown;career_goals?:unknown}};

export function profileRecommendationGoals(profile:ProfileSnapshot):string[] {
  const preferences=profile.preferences||{};
  const values=[...(Array.isArray(preferences.desired_roles)?preferences.desired_roles:[]),
    ...(typeof preferences.career_goals==='string'?preferences.career_goals.split(/\r?\n/):[])];
  const seen=new Set<string>();
  return values.flatMap(value=>{
    if(typeof value!=='string'||!value.trim()||value.trim().length>500)return [];
    const goal=value.trim();const key=goal.toLocaleLowerCase();
    if(seen.has(key))return [];
    seen.add(key);return [goal];
  }).slice(0,20);
}

function validRevision(value:unknown,profileId:string,profileVersion?:string,version?:number):value is ProfileSectionRecommendationRevision {
  if(!value||typeof value!=='object')return false;
  const revision=value as ProfileSectionRecommendationRevision;
  return typeof revision.id==='string'&&revision.id.length>0&&revision.profile_id===profileId
    &&Number.isSafeInteger(revision.version)&&revision.version>0
    &&(version===undefined||revision.version===version)
    &&(profileVersion===undefined||revision.profile_version===profileVersion)
    &&typeof revision.profile_version==='string'&&Array.isArray(revision.goal_snapshot)
    &&revision.goal_snapshot.every(goal=>typeof goal==='string')
    &&Array.isArray(revision.recommendations)&&revision.recommendations.length===PROFILE_SECTION_KEYS.length
    &&PROFILE_SECTION_KEYS.every(section=>{
      const row=revision.recommendations.find(item=>item?.section===section);
      return !!row&&typeof row.recommendation_id==='string'&&typeof row.before_text==='string'
        &&typeof row.after_text==='string'&&Array.isArray(row.fact_ids)
        &&row.fact_ids.every(id=>typeof id==='string')&&Array.isArray(row.missing_evidence)
        &&Array.isArray(row.supporting_facts)
        &&row.supporting_facts.every(fact=>!!fact&&typeof fact.fact_id==='string'&&typeof fact.text==='string')
        &&JSON.stringify(row.fact_ids)===JSON.stringify(row.supporting_facts.map(fact=>fact.fact_id))
        &&row.after_text===row.supporting_facts.map(fact=>fact.text).join('\n')
        &&row.missing_evidence.every(reason=>typeof reason==='string')
        &&!!revision.decisions&&['PENDING','ACCEPTED','REJECTED','EDITED'].includes(revision.decisions[row.recommendation_id]?.decision)
        &&(revision.decisions[row.recommendation_id]?.edited_text===null
          ||typeof revision.decisions[row.recommendation_id]?.edited_text==='string')
        &&(revision.decisions[row.recommendation_id]?.decision!=='EDITED'
          ||revision.decisions[row.recommendation_id]?.edited_text_validation==='USER_AUTHORED_UNVALIDATED');
    })&&typeof revision.created_at==='string';
}

function validSnapshot(value:ProfileSectionRecommendationsSnapshot,profileId:string):ProfileSectionRecommendationRevision[] {
  if(!value||value.profile_id!==profileId||!Array.isArray(value.versions))throw new Error('scope');
  const versions=value.versions;
  if(!versions.every(row=>validRevision(row,profileId))
    ||versions.some((row,index)=>row.version!==index+1)
    ||(value.current?.id??null)!==(versions.at(-1)?.id??null))throw new Error('revision');
  return versions;
}

function newRequestId():string {
  if(typeof crypto!=='undefined'&&typeof crypto.randomUUID==='function')return crypto.randomUUID();
  return `profile-section-${Date.now()}-${Math.random().toString(36).slice(2)}`;
}

function decisionChipVariant(decision:string):'current'|'stale'|'degraded'|'attribute' {
  if(decision==='ACCEPTED')return 'current';
  if(decision==='REJECTED')return 'degraded';
  if(decision==='EDITED')return 'attribute';
  return 'stale';
}

export function ProfileSectionRecommendationsConnected({profileId,api,client:providedClient}: {
  profileId:string;
  api:ProfileSectionApiCall;
  client?:ProfileSectionRecommendationsClient;
}) {
  return <ProfileSectionRecommendationsForProfile key={profileId} profileId={profileId} api={api} client={providedClient}/>;
}

function ProfileSectionRecommendationsForProfile({profileId,api,client:providedClient}: {
  profileId:string;
  api:ProfileSectionApiCall;
  client?:ProfileSectionRecommendationsClient;
}) {
  const client=useMemo(()=>providedClient||createProfileSectionRecommendationsClient(api),[api,providedClient]);
  const [profile,setProfile]=useState<ProfileSnapshot|null>(null);
  const [goals,setGoals]=useState<string[]>([]);
  const [selectedGoals,setSelectedGoals]=useState<string[]>([]);
  const [before,setBefore]=useState<Record<ProfileSectionKey,string>>(EMPTY_SECTIONS);
  const [versions,setVersions]=useState<ProfileSectionRecommendationRevision[]>([]);
  const [editedDrafts,setEditedDrafts]=useState<Record<string,string>>({});
  const [loading,setLoading]=useState(true);
  const [saving,setSaving]=useState(false);
  const [error,setError]=useState('');
  const sequence=useRef(0);
  const actionSequence=useRef(0);
  const mounted=useRef(false);
  const profileRef=useRef<ProfileSnapshot|null>(null);
  const versionsRef=useRef<ProfileSectionRecommendationRevision[]>([]);
  const generateAttempt=useRef<{key:string;requestId:string}|null>(null);
  const decisionAttempts=useRef(new Map<string,string>());
  const profilePath=`/profiles/${encodeURIComponent(profileId)}`;
  const currentRevision=versions.at(-1);
  const revisionIsStale=!!profile&&!!currentRevision&&currentRevision.profile_version!==profile.version;

  useLayoutEffect(()=>{
    mounted.current=true;
    return()=>{mounted.current=false;sequence.current+=1;actionSequence.current+=1;};
  },[]);

  const scopeMatches=useCallback((scope:{profileId:string;profileVersion:string;revisionId:string|null;revisionVersion:number})=>{
    const latest=versionsRef.current.at(-1);
    return mounted.current&&profileRef.current?.id===scope.profileId
      &&profileRef.current.version===scope.profileVersion
      &&(latest?.id??null)===scope.revisionId&&(latest?.version??0)===scope.revisionVersion;
  },[]);
  const actionIsLive=useCallback((action:number,scope:{profileId:string;profileVersion:string})=>
    mounted.current&&action===actionSequence.current&&profileRef.current?.id===scope.profileId
      &&profileRef.current.version===scope.profileVersion,[]);
  const actionIsCurrent=useCallback((action:number)=>mounted.current&&action===actionSequence.current,[]);

  const load=useCallback(async()=>{
    const request=++sequence.current;
    setLoading(true);setError('');
    try {
      const [savedProfile,history]=await Promise.all([
        api<ProfileSnapshot>(profilePath),client.load(profileId),
      ]);
      if(request!==sequence.current||!mounted.current)return;
      if(savedProfile.id!==profileId||typeof savedProfile.version!=='string')throw new Error('scope');
      const loadedVersions=validSnapshot(history,profileId);
      profileRef.current=savedProfile;
      versionsRef.current=loadedVersions;
      setProfile(savedProfile);
      setGoals(profileRecommendationGoals(savedProfile));
      setVersions(loadedVersions);
      const latest=loadedVersions.at(-1);
      if(latest){
        const selectable=profileRecommendationGoals(savedProfile);
        setBefore(Object.fromEntries(latest.recommendations.map(item=>[item.section,item.before_text])) as Record<ProfileSectionKey,string>);
        setSelectedGoals(latest.goal_snapshot.filter(goal=>selectable.includes(goal)));
        setEditedDrafts(Object.fromEntries(latest.recommendations.map(item=>[
          item.recommendation_id,latest.decisions[item.recommendation_id]?.edited_text||'',
        ])));
      } else setSelectedGoals(current=>current.filter(goal=>profileRecommendationGoals(savedProfile).includes(goal)));
    } catch {
      if(request===sequence.current&&mounted.current)setError('Profile recommendations could not be loaded. Reload before editing.');
      throw new Error('Profile recommendations could not be loaded.');
    } finally { if(request===sequence.current&&mounted.current)setLoading(false); }
  },[api,client,profileId,profilePath]);

  useEffect(()=>{
    void load().catch(()=>undefined);
    return()=>{sequence.current+=1;};
  },[load]);

  const generate=useCallback(async()=>{
    if(!profile||selectedGoals.length===0||saving)return;
    const latest=versions.at(-1);
    const scope={profileId,profileVersion:profile.version,revisionId:latest?.id??null,revisionVersion:latest?.version??0};
    const action=++actionSequence.current;
    const active=()=>scopeMatches(scope)&&actionIsLive(action,scope);
    const live=()=>actionIsLive(action,scope);
    const expectedVersion=scope.revisionVersion;
    const payload={
      expected_version:expectedVersion,
      expected_profile_version:profile.version,
      selected_goals:selectedGoals,
      sections:PROFILE_SECTION_KEYS.map(section=>({section,before_text:before[section]})),
    };
    const key=JSON.stringify(payload);
    if(!generateAttempt.current||generateAttempt.current.key!==key)
      generateAttempt.current={key,requestId:newRequestId()};
    setSaving(true);setError('');
    try {
      const created=await client.create(profileId,{...payload,request_id:generateAttempt.current.requestId});
      if(!active())return;
      if(!validRevision(created,profileId,profile.version,expectedVersion+1))throw new Error('scope');
      await load();
      if(!live())return;
      // load() updates React state asynchronously; verify against a fresh read directly.
      const history=await client.load(profileId);
      if(!live())return;
      const rows=validSnapshot(history,profileId);
      const durable=rows.find(row=>row.id===created.id&&row.version===created.version);
      if(!durable||durable.profile_version!==created.profile_version
        ||JSON.stringify(durable.recommendations)!==JSON.stringify(created.recommendations)
        ||history.current?.id!==created.id)throw new Error('readback');
      if(!live())return;
      versionsRef.current=rows;
      setVersions(rows);setBefore(Object.fromEntries(durable.recommendations.map(item=>[item.section,item.before_text])) as Record<ProfileSectionKey,string>);
      generateAttempt.current=null;
    } catch {
      if(live()){
        try {await load();} catch { /* The durable state remains unknown until a later reload. */ }
        setError('The revision was not confirmed. Reload history before retrying; no external profile was changed.');
      }
    } finally {if(actionIsCurrent(action))setSaving(false);}
  },[actionIsCurrent,actionIsLive,before,client,load,profile,profileId,saving,scopeMatches,selectedGoals,versions]);

  const decide=useCallback(async(recommendation:ProfileSectionRecommendation,
    decision:'ACCEPTED'|'REJECTED'|'EDITED',editedText:string|null)=>{
    const latest=versions.at(-1);
    if(!latest||saving)return;
    const scope={profileId,profileVersion:profile?.version||'',revisionId:latest.id,revisionVersion:latest.version};
    const action=++actionSequence.current;
    const active=()=>scopeMatches(scope)&&actionIsLive(action,scope);
    const live=()=>actionIsLive(action,scope);
    const payload={expected_version:latest.version,changes:[{
      recommendation_id:recommendation.recommendation_id,decision,
      edited_text:decision==='EDITED'?editedText:null,
    }]};
    const key=JSON.stringify(payload);
    let requestId=decisionAttempts.current.get(key);
    if(!requestId){requestId=newRequestId();decisionAttempts.current.set(key,requestId);}
    setSaving(true);setError('');
    try {
      const created=await client.saveDecisions(profileId,{...payload,request_id:requestId});
      if(!active())return;
      if(!validRevision(created,profileId,latest.profile_version,latest.version+1))throw new Error('scope');
      const history=await client.load(profileId);
      if(!live())return;
      const rows=validSnapshot(history,profileId);
      const durable=rows.find(row=>row.id===created.id&&row.version===created.version);
      const decisionValue=durable?.decisions[recommendation.recommendation_id];
      if(!durable||durable.version!==latest.version+1
        ||decisionValue?.decision!==decision
        ||decisionValue.edited_text!==(decision==='EDITED'?editedText?.trim():null)
        ||history.current?.id!==created.id)throw new Error('readback');
      if(!active())return;
      versionsRef.current=rows;
      setVersions(rows);decisionAttempts.current.delete(key);
    } catch {
      if(live()){
        try {await load();} catch { /* Keep the durable outcome explicitly unresolved. */ }
        setError('That decision could not be confirmed. Reload recommendation history before trying again.');
      }
    } finally {if(actionIsCurrent(action))setSaving(false);}
  },[actionIsCurrent,actionIsLive,client,load,profileId,saving,scopeMatches,versions]);

  return (
    <div className="profile-recs-screen" aria-label="Profile section recommendations">
      <LedgerSection
        title="Profile section recommendations"
        description="Review your headline, about, experience, and skills sections against selected career goals. Suggestions quote only sourced, verified, approved profile facts. Accepting or editing a suggestion records your decision here; it never changes LinkedIn or any other external profile."
      >
        <div className="profile-recs-body">
          {loading && (
            <>
              <span className="career-story-sr-only">Loading saved profile facts and recommendation history…</span>
              <SkeletonRows count={3} />
            </>
          )}
          {error && (
            <ErrorState
              title="Recommendation error"
              problem={error}
              recovery="Reload recommendations before editing or recording decisions."
              action={
                <Button type="button" variant="secondary" disabled={loading||saving} onClick={()=>void load().catch(()=>undefined)}>
                  Reload recommendations
                </Button>
              }
            />
          )}
          {!loading && !error && profile && (
            <>
              <fieldset className="career-story-fieldset" disabled={saving}>
                <legend>Select career goals to guide this review</legend>
                {goals.length ? (
                  <div className="career-story-check-grid">
                    {goals.map(goal => (
                      <label className="career-story-check-item" key={goal}>
                        <input
                          type="checkbox"
                          checked={selectedGoals.includes(goal)}
                          onChange={event => setSelectedGoals(current =>
                            event.target.checked ? [...current, goal] : current.filter(item => item !== goal))}
                        />
                        <span>{goal}</span>
                      </label>
                    ))}
                  </div>
                ) : (
                  <p className="profile-recs-goal-empty">Save a desired role or career goal in Profile first.</p>
                )}
              </fieldset>

              <div>
                <h3 className="profile-recs-subheading">Current profile sections</h3>
              </div>
              <div className="profile-recs-sections-grid">
                {PROFILE_SECTION_KEYS.map(section => (
                  <Field key={section} id={`profile-rec-current-${section}`} label={`${LABELS[section]} · current text`}>
                    <textarea
                      aria-label={`Current ${LABELS[section]} text`}
                      maxLength={20_000}
                      value={before[section]}
                      onChange={event => setBefore(current => ({ ...current, [section]: event.target.value }))}
                    />
                  </Field>
                ))}
              </div>

              <div className="profile-recs-action-bar">
                <p className="profile-recs-note">
                  Provider-free, deterministic suggestions are available locally. Edited wording is retained as user-authored and unvalidated; no text is published or applied to your profile.
                </p>
                <Button
                  type="button"
                  variant="secondary"
                  loading={saving}
                  disabled={saving || selectedGoals.length === 0}
                  onClick={() => void generate()}
                >
                  {versions.length ? 'Create recommendation revision' : 'Review profile sections'}
                </Button>
              </div>

              {currentRevision && (
                <div className="profile-recs-items">
                  <h3 className="profile-recs-subheading">Recommendation revision {currentRevision.version}</h3>
                  {revisionIsStale && (
                    <p className="profile-recs-status-banner" role="status">
                      The saved recommendations use an older profile revision. Create a fresh recommendation revision before recording more decisions.
                    </p>
                  )}
                  <p className="profile-recs-note">Selected goals: {currentRevision.goal_snapshot.join('; ')}</p>
                  {currentRevision.recommendations.map(recommendation => {
                    const decision = currentRevision.decisions[recommendation.recommendation_id];
                    const decisionState = decision?.decision || 'PENDING';
                    return (
                      <section key={recommendation.recommendation_id} className="profile-recs-item" aria-label={`${LABELS[recommendation.section]} recommendation`}>
                        <div className="profile-recs-item-head">
                          <h4>{LABELS[recommendation.section]}</h4>
                          <StatusChip variant={decisionChipVariant(decisionState)}>
                            Decision: {decisionState}
                          </StatusChip>
                        </div>
                        <div className="profile-recs-compare">
                          <section className="profile-recs-compare-col">
                            <h5>Before</h5>
                            <pre>{recommendation.before_text || 'No current section text supplied.'}</pre>
                          </section>
                          <section className="profile-recs-compare-col">
                            <h5>Evidence-based suggestion</h5>
                            {recommendation.after_text ? <pre>{recommendation.after_text}</pre> : <p className="profile-recs-note">No section-level suggestion is available yet.</p>}
                            {recommendation.fact_ids.length ? (
                              <>
                                <p className="profile-recs-note">Supporting verified fact identifiers: {recommendation.fact_ids.join(', ')}</p>
                                <ul className="profile-recs-supporting-list" aria-label={`${LABELS[recommendation.section]} supporting facts`}>
                                  {recommendation.supporting_facts.map(fact => (
                                    <li key={fact.fact_id}><code>{fact.fact_id}</code>: {fact.text}</li>
                                  ))}
                                </ul>
                              </>
                            ) : (
                              <p className="profile-recs-note" role="status">No approved facts support this section. Add and verify evidence before using a claim.</p>
                            )}
                            {recommendation.missing_evidence.length > 0 && (
                              <p className="profile-recs-note" role="status">Missing evidence: {recommendation.missing_evidence.join('; ')}</p>
                            )}
                          </section>
                        </div>
                        <Field
                          id={`profile-rec-edit-${recommendation.recommendation_id}`}
                          label="Your edited wording (saved as unvalidated user text)"
                        >
                          <textarea
                            aria-label={`Your edited ${LABELS[recommendation.section]} wording`}
                            maxLength={20_000}
                            value={editedDrafts[recommendation.recommendation_id] || ''}
                            onChange={event => setEditedDrafts(current => ({ ...current, [recommendation.recommendation_id]: event.target.value }))}
                          />
                        </Field>
                        <div className="profile-recs-actions">
                          <Button type="button" variant="secondary" disabled={saving || revisionIsStale || !recommendation.fact_ids.length} onClick={() => void decide(recommendation, 'ACCEPTED', null)}>
                            Accept suggestion
                          </Button>
                          <Button type="button" variant="secondary" disabled={saving || revisionIsStale} onClick={() => void decide(recommendation, 'REJECTED', null)}>
                            Reject suggestion
                          </Button>
                          <Button
                            type="button"
                            variant="secondary"
                            disabled={saving || revisionIsStale}
                            onClick={() => {
                              const text = editedDrafts[recommendation.recommendation_id] || '';
                              if (text.trim()) void decide(recommendation, 'EDITED', text);
                            }}
                          >
                            Save edited wording
                          </Button>
                        </div>
                      </section>
                    );
                  })}
                </div>
              )}

              {versions.length > 0 && (
                <section aria-label="Immutable recommendation revision history">
                  <h3 className="profile-recs-subheading">Saved revisions</h3>
                  <ol className="profile-recs-history-list">
                    {versions.map(version => (
                      <li key={version.id}>
                        Revision {version.version} · profile snapshot {version.profile_version} · {version.created_at} · {Object.values(version.decisions).filter(item => item.decision !== 'PENDING').length} decisions recorded
                      </li>
                    ))}
                  </ol>
                </section>
              )}
            </>
          )}
        </div>
      </LedgerSection>
    </div>
  );
}
