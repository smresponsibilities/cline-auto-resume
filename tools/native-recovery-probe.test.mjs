import {test} from 'node:test';
import assert from 'node:assert/strict';
import {mkdtempSync,rmSync,readFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {NativeCampaignStore} from './native-campaign.mjs';
import {inspectRecovery,reconnectReadOnly} from './native-recovery-probe.mjs';
test('pending recovery stays read-only even with observed assistant response',async()=>{
  const dir=mkdtempSync(join(tmpdir(),'native-recovery-'));
  const file=join(dir,'journal.sqlite');
  try{
    const store=new NativeCampaignStore(file);
    store.init({id:'night',sessionId:'s1',goal:'fixture',deadline:10000,cap:2,now:100});
    store.claim('night','owner',100);
    store.reserve({id:'night',owner:'owner',sessionId:'s1',goal:'fixture',operation:'op',prompt:'fixture prompt',expectedSends:0,now:200});
    store.close();
    const bytes=readFileSync(file);
    const messages=[{role:'user',content:'fixture prompt'},{role:'assistant',content:'done'}];
    const core={async get(){return {sessionId:'s1',status:'idle'};},async readMessages(){return messages;}};
    const args={file,campaign:'night',session:'s1',core,now:300};
    const report=await inspectRecovery(args);
    assert.equal(report.evidence,'assistant_reply_observed');
    assert.equal(report.rearmAllowed,false);
    assert.equal(report.sends,1);
    assert.equal(report.journalState,'pending');
    assert.deepEqual(readFileSync(file),bytes);
    messages.push({role:'user',content:'fixture prompt'});
    assert.equal((await inspectRecovery(args)).evidence,'duplicate_prompt');
    await assert.rejects(inspectRecovery({...args,session:'other'}));
  }finally{rmSync(dir,{recursive:true,force:true});}
});
test('bounded reconnect disposes failed reads, never invokes a send',async()=>{
  let connects=0,disposed=0;
  const delays=[];
  const result=await reconnectReadOnly({
    connect:async()=>{connects++;return {dispose:async()=>{disposed++;},send(){throw Error('forbidden');}};},
    inspect:async()=>{if(connects<3)throw Error('offline');return 'observed';},
    sleep:async ms=>delays.push(ms),random:()=>0.5
  });
  assert.equal(result,'observed');
  assert.equal(connects,3);
  assert.equal(disposed,3);
  assert.deepEqual(delays,[1000,2000]);
  await assert.rejects(reconnectReadOnly({connect:async()=>{throw Error('offline');},inspect:async()=>assert.fail(),sleep:async()=>{}}));
});
