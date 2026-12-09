// Read-only reconnect and reconciliation. No send, abort, stop, or fallback.
// A timed-out SDK call may still execute; do not reconnect if disposal cannot
// be confirmed. Only explicitly classified transport failures are retried.
import { createReadOnlyHubTransport, inspectCampaignEvidence } from './native-campaign.mjs';
import { performance } from 'node:perf_hooks';

export class RecoveryError extends Error {
  constructor(code){super(code);this.name='RecoveryError';this.code=code;}
}
const RETRYABLE=new Set(['ECONNRESET','ECONNREFUSED','EPIPE','ETIMEDOUT','ENETUNREACH','EHOSTUNREACH']);
function isTransient(error){return RETRYABLE.has(error?.code) || RETRYABLE.has(error?.cause?.code);}
function bounded(promiseFactory,ms,onTimeout){
  let timer;
  return Promise.race([
    Promise.resolve().then(promiseFactory),
    new Promise((_,reject)=>{timer=setTimeout(()=>{onTimeout?.();reject(new RecoveryError('operation_timeout'));},ms);})
  ]).finally(()=>clearTimeout(timer));
}
function validNumber(value,lower,upper){return Number.isSafeInteger(value)&&value>=lower&&value<=upper;}

export async function recoverReadOnly({connect,store,id,sessionId,attempts=3,timeoutMs=5000,totalMs=30000,
  clock=()=>performance.now(),sleep=ms=>new Promise(resolve=>setTimeout(resolve,ms)),random=Math.random,signal}) {
  if(!validNumber(attempts,1,5)||!validNumber(timeoutMs,1,30000)||!validNumber(totalMs,1,120000))throw new RecoveryError('invalid_limits');
  const deadline=clock()+totalMs;
  const remaining=()=>Math.floor(deadline-clock());
  const budget=()=>{
    if(signal?.aborted)throw new RecoveryError('operator_stop');
    if(remaining()<1)throw new RecoveryError('recovery_deadline');
    return Math.min(timeoutMs,remaining());
  };
  const initial=store.inspect(id);
  // A wrong session cannot cause a connection attempt or a retry.
  const {createHash}=await import('node:crypto');
  if(typeof sessionId!=='string'||createHash('sha256').update(sessionId).digest('hex')!==initial.session_hash)throw new RecoveryError('session_mismatch');
  if(initial.stopped)return {state:'stopped',attempts:0};
  for(let attempt=1;attempt<=attempts;attempt++){
    let core, result, failure, connectTimedOut=false;
    try{
      core=await bounded(()=>connect(),budget(),()=>{connectTimedOut=true;});
      if(!core || typeof core.dispose!=='function' || typeof core.get!=='function' || typeof core.readMessages!=='function')throw new RecoveryError('unsupported_sdk');
      const transport=createReadOnlyHubTransport(core);
      // Check the pinned session even when there is no pending operation.
      const first=await bounded(()=>transport.get(sessionId),budget());
      if(first?.sessionId!==sessionId)throw new RecoveryError('session_mismatch');
      const evidence=await bounded(()=>inspectCampaignEvidence({transport,sessionId,store,id}),budget());
      const last=await bounded(()=>transport.get(sessionId),budget());
      if(last?.sessionId!==sessionId)throw new RecoveryError('session_mismatch');
      const current=store.inspect(id);
      if(current.stopped||signal?.aborted)throw new RecoveryError('operator_stop');
      if(current.owner!==initial.owner||current.pending!==initial.pending||current.sends!==initial.sends||current.session_hash!==initial.session_hash)throw new RecoveryError('campaign_changed');
      result={state:current.pending?'pending_review':'observed',attempts:attempt,
        sessionIdle:first.status==='idle'&&last.status==='idle',evidence};
    }catch(error){failure=error;}
    // Cleanup uses a separate bounded interval. It is not a dispatch path.
    if(core){
      try{await bounded(()=>core.dispose(),timeoutMs);}
      catch{throw new RecoveryError('disposal_unconfirmed');}
    }
    // An unresolved connection factory may still create a second client later.
    if(connectTimedOut)throw new RecoveryError('connection_unconfirmed');
    if(signal?.aborted)throw new RecoveryError('operator_stop');
    if(result){if(remaining()<1)throw new RecoveryError('recovery_deadline');return result;}
    if(!isTransient(failure))throw failure;
    if(attempt===attempts)throw new RecoveryError('retry_budget_exhausted');
    const delay=Math.floor(Math.min(4000,250*2**(attempt-1))*(0.8+0.4*random()));
    if(!Number.isFinite(delay)||delay<0||delay>=remaining())throw new RecoveryError('recovery_deadline');
    await sleep(delay);
  }
  throw new RecoveryError('retry_budget_exhausted');
}
