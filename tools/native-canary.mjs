// Experimental native transport: a single explicit disposable-session canary.
// No UI typing, automatic approval, session creation, or retry on uncertainty.
import { createHash, randomUUID } from 'node:crypto';
import { DatabaseSync } from 'node:sqlite';
export const hash = value => createHash('sha256').update(value).digest('hex');
const sessionIdentity = record => record?.sessionId ?? record?.id ?? record?.manifest?.sessionId;
const idle = record => ['idle','completed'].includes(record?.status ?? record?.manifest?.status);
function userText(message) {
  if (message?.role !== 'user') return '';
  if (typeof message.content === 'string') return message.content;
  if (Array.isArray(message.content)) return message.content.filter(x => x?.type === 'text' && typeof x.text === 'string').map(x => x.text).join('');
  return '';
}
export class NativeJournal {
  constructor(file, {readOnly=false}={}) {
    this.db = new DatabaseSync(file,{readOnly});
    this.db.exec('PRAGMA busy_timeout=3000');
    if(!readOnly) this.db.exec('CREATE TABLE IF NOT EXISTS native_attempt(session_hash TEXT PRIMARY KEY, operation_id TEXT NOT NULL, prompt_hash TEXT NOT NULL, state TEXT NOT NULL, at INTEGER NOT NULL)');
  }
  reserve(session, operation, prompt) {
    // One canary per session, even after process crash; a fresh ID must not replay a prior send.
    this.db.prepare('INSERT INTO native_attempt VALUES(?,?,?,?,?)').run(hash(session),operation,hash(prompt),'pending',Date.now());
  }
  complete(session, operation) {
    const result = this.db.prepare("UPDATE native_attempt SET state='completed' WHERE session_hash=? AND operation_id=? AND state='pending'").run(hash(session),operation);
    if (result.changes !== 1) throw new Error('journal state mismatch');
  }
  inspect(session) {
    return this.db.prepare('SELECT state, operation_id FROM native_attempt WHERE session_hash=?').get(hash(session));
  }
  evidence(session) {
    return this.db.prepare('SELECT state, operation_id, prompt_hash FROM native_attempt WHERE session_hash=?').get(hash(session));
  }
  close() { this.db.close(); }
}
export async function sendDisposableCanary({core,sessionId,journal,enabled=false,now=Date.now,onMetric=()=>{}}) {
  if (!enabled || !/^[A-Za-z0-9_-]{1,200}$/.test(sessionId)) throw new Error('explicit disposable canary required');
  const operation = randomUUID();
  const prompt = 'Disposable transport test only. Do not use tools or modify files. Reply exactly CANARY_OK. Operation: '+operation;
  let events=0, unexpectedActivity=false, sending=false;
  const unsubscribe = core.subscribe(event => {
    if(event?.payload?.sessionId !== sessionId) return;
    events++;
    // Activity before the send is not proof of idleness.
    if(!sending && event.type==='status' && !['idle','completed'].includes(event.payload.status)) unexpectedActivity=true;
  },{sessionId});
  const start=now();
  try {
    const first=await core.get(sessionId);
    if(sessionIdentity(first)!==sessionId || !idle(first) || unexpectedActivity) throw new Error('session unavailable or not confirmed idle');
    const before=await core.readMessages(sessionId);
    if(!Array.isArray(before)) throw new Error('message history unavailable');
    const second=await core.get(sessionId);
    if(sessionIdentity(second)!==sessionId || !idle(second) || unexpectedActivity) throw new Error('session changed during preflight');
    // Durable intent before any external action. No automatic refund or replay.
    journal.reserve(sessionId,operation,prompt);
    sending=true;
    const result=await core.send({sessionId,prompt});
    const after=await core.readMessages(sessionId);
    const matched=Array.isArray(after) && after.slice(before.length).filter(message=>userText(message)===prompt).length===1;
    if(result?.finishReason!=='completed' || result?.text?.trim()!=='CANARY_OK' || !matched) throw new Error('canary outcome uncertain');
    journal.complete(sessionId,operation);
    onMetric({sessionHash:hash(sessionId).slice(0,12),state:'completed',events,elapsedMs:Math.max(0,now()-start)});
    return {completed:true,events};
  } finally { if(typeof unsubscribe==='function') unsubscribe(); }
}

// Read-only crash reconciliation. History evidence is NOT a fresh send acknowledgement.
// In particular, this function cannot clear a pending intent or authorize another send.
export async function inspectNativeEvidence({core,sessionId,journal}) {
  if(!/^[A-Za-z0-9_-]{1,200}$/.test(sessionId)) throw new Error('invalid session identity');
  const row=journal.evidence(sessionId);
  if(!row) return {state:'no_intent',evidence:'none'};
  const before=await core.get(sessionId);
  if(sessionIdentity(before)!==sessionId) throw new Error('session identity not verified');
  const messages=await core.readMessages(sessionId);
  const after=await core.get(sessionId);
  if(sessionIdentity(after)!==sessionId || !Array.isArray(messages)) throw new Error('history unavailable');
  const matches=messages.map((message,index)=>({message,index})).filter(({message})=>message?.role==='user' && hash(userText(message))===row.prompt_hash);
  let evidence='not_observed';
  if(matches.length>1) evidence='duplicate_prompt';
  else if(matches.length===1) {
    const next=messages[matches[0].index+1];
    const text=next?.role==='assistant' ? userText({...next,role:'user'}).trim() : '';
    evidence=text==='CANARY_OK' && idle(before) && idle(after) && matches[0].index+2===messages.length ? 'reply_observed' : 'prompt_observed';
  }
  return {state:row.state,evidence,sessionIdle:idle(before)&&idle(after)};
}
