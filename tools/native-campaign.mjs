// Experimental campaign state machine. No production send entry point.
// A crashed owner or pending operation is never silently reclaimed.
import { DatabaseSync } from 'node:sqlite';
import { createHash, randomUUID } from 'node:crypto';
const hash = value => createHash('sha256').update(value).digest('hex');
const requireText = (value, max=4096) => {
  if(typeof value!=='string' || !value.trim() || value.length>max) throw Error('invalid identity or goal');
  return value;
};
const safeTime = value => {
  if(!Number.isSafeInteger(value) || value<0) throw Error('invalid clock');
  return value;
};
export class NativeCampaignStore {
  constructor(file) {
    this.db=new DatabaseSync(file);
    this.db.exec(`PRAGMA busy_timeout=3000;
      PRAGMA foreign_keys=ON;
      CREATE TABLE IF NOT EXISTS campaigns(
        id TEXT PRIMARY KEY, session_hash TEXT NOT NULL UNIQUE, goal_hash TEXT NOT NULL,
        deadline INTEGER NOT NULL, cap INTEGER NOT NULL, sends INTEGER NOT NULL DEFAULT 0,
        owner TEXT, pending TEXT, stopped INTEGER NOT NULL DEFAULT 0, last_time INTEGER NOT NULL);
      CREATE TABLE IF NOT EXISTS operations(
        id TEXT PRIMARY KEY, campaign TEXT NOT NULL REFERENCES campaigns(id),
        prompt_hash TEXT NOT NULL, state TEXT NOT NULL, reserved_at INTEGER NOT NULL,
        completed_at INTEGER);`);
  }
  transaction(fn) {
    this.db.exec('BEGIN IMMEDIATE');
    try { const result=fn(); this.db.exec('COMMIT'); return result; }
    catch(error){this.db.exec('ROLLBACK');throw error;}
  }
  row(id) {
    const r=this.db.prepare('SELECT * FROM campaigns WHERE id=?').get(hash(requireText(id,128)));
    if(!r) throw Error('campaign not initialized');
    return r;
  }
  inspect(id) {return this.row(id);}
  init({id,sessionId,goal,deadline,cap,now}) {
    const key=hash(requireText(id,128)), session=hash(requireText(sessionId,200)), goalHash=hash(requireText(goal));
    safeTime(now);safeTime(deadline);
    if(deadline<=now || !Number.isSafeInteger(cap) || cap<1 || cap>10000) throw Error('invalid campaign limits');
    return this.transaction(()=>{
      this.db.prepare('INSERT OR IGNORE INTO campaigns(id,session_hash,goal_hash,deadline,cap,last_time) VALUES(?,?,?,?,?,?)').run(key,session,goalHash,deadline,cap,now);
      const r=this.row(id);
      if(r.session_hash!==session || r.goal_hash!==goalHash || r.deadline!==deadline || r.cap!==cap) throw Error('campaign identity or original limits changed');
      return r;
    });
  }
  check(r,owner,now) {
    safeTime(now);
    if(r.owner!==owner || !owner || r.pending || r.stopped || now<r.last_time || now>=r.deadline || r.sends>=r.cap) throw Error('campaign blocked');
  }
  claim(id,owner,now) {
    requireText(owner,128);safeTime(now);
    return this.transaction(()=>{
      const r=this.row(id);
      if(r.owner!==null) throw Error('campaign already owned; manual review required after crash');
      if(r.pending || r.stopped || now<r.last_time || now>=r.deadline || r.sends>=r.cap) throw Error('campaign blocked');
      this.db.prepare('UPDATE campaigns SET owner=?,last_time=? WHERE id=?').run(owner,now,r.id);
    });
  }
  reserve({id,owner,sessionId,goal,operation,prompt,expectedSends,now}) {
    requireText(operation,128);requireText(prompt,8192);
    return this.transaction(()=>{
      const r=this.row(id);this.check(r,owner,now);
      if(!Number.isSafeInteger(expectedSends) || r.sends!==expectedSends)throw Error('preflight generation changed');
      if(r.session_hash!==hash(requireText(sessionId,200)) || r.goal_hash!==hash(requireText(goal))) throw Error('campaign identity changed');
      this.db.prepare("INSERT INTO operations(id,campaign,prompt_hash,state,reserved_at) VALUES(?,?,?,'pending',?)").run(operation,r.id,hash(prompt),now);
      this.db.prepare('UPDATE campaigns SET pending=?,sends=sends+1,last_time=? WHERE id=?').run(operation,now,r.id);
    });
  }
  assertDispatchable(id,owner,operation,now) {
    const r=this.row(id);safeTime(now);
    if(r.owner!==owner || r.pending!==operation || r.stopped || now<r.last_time || now>=r.deadline) throw Error('dispatch blocked');
  }
  complete(id,owner,operation,now) {
    return this.transaction(()=>{
      const r=this.row(id);safeTime(now);
      if(r.owner!==owner || r.pending!==operation || now<r.last_time) throw Error('stale acknowledgement');
      const changed=this.db.prepare("UPDATE operations SET state='completed',completed_at=? WHERE id=? AND campaign=? AND state='pending'").run(now,operation,r.id);
      if(changed.changes!==1) throw Error('operation mismatch');
      this.db.prepare('UPDATE campaigns SET pending=NULL,last_time=? WHERE id=?').run(now,r.id);
    });
  }
  stop(id) {
    return this.transaction(()=>{const r=this.row(id);this.db.prepare('UPDATE campaigns SET stopped=1 WHERE id=?').run(r.id);});
  }
  release(id,owner) {
    return this.transaction(()=>{
      const r=this.row(id);
      if(r.owner!==owner || r.pending) throw Error('owner or pending operation blocks release');
      this.db.prepare('UPDATE campaigns SET owner=NULL WHERE id=?').run(r.id);
    });
  }
  operation(id) {return this.db.prepare('SELECT * FROM operations WHERE id=?').get(id);}
  close(){this.db.close();}
}

// Upstream SessionRecord uses top-level sessionId/status. Manifest is a
// separate snake_case artifact. Only idle is accepted, not terminal states.
export function createReadOnlyHubTransport(core) {
  return Object.freeze({
    kind:'hub-read-only',
    async get(sessionId){return core.get(sessionId);},
    async readMessages(sessionId){return core.readMessages(sessionId);},
    subscribe(sessionId,listener){return core.subscribe(event=>{if(event?.payload?.sessionId===sessionId)listener(event);},{sessionId});}
  });
}
const idle = (record,session) => record?.sessionId===session && record.status==='idle';
const userText = message => {
  if(message?.role!=='user') return null;
  if(typeof message.content==='string')return message.content;
  if(Array.isArray(message.content) && message.content.every(x=>x?.type==='text' && typeof x.text==='string'))return message.content.map(x=>x.text).join('');
  return null;
};
const fingerprint = message => hash(JSON.stringify(message));
export async function inspectCampaignEvidence({transport,sessionId,store,id}) {
  const row=store.inspect(id);
  if(row.session_hash!==hash(requireText(sessionId,200)))throw Error('session mismatch');
  if(!row.pending)return {state:row.stopped?'stopped':'no_pending'};
  const op=store.operation(row.pending);
  if(!op || op.state!=='pending')throw Error('journal mismatch');
  const first=await transport.get(sessionId);
  const messages=await transport.readMessages(sessionId);
  const last=await transport.get(sessionId);
  if(first?.sessionId!==sessionId || last?.sessionId!==sessionId || !Array.isArray(messages))throw Error('history unavailable');
  const matches=messages.filter(message=>{const text=userText(message);return text!==null && hash(text)===op.prompt_hash;}).length;
  return {state:'pending',matches,idle:idle(first,sessionId)&&idle(last,sessionId)};
}

// Test-only controller boundary. The live Hub adapter deliberately has no send
// method; a real SDK compatibility canary and exclusive session control remain gates.
export async function runFixtureTurn({transport,store,id,owner,sessionId,goal,clock=Date.now,inject=()=>{}}) {
  if(transport.kind!=='fixture' || typeof transport.send!=='function')throw Error('production native sending disabled');
  const initial=store.inspect(id);
  store.check(initial,owner,clock());
  if(initial.session_hash!==hash(requireText(sessionId,200)) || initial.goal_hash!==hash(requireText(goal)))throw Error('campaign identity changed');
  const operation=randomUUID();
  const prompt='Work toward this goal: '+requireText(goal)+'\nContinue the task. Operation: '+operation;
  let interference=false,dispatching=false;
  const unsubscribe=transport.subscribe(sessionId,event=>{
    if(event?.payload?.sessionId!==sessionId)return;
    if(!dispatching && (event.type==='pending_prompt_submitted' || event.type==='ended' || (event.type==='pending_prompts' && event.payload.prompts?.length) || (event.type==='status' && event.payload.status!=='idle')))interference=true;
  });
  try {
    if(!idle(await transport.get(sessionId),sessionId))throw Error('session not idle');
    const before=await transport.readMessages(sessionId);
    if(!Array.isArray(before))throw Error('history unavailable');
    const prefix=before.map(fingerprint);
    if(!idle(await transport.get(sessionId),sessionId) || interference)throw Error('session changed');
    inject('before_reserve');
    store.reserve({id,owner,sessionId,goal,operation,prompt,expectedSends:initial.sends,now:clock()});
    inject('after_reserve');
    if(interference)throw Error('session changed after reserve');
    store.assertDispatchable(id,owner,operation,clock());
    dispatching=true;
    const result=await transport.send({sessionId,prompt});
    inject('after_send');
    const after=await transport.readMessages(sessionId);
    if(!Array.isArray(after) || after.length<=prefix.length || !prefix.every((value,i)=>value===fingerprint(after[i])))throw Error('history changed');
    if(after.filter(m=>userText(m)===prompt).length!==1 || after.slice(prefix.length).filter(m=>userText(m)===prompt).length!==1 || result?.finishReason!=='completed' || !idle(await transport.get(sessionId),sessionId))throw Error('outcome uncertain');
    inject('before_ack');
    store.complete(id,owner,operation,clock());
    inject('after_ack');
    return {operation,state:'completed'};
  } finally {if(typeof unsubscribe==='function')unsubscribe();}
}
