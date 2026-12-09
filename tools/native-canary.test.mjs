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

import { NativeCampaignStore, createReadOnlyHubTransport, inspectCampaignEvidence, runFixtureTurn } from './native-campaign.mjs';

function campaignFixture(options={}) {
 const messages=[{role:'assistant',content:'initial'}];
 let writes=0, listener;
 return {get writes(){return writes;},transport:{
  kind:'fixture',
  async get(sessionId){return {sessionId:options.wrong?'other':sessionId,status:options.busy?'running':'idle'};},
  async readMessages(){return messages.map(m=>({...m}));},
  subscribe(sessionId,fn){listener=fn;return ()=>{};},
  async send({sessionId,prompt}){
   writes++;
   if(options.disconnect)throw Error('disconnect');
   if(options.rewrite)messages[0].content='rewritten';
   messages.push({role:'user',content:prompt},{role:'assistant',content:'done'});
   if(options.duplicate)messages.push({role:'user',content:prompt});
   listener({type:'ended',payload:{sessionId}});
   return {finishReason:'completed',text:'done'};
  }
 }};
}
const campaign={id:'night',sessionId:'session-1',goal:'fixture goal',deadline:10000,cap:2,now:100};
function prepare(store) {store.init(campaign);store.claim(campaign.id,'owner-1',100);}
function turnArgs(store,transport,extra={}) {return {store,transport,id:campaign.id,owner:'owner-1',sessionId:campaign.sessionId,goal:campaign.goal,clock:()=>200,...extra};}

test('campaign locks session and owner, original goal and limits',()=>{
 const store=new NativeCampaignStore(':memory:');
 try {
  prepare(store);
  assert.throws(()=>store.claim('night','owner-2',101));
  assert.throws(()=>store.init({...campaign,goal:'changed'}));
  assert.throws(()=>store.init({...campaign,deadline:20000}));
  assert.throws(()=>store.init({...campaign,id:'different'}));
  assert.throws(()=>store.release('night','owner-2'));
  store.release('night','owner-1');
  store.claim('night','owner-2',102);
  assert.equal(store.inspect('night').sends,0);
 }finally{store.close();}
});
test('campaign completion consumes durable count and enforces cap',async()=>{
 const store=new NativeCampaignStore(':memory:');const f=campaignFixture();
 try{
  prepare(store);
  const args=turnArgs(store,f.transport);
  const first=await runFixtureTurn(args);
  assert.equal(store.operation(first.operation).state,'completed');
  await runFixtureTurn(args);
  await assert.rejects(runFixtureTurn(args));
  assert.equal(store.inspect('night').sends,2);
  assert.equal(f.writes,2);
 }finally{store.close();}
});
for(const boundary of ['before_reserve','after_reserve','after_send','before_ack','after_ack']){
 test('campaign crash boundary '+boundary,async()=>{
  const dir=mkdtempSync(join(tmpdir(),'native-campaign-'));const file=join(dir,'journal.sqlite');
  let store=new NativeCampaignStore(file);const f=campaignFixture();
  try{
   prepare(store);
   await assert.rejects(runFixtureTurn(turnArgs(store,f.transport,{inject(stage){if(stage===boundary)throw Error('injected crash');}})));
   store.close();store=new NativeCampaignStore(file);
   const row=store.inspect('night');
   assert.equal(row.sends,boundary==='before_reserve'?0:1);
   assert.equal(!!row.pending,['after_reserve','after_send','before_ack'].includes(boundary));
   assert.throws(()=>store.claim('night','owner-2',201));
   const writes=f.writes;
   if(row.pending){
    const evidence=await inspectCampaignEvidence({transport:f.transport,sessionId:campaign.sessionId,store,id:'night'});
    assert.equal(evidence.matches,boundary==='after_reserve'?0:1);
    assert.throws(()=>store.release('night','owner-1'));
    await assert.rejects(runFixtureTurn(turnArgs(store,f.transport)));
    assert.equal(f.writes,writes);
    assert.equal(store.inspect('night').pending,row.pending);
   }
  }finally{store.close();rmSync(dir,{recursive:true,force:true});}
 });
}
test('wrong session or busy before reservation never writes',async()=>{
 const store=new NativeCampaignStore(':memory:');
 try{prepare(store);for(const options of [{wrong:true},{busy:true}]){
  const f=campaignFixture(options);await assert.rejects(runFixtureTurn(turnArgs(store,f.transport)));assert.equal(f.writes,0);
 }assert.equal(store.inspect('night').sends,0);}finally{store.close();}
});
test('disconnect, history rewrite and duplicate remain ambiguous',async()=>{
 for(const options of [{disconnect:true},{rewrite:true},{duplicate:true}]){
  const store=new NativeCampaignStore(':memory:');const f=campaignFixture(options);
  try{prepare(store);await assert.rejects(runFixtureTurn(turnArgs(store,f.transport)));assert.ok(store.inspect('night').pending);assert.equal(f.writes,1);}finally{store.close();}
 }
});
test('durable operator stop and clock/deadline block new sends',async()=>{
 const store=new NativeCampaignStore(':memory:');const f=campaignFixture();
 try{prepare(store);
 await assert.rejects(runFixtureTurn(turnArgs(store,f.transport,{clock:()=>99})));
 await assert.rejects(runFixtureTurn(turnArgs(store,f.transport,{clock:()=>10000})));
 store.stop('night');
 await assert.rejects(runFixtureTurn(turnArgs(store,f.transport)));
 assert.equal(f.writes,0);
 }finally{store.close();}
});
test('stop after reservation prevents dispatch and preserves intent',async()=>{
 const store=new NativeCampaignStore(':memory:');const f=campaignFixture();
 try{prepare(store);
 await assert.rejects(runFixtureTurn(turnArgs(store,f.transport,{inject(stage){if(stage==='after_reserve')store.stop('night');}})));
 assert.equal(f.writes,0);assert.ok(store.inspect('night').pending);
 }finally{store.close();}
});
test('Hub adapter is read-only and cannot enter fixture controller',async()=>{
 const store=new NativeCampaignStore(':memory:');
 try{prepare(store);const adapter=createReadOnlyHubTransport({send(){throw Error('must not call');}});
 assert.equal(adapter.send,undefined);
 await assert.rejects(runFixtureTurn(turnArgs(store,adapter)));
 assert.equal(store.inspect('night').sends,0);
 }finally{store.close();}
});

import { spawnSync } from 'node:child_process';
test('native campaign refuses a stale preflight even after another turn completes',async()=>{
 const store=new NativeCampaignStore(':memory:');const f=campaignFixture();
 try{
  prepare(store);
  let resumeRead,readEntered;
  const entered=new Promise(resolve=>{readEntered=resolve;});
  const paused=new Promise(resolve=>{resumeRead=resolve;});
  const delayed={...f.transport, async readMessages(){const before=await f.transport.readMessages();readEntered();await paused;return before;}};
  const stale=runFixtureTurn(turnArgs(store,delayed));
  await entered;
  await runFixtureTurn(turnArgs(store,f.transport));
  resumeRead();
  await assert.rejects(stale,/preflight generation changed/);
  assert.equal(f.writes,1);
  assert.equal(store.inspect('night').pending,null);
 }finally{store.close();}
});
test('real subprocess exit after durable reservation leaves owner and intent blocked',()=>{
 const dir=mkdtempSync(join(tmpdir(),'native-real-exit-'));const file=join(dir,'journal.sqlite');
 try{
  const script=`import {NativeCampaignStore} from ${JSON.stringify(new URL('./native-campaign.mjs',import.meta.url).href)};
  const store=new NativeCampaignStore(process.argv[1]);
  store.init({id:'night',sessionId:'session-1',goal:'fixture goal',deadline:10000,cap:2,now:100});
  store.claim('night','owner-1',100);
  store.reserve({id:'night',owner:'owner-1',sessionId:'session-1',goal:'fixture goal',operation:'crash-op',prompt:'synthetic',expectedSends:0,now:200});
  process.exit(71);`;
  const child=spawnSync(process.execPath,['--input-type=module','-e',script,file],{encoding:'utf8',timeout:15000});
  assert.equal(child.status,71,child.stderr);
  const store=new NativeCampaignStore(file);
  try{assert.equal(store.inspect('night').pending,'crash-op');assert.equal(store.inspect('night').sends,1);assert.throws(()=>store.claim('night','new-owner',201));}
  finally{store.close();}
 }finally{rmSync(dir,{recursive:true,force:true});}
});

test('disposable canary rejects terminal or alias-only SessionRecords',async()=>{
 const j=new NativeJournal(':memory:');
 try{
  for(const record of [{id:'test',status:'idle'},{sessionId:'test',status:'completed'},{sessionId:'test',status:'pending'}]){
   let writes=0;
   const core={subscribe(){return ()=>{};},async get(){return record;},async readMessages(){return [];},async send(){writes++;}};
   await assert.rejects(sendDisposableCanary({core,sessionId:'test',journal:j,enabled:true}));
   assert.equal(writes,0);assert.equal(j.inspect('test'),undefined);
  }
 }finally{j.close();}
});
test('queued prompt event during preflight blocks disposable dispatch',async()=>{
 const j=new NativeJournal(':memory:');let listener,writes=0;
 try{
  const core={subscribe(fn){listener=fn;return ()=>{};},async get(){return {sessionId:'test',status:'idle'};},async readMessages(){listener({type:'pending_prompts',payload:{sessionId:'test',prompts:[{id:'other'}]}});return [];},async send(){writes++;}};
  await assert.rejects(sendDisposableCanary({core,sessionId:'test',journal:j,enabled:true}));
  assert.equal(writes,0);assert.equal(j.inspect('test'),undefined);
 }finally{j.close();}
});

import { recoverReadOnly } from './native-recovery.mjs';
test('read-only recovery reconnects after transient failure, reconciles pending, and never sends',async()=>{
 const store=new NativeCampaignStore(':memory:');let connects=0,disposals=0,writes=0;
 try{
  prepare(store);store.reserve({id:'night',owner:'owner-1',sessionId:'session-1',goal:'fixture goal',operation:'op-recovery',prompt:'synthetic',expectedSends:0,now:200});
  const connect=async()=>{
   const n=++connects;
   return {async get(sessionId){if(n===1)throw Object.assign(Error('transport'),{code:'ECONNRESET'});return {sessionId,status:'idle'};},
    async readMessages(){return [{role:'user',content:'synthetic'}];},
    async dispose(){disposals++;},async send(){writes++;}};
  };
  const result=await recoverReadOnly({connect,store,id:'night',sessionId:'session-1',sleep:async()=>{},random:()=>0.5});
  assert.equal(result.state,'pending_review');assert.equal(result.attempts,2);
  assert.equal(result.evidence.matches,1);assert.equal(store.inspect('night').pending,'op-recovery');
  assert.equal(connects,2);assert.equal(disposals,2);assert.equal(writes,0);
 }finally{store.close();}
});
test('native recovery refuses wrong identity, auth failure and unconfirmed disposal',async()=>{
 const store=new NativeCampaignStore(':memory:');let connects=0;
 try{
  prepare(store);
  const args={store,id:'night',sessionId:'session-1',sleep:async()=>{}};
  await assert.rejects(recoverReadOnly({...args,sessionId:'wrong',connect:async()=>{connects++;}}),/session_mismatch/);
  assert.equal(connects,0);
  await assert.rejects(recoverReadOnly({...args,connect:async()=>{connects++;throw Object.assign(Error('auth'),{code:'UNAUTHORIZED'});}}),/auth/);
  assert.equal(connects,1);
  await assert.rejects(recoverReadOnly({...args,connect:async()=>{connects++;return {async get(){throw Object.assign(Error('network'),{code:'ECONNRESET'});},async readMessages(){return [];},async dispose(){throw Error('not closed');}};}}),/disposal_unconfirmed/);
  assert.equal(connects,2);
 }finally{store.close();}
});
test('native recovery stops after connection timeout and operator cancellation',async()=>{
 const store=new NativeCampaignStore(':memory:');let connects=0;
 try{
  prepare(store);
  await assert.rejects(recoverReadOnly({store,id:'night',sessionId:'session-1',timeoutMs:20,totalMs:200,connect:()=>{connects++;return new Promise(()=>{});}}),/connection_unconfirmed/);
  assert.equal(connects,1);
  const controller=new AbortController();controller.abort();
  await assert.rejects(recoverReadOnly({store,id:'night',sessionId:'session-1',signal:controller.signal,connect:async()=>{connects++;}}),/operator_stop/);
  assert.equal(connects,1);
 }finally{store.close();}
});
test('read-only recovery detects campaign mutation while connected',async()=>{
 const store=new NativeCampaignStore(':memory:');let disposals=0;
 try{
  prepare(store);
  const connect=async()=>({async get(sessionId){store.stop('night');return {sessionId,status:'idle'};},async readMessages(){return [];},async dispose(){disposals++;}});
  await assert.rejects(recoverReadOnly({store,id:'night',sessionId:'session-1',connect}),/operator_stop/);
  assert.equal(disposals,1);
 }finally{store.close();}
});
