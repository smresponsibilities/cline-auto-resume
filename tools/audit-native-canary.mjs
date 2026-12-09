// No session mutations and no prompt contents in output.
import { NativeJournal,inspectNativeEvidence } from './native-canary.mjs';
import { fileURLToPath } from 'node:url';
const args=process.argv.slice(2);
if(args.length!==2 || args[0]!=='--session-id' || !/^[A-Za-z0-9_-]{1,200}$/.test(args[1])) {
 console.error('Usage: node tools/audit-native-canary.mjs --session-id ID');process.exit(2);
}
let core,journal;
const timeout=setTimeout(()=>{console.error('Read-only evidence audit timed out.');process.exit(1);},30000);
try{
 journal=new NativeJournal(fileURLToPath(new URL('../cline_native_canary.sqlite',import.meta.url)),{readOnly:true});
 const {ClineCore}=await import('@cline/sdk');
 core=await ClineCore.create({clientName:'cline-auto-resume-evidence-audit',backendMode:'hub',automation:false});
 console.log(JSON.stringify(await inspectNativeEvidence({core,sessionId:args[1],journal})));
}catch{console.error('Evidence audit unavailable; intent remains unchanged.');process.exitCode=1;}
finally{try{journal?.close();}catch{process.exitCode=1;}try{await core?.dispose();}catch{process.exitCode=1;}clearTimeout(timeout);}
