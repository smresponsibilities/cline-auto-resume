import test from 'node:test';
import assert from 'node:assert/strict';
import { NativeJournal,sendDisposableCanary,inspectNativeEvidence,hash } from './native-canary.mjs';
import { mkdtempSync,rmSync } from 'node:fs';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
const fixture=(options={})=>{
  const messages=[];let calls=0,listener;
  return {get calls(){return calls;},core:{
    subscribe(fn){listener=fn;return ()=>{};},
    async get(id){return {sessionId:options.wrong?'other':id,status:options.busy?'running':'idle'};},
    async readMessages(){return [...messages];},
    async send({sessionId,prompt}){calls++;listener({type:'ended',payload:{sessionId:'unrelated'}});if(options.fail)throw Error('disconnect');if(!options.noEvidence)messages.push({role:'user',content:prompt});listener({type:'ended',payload:{sessionId}});return {finishReason:'completed',text:'CANARY_OK'};}
  }};
};
test('native canary pins session, ignores unrelated events and never resends',async()=>{
 const j=new NativeJournal(':memory:');try{
 const f=fixture();const args={core:f.core,sessionId:'test',journal:j,enabled:true};
 assert.deepEqual(await sendDisposableCanary(args),{completed:true,events:1});
 assert.equal(j.inspect('test').state,'completed');
 await assert.rejects(sendDisposableCanary(args));assert.equal(f.calls,1);
 }finally{j.close();}
});
test('unknown identity, busy and disabled are pre-write failures',async()=>{
 const j=new NativeJournal(':memory:');try{
 for(const o of [{wrong:true},{busy:true},{}]){
 const f=fixture(o);await assert.rejects(sendDisposableCanary({core:f.core,sessionId:'test',journal:j,enabled:!!(o.wrong||o.busy)}));assert.equal(f.calls,0);
 }assert.equal(j.inspect('test'),undefined);
 }finally{j.close();}
});
test('disconnect persists pending across restart and prevents second send',async()=>{
 const dir=mkdtempSync(join(tmpdir(),'native-canary-'));const file=join(dir,'test.sqlite');
 try{let j=new NativeJournal(file);const f=fixture({fail:true});
 await assert.rejects(sendDisposableCanary({core:f.core,sessionId:'test',journal:j,enabled:true}));j.close();
 j=new NativeJournal(file);try{assert.equal(j.inspect('test').state,'pending');await assert.rejects(sendDisposableCanary({core:f.core,sessionId:'test',journal:j,enabled:true}));assert.equal(f.calls,1);}finally{j.close();}
 }finally{rmSync(dir,{recursive:true,force:true});}
});
test('completed SDK result without persisted user evidence stays pending',async()=>{
 const j=new NativeJournal(':memory:');try{const f=fixture({noEvidence:true});await assert.rejects(sendDisposableCanary({core:f.core,sessionId:'test',journal:j,enabled:true}));assert.equal(j.inspect('test').state,'pending');}finally{j.close();}
});

test('read-only evidence audit does not replay or clear a pending send',async()=>{
 const j=new NativeJournal(':memory:');
 try {
  const prompt='synthetic operation';
  j.reserve('test','op',prompt);
  let writes=0;
  const core={async get(id){return {sessionId:id,status:'idle'};},async readMessages(){return [{role:'user',content:prompt},{role:'assistant',content:'CANARY_OK'}];},async send(){writes++;}};
  assert.deepEqual(await inspectNativeEvidence({core,sessionId:'test',journal:j}),{state:'pending',evidence:'reply_observed',sessionIdle:true});
  assert.equal(j.inspect('test').state,'pending');
  assert.equal(writes,0);
 }finally{j.close();}
});
test('audit rejects duplicate prompts, active sessions and wrong identity as completion evidence',async()=>{
 const j=new NativeJournal(':memory:');
 try{
  const prompt='synthetic operation';
  j.reserve('test','op',prompt);
  let status='idle',id='test';
  let messages=[{role:'user',content:prompt},{role:'user',content:prompt},{role:'assistant',content:'CANARY_OK'}];
  const core={async get(){return {sessionId:id,status};},async readMessages(){return messages;}};
  const audit=()=>inspectNativeEvidence({core,sessionId:'test',journal:j});
  assert.equal((await audit()).evidence,'duplicate_prompt');
  messages=[{role:'user',content:prompt},{role:'assistant',content:'CANARY_OK'}];status='running';
  assert.equal((await audit()).evidence,'prompt_observed');
  status='idle';messages.push({role:'user',content:'unrelated'});
  assert.equal((await audit()).evidence,'prompt_observed');
  id='wrong';await assert.rejects(audit());
  assert.equal(j.inspect('test').state,'pending');
 }finally{j.close();}
});
test('journal read-only mode refuses writes',()=>{
 const dir=mkdtempSync(join(tmpdir(),'native-evidence-'));const file=join(dir,'test.sqlite');
 try{
  let j=new NativeJournal(file);j.reserve('test','op','synthetic');j.close();
  j=new NativeJournal(file,{readOnly:true});
  try{assert.equal(j.evidence('test').prompt_hash,hash('synthetic'));assert.throws(()=>j.complete('test','op'));}finally{j.close();}
 }finally{rmSync(dir,{recursive:true,force:true});}
});
