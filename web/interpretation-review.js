/* Review logic and timeline layout for the interpretation layer (sequences / audience_curve).
   Shared by web/interpretation.html and Node contract tests. Mirrors dossier_v3.add_review and
   interpretation_model.review_guard: a reading cannot be PASS before the facts it rests on. */
(function(root){
'use strict';
const copy=x=>JSON.parse(JSON.stringify(x));
const fields={sequences:'sequence_id',audience_curve:'curve_point_id'};
const STATUSES=['PASS','INCORRECT','NEED_EVIDENCE','DISPUTED'];
const POSITIONS=['opening','development','turning_point','climax','resolution','coda'];
const FUNCTIONS=['establish','conflict','escalation','reveal','reversal','reaction','transition','resolution','emotional_beat'];
const EMOTION_TYPES=['curiosity','humor','warmth','romance','tension','anxiety','sadness','conflict','hope','release','inspiration','aftertaste'];
const RHYTHM_ROLES=['setup','rise','drop','pressure','release','cooldown','suspense','peak','low','aftertaste'];
const IMPORTANCE=['normal','key','peak','low'];
const EDITABLE={
 sequences:['title','summary','position','function','function_note','information_control','rhythm','notes'],
 audience_curve:['title','description','intensity','valence','emotion_type','rhythm_role','importance','notes']};
const NUMERIC={intensity:[0,100],valence:[-100,100]};
const ENUMS={position:POSITIONS,function:FUNCTIONS,emotion_type:EMOTION_TYPES,rhythm_role:RHYTHM_ROLES,importance:IMPORTANCE};
const status=o=>(o&&o.review_status)||'UNREVIEWED';
const index=(data,col,field)=>new Map((data[col]||[]).filter(x=>x&&typeof x[field]==='string').map(x=>[x[field],x]));

function dependencyProblems(data,row,collection){
 const events=index(data,'events','event_id'),eventIds=row.event_ids||[],sequenceIds=row.sequence_ids||[],out=[];
 if(collection==='sequences'&&!eventIds.length)out.push('PASS 需要至少一个 event_ids：解读必须锚定到事实');
 if(collection==='audience_curve'&&!eventIds.length&&!sequenceIds.length)out.push('PASS 需要 event_ids 或 sequence_ids 作为锚点');
 for(const id of eventIds){const e=events.get(id);if(e&&status(e)!=='PASS')out.push(`引用的事件 ${id} 尚未 PASS`)}
 if(collection==='audience_curve'){const seqs=index(data,'sequences','sequence_id');for(const id of sequenceIds){const s=seqs.get(id);if(s&&status(s)!=='PASS')out.push(`引用的段落 ${id} 尚未 PASS`)}}
 return out}

function snapshot(data,obj,collection){
 const eventIds=new Set(obj.event_ids||[]),seqIds=new Set(obj.sequence_ids||[]),events=(data.events||[]).filter(e=>eventIds.has(e.event_id));
 const evids=new Set([...(obj.evidence_ids||[]),...events.flatMap(e=>e.evidence_ids||[])]);
 const sequences=collection==='audience_curve'?(data.sequences||[]).filter(s=>seqIds.has(s.sequence_id)):[];
 const lines=new Set(obj.storyline_ids||[]);
 return copy({episode:data.episode??null,object:obj,events,sequences,
  storylines:(data.storylines||[]).filter(s=>lines.has(s.storyline_id)),evidence:(data.evidence||[]).filter(e=>evids.has(e.evidence_id))})}

function checkPatch(collection,patch){
 for(const [key,value] of Object.entries(patch)){
  if(!EDITABLE[collection].includes(key))throw Error(`不允许修改字段 ${key}`);
  if(NUMERIC[key]){if(typeof value!=='number'||!Number.isFinite(value)||value<NUMERIC[key][0]||value>NUMERIC[key][1])throw Error(`${key} 必须在 ${NUMERIC[key][0]} 到 ${NUMERIC[key][1]}`)}
  else if(ENUMS[key]){if(value!==null&&!ENUMS[key].includes(value))throw Error(`${key} 取值无效`)}
  else if(key==='title'&&!String(value).trim())throw Error('title 不能为空')
  else if(typeof value!=='string')throw Error(`${key} 必须是字符串`)}}

/* Returns a modified copy; throws on anything add_review/review_guard would refuse. */
function review(data,collection,id,newStatus,reason,reviewer,sourceChecked,patch){
 patch=patch||{};
 if(!fields[collection]||!STATUSES.includes(newStatus))throw Error('审核对象或状态无效');
 if(!String(reason||'').trim())throw Error('审核理由不能为空');
 const out=copy(data),obj=(out[collection]||[]).find(o=>o[fields[collection]]===id);
 if(!obj)throw Error('对象不存在');
 checkPatch(collection,patch);
 if(newStatus==='PASS'){
  if(!String(reviewer||'').trim())throw Error('解读层对象 PASS 必须填写审核者');
  if(!sourceChecked)throw Error('PASS 必须确认已回看连续原片和所引用的事件');
  const problems=dependencyProblems(out,{...obj,...patch},collection);
  if(problems.length)throw Error('解读层对象不能先于其依赖的事实通过：'+problems.join('；'))}
 const old=copy(obj);Object.assign(obj,copy(patch));
 if(Object.keys(patch).length)obj.source='manual';
 obj.review_status=newStatus;out.review_history=out.review_history||[];
 out.review_history.push({review_id:'REV_'+(globalThis.crypto?.randomUUID?.()||String(Date.now())+Math.random()).replaceAll('-','').slice(0,12),
  object_id:id,collection,status:newStatus,old_value:old,new_value:copy(obj),reason:reason.trim(),evidence_ids:obj.evidence_ids||[],
  reviewer:String(reviewer||'').trim(),timestamp:new Date().toISOString().slice(0,19)+'+00:00',
  version:out.review_history.filter(r=>r.object_id===id).length+1,source_checked:!!sourceChecked});
 return out}

/* Pure layout helpers so drawing can be tested without a browser. */
function curveLayout(points,duration,width,height,pad){
 pad=pad??12;if(!(duration>0))return {path:'',dots:[]};
 const sorted=(points||[]).filter(p=>Number.isFinite(p.time_sec)&&Number.isFinite(p.intensity)).slice().sort((a,b)=>a.time_sec-b.time_sec);
 const dots=sorted.map(p=>({id:p.curve_point_id,x:+(pad+Math.min(1,Math.max(0,p.time_sec/duration))*(width-2*pad)).toFixed(2),
  y:+(pad+(1-Math.min(100,Math.max(0,p.intensity))/100)*(height-2*pad)).toFixed(2),importance:p.importance||'normal',status:status(p)}));
 return {path:dots.map((d,i)=>(i?'L':'M')+d.x+' '+d.y).join(' '),dots}}
function sequenceLayout(sequences,duration,width,pad){
 pad=pad??12;if(!(duration>0))return [];
 return (sequences||[]).filter(s=>Number.isFinite(s.start_sec)&&Number.isFinite(s.end_sec)&&s.end_sec>s.start_sec).slice().sort((a,b)=>a.start_sec-b.start_sec).map(s=>{
  const x=pad+Math.min(1,Math.max(0,s.start_sec/duration))*(width-2*pad),x2=pad+Math.min(1,Math.max(0,s.end_sec/duration))*(width-2*pad);
  return {id:s.sequence_id,x:+x.toFixed(2),w:+Math.max(2,x2-x).toFixed(2),status:status(s),title:s.title||''}})}

const api={fields,STATUSES,EDITABLE,ENUMS,POSITIONS,FUNCTIONS,EMOTION_TYPES,RHYTHM_ROLES,IMPORTANCE,dependencyProblems,snapshot,review,curveLayout,sequenceLayout};
if(typeof module!=='undefined')module.exports=api;else root.InterpretationReview=api;
})(globalThis);
