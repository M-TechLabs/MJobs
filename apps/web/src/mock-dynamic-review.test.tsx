import {describe, expect, it} from 'vitest';
import {renderToStaticMarkup} from 'react-dom/server';
import {MockDynamicReviewView} from './mock-dynamic-review';
type Snapshot=NonNullable<Parameters<typeof MockDynamicReviewView>[0]['snapshot']>;
const snapshot:Snapshot={profile_id:'profile-a',application_id:'application-a',ready:true,fingerprint:'a'.repeat(64),
  fields:[{question_id:'region',label:'State or province',value:'Oklahoma'}],observations:[],blockers:[],
  shape_choice:null,latest_shape_review:null,latest_review:null,submission_enabled:false as const};
const base={profileId:'profile-a',applicationId:'application-a',snapshot,checked:false,busy:false,
  shapeChecked:false,shapeSelection:{version:1 as const,optional_sections:[],repeatable_groups:[]},disabled:false,
  error:'',notice:'',onChecked:()=>{},onShapeChecked:()=>{},onShapeSelection:()=>{},
  onSave:()=>{},onSaveShape:()=>{},onRefresh:()=>{}};
const render=(change:Partial<Parameters<typeof MockDynamicReviewView>[0]>={})=>renderToStaticMarkup(<MockDynamicReviewView {...base} {...change}/>);
describe('conditional dry-run review',()=>{
  it('requires explicit consent for the current displayed values',()=>{
    expect(render()).toContain('Oklahoma');
    expect(render()).toContain('<button type="button" disabled="">Save conditional-field review</button>');
    expect(render({checked:true})).toContain('<button type="button">Save conditional-field review</button>');
    expect(render()).toContain('dry-run only');
  });
  it('cannot approve while unavailable, blocked or another operation is active',()=>{
    expect(render({snapshot:null,error:'Refresh failed'})).not.toContain('Save conditional-field review');
    for(const change of [{busy:true},{disabled:true},{snapshot:{...snapshot,ready:false}}]) {
      expect(render({...change,checked:true})).toContain('<button type="button" disabled="">Save conditional-field review</button>');
    }
  });
  it('renders answer text without interpreting markup',()=>{
    const html=render({snapshot:{...snapshot,fields:[{question_id:'x',label:'Question',value:'<script>attack</script>'}]}});
    expect(html).not.toContain('<script>');expect(html).toContain('&lt;script&gt;');
  });
  it('shows saved review only for the displayed fingerprint and keeps execution separate',()=>{
    expect(render({snapshot:{...snapshot,latest_review:{fingerprint:snapshot.fingerprint}}})).toContain('Conditional review saved');
    expect(render({snapshot:{...snapshot,latest_review:{fingerprint:'old'}}})).not.toContain('Conditional review saved');
    expect(render()).not.toContain('Run dry-run');
  });
  it('shows only bounded value-free optional/repeat shape observations for manual review',()=>{
    const html=render({snapshot:{...snapshot,ready:false,fields:[],blockers:['MOCK_DYNAMIC_FIELDS_UNSUPPORTED'],
      observations:[
        {question_id:'work-history',kind:'REPEAT',group:'employment-history'},
        {question_id:'optional-note',kind:'OPTIONAL',group:'additional-details'},
      ]}});
    expect(html).toContain('Review these shapes manually');
    expect(html).toContain('Repeatable group');expect(html).toContain('employment-history');
    expect(html).toContain('Optional section');expect(html).toContain('additional-details');
    expect(html).not.toContain('Save conditional-field review');
    expect(html).not.toContain('Oklahoma');
  });
  it('intentionally hides the panel when no conditional controls were observed',()=>{
    expect(render()).toContain('Refresh conditional review');
    const html=render({snapshot:{...snapshot,ready:false,fields:[],observations:[],
      blockers:['NO_OBSERVED_CONDITIONAL_FIELDS'],shape_choice:null,latest_shape_review:null,latest_review:null}});
    expect(html).toBe('');
  });
  it('hides stale scope and malformed observation descriptors',()=>{
    const observation={question_id:'repeat-id',kind:'REPEAT',group:'group-id'};
    for(const change of [
      {profile_id:'profile-b'},
      {application_id:'application-b'},
      {observations:[{...observation,value:'answered-token'}]},
      {observations:[{...observation,kind:'UNKNOWN'}]},
    ]) {
      const html=render({snapshot:{...snapshot,observations:[observation],...change} as unknown as Snapshot});
      expect(html).toContain('does not match the selected application');
      expect(html).not.toContain('group-id');
      expect(html).not.toContain('answered-token');
    }
  });
});
