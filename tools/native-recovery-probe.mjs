// Read-only reconciliation. Never claims, sends, clears intent, or resumes a campaign.
import { DatabaseSync } from 'node:sqlite';
import { createHash } from 'node:crypto';
import { pathToFileURL } from 'node:url';

const hash = value => createHash('sha256').update(value).digest('hex');
function identity(value, max) {
  if (typeof value !== 'string' || !value.trim() || value.length > max) throw Error('Invalid identity');
  return value;
}
function readSnapshot(file, campaign, session) {
  const db = new DatabaseSync(file, {readOnly: true});
  try {
    db.exec('PRAGMA busy_timeout=1000; BEGIN');
    const row = db.prepare('SELECT * FROM campaigns WHERE id=?').get(hash(identity(campaign,128)));
    if (!row || row.session_hash !== hash(identity(session,200))) throw Error('Campaign identity mismatch');
    const op = row.pending ? db.prepare('SELECT * FROM operations WHERE id=? AND campaign=?').get(row.pending,row.id) : null;
    if (row.pending && (!op || op.state !== 'pending')) throw Error('Campaign journal mismatch');
    return {row,op};
  } finally {db.close();}
}
function messageText(message) {
  if (!message || !['user','assistant'].includes(message.role)) return null;
  if (typeof message.content === 'string') return message.content;
  if (Array.isArray(message.content) && message.content.every(x=>x?.type==='text' && typeof x.text==='string')) return message.content.map(x=>x.text).join('');
  return null;
}
export async function inspectRecovery({file,campaign,session,core,now=Date.now()}) {
  const before = readSnapshot(file,campaign,session);
  const first = await core.get(session);
  const history = await core.readMessages(session);
  const last = await core.get(session);
  if (first?.sessionId !== session || last?.sessionId !== session || !Array.isArray(history)) throw Error('Session unavailable');
  const after = readSnapshot(file,campaign,session);
  if (JSON.stringify(before) !== JSON.stringify(after)) throw Error('Journal changed during audit');
  const idle = first.status==='idle' && last.status==='idle';
  const {row,op}=before;
  let evidence='no_pending';
  if(op){
    const matches=[];
    for(let i=0;i<history.length;i++){
      const text=messageText(history[i]);
      if(history[i]?.role==='user' && text!==null && hash(text)===op.prompt_hash)matches.push(i);
    }
    evidence=matches.length===0?'not_observed':matches.length>1?'duplicate_prompt':'prompt_observed';
    // An adjacent assistant message is not proof of terminal completion.
    if(matches.length===1 && idle && matches[0]+2===history.length &&
       history.at(-1)?.role==='assistant' && messageText(history.at(-1))?.trim()) evidence='assistant_reply_observed';
  }
  const clockValid=Number.isSafeInteger(now) && now>=row.last_time;
  return {
    sessionHash:row.session_hash.slice(0,12),
    journalState:row.stopped?'stopped':row.pending?'pending':row.owner?'owned':'unclaimed',
    evidence, idle, sends:row.sends, cap:row.cap,
    deadlineExpired:!clockValid || now>=row.deadline,
    remainingMs:clockValid?Math.max(0,row.deadline-now):0,
    rearmAllowed:false
  };
}

// Retry only read-only connect/audit calls after disposal; never send or fall back to UI.
export async function reconnectReadOnly({connect,inspect,sleep=ms=>new Promise(r=>setTimeout(r,ms)),random=Math.random}) {
  for(let attempt=0;attempt<3;attempt++){
    let core;
    try{
      core=await connect();
      return await inspect(core);
    }catch{
      if(attempt===2)throw Error('Read-only recovery unavailable');
    }finally{
      if(core)await core.dispose();
    }
    await sleep(Math.floor(1000*2**attempt*(0.8+0.4*random())));
  }
  throw Error('Read-only recovery unavailable');
}

async function main(){
  const args=process.argv.slice(2);
  if(args.length!==6 || args[0]!=='--journal' || args[2]!=='--campaign' || args[4]!=='--session-id')throw Error('Expected journal, campaign and session ID');
  const [file,campaign,session]=[args[1],args[3],args[5]];
  identity(session,200);
  const {ClineCore}=await import('@cline/sdk');
  const report=await reconnectReadOnly({
    connect:()=>ClineCore.create({clientName:'cline-auto-resume-recovery-probe',backendMode:'hub',automation:false,capabilities:{requestToolApproval:async()=>({approved:false})}}),
    inspect:core=>inspectRecovery({file,campaign,session,core})
  });
  console.log(JSON.stringify(report));
}
if(process.argv[1] && import.meta.url===pathToFileURL(process.argv[1]).href){
  const deadline=setTimeout(()=>{console.error('Read-only audit timed out; no recovery action taken.');process.exit(1);},30000);
  try{await main();}catch{console.error('Read-only audit blocked; inspect local SDK, journal and session. No send or rearm.');process.exitCode=1;}
  finally{clearTimeout(deadline);}
}
