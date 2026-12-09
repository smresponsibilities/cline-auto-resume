import { NativeJournal, sendDisposableCanary } from './native-canary.mjs';
import { fileURLToPath } from 'node:url';
const args=process.argv.slice(2);
if(args.length!==3 || args[0]!=='--session-id' || args[2]!=='--disposable-canary' || !/^[A-Za-z0-9_-]{1,200}$/.test(args[1])) {
  console.error('Usage: node tools/run-native-canary.mjs --session-id ID --disposable-canary');
  process.exit(2);
}
let core,journal;
const timer=setTimeout(()=>{
  console.error('Canary timed out; inspect the intended session. No replay or fallback.');
  process.exit(1);
},120000);
try {
  const {ClineCore}=await import('@cline/sdk');
  core=await ClineCore.create({clientName:'cline-auto-resume-native-canary',backendMode:'hub',automation:false,capabilities:{requestToolApproval:async()=>({approved:false})}});
  journal=new NativeJournal(fileURLToPath(new URL('../cline_native_canary.sqlite',import.meta.url)));
  await sendDisposableCanary({core,sessionId:args[1],journal,enabled:true,onMetric:metric=>console.log(JSON.stringify(metric))});
} catch {
  console.error('Canary blocked or uncertain. Inspect the session; never replay a pending operation.');
  process.exitCode=1;
} finally {
  try {journal?.close();} catch {process.exitCode=1;}
  try {await core?.dispose();} catch {process.exitCode=1;}
  clearTimeout(timer);
}
