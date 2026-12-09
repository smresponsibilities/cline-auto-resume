// Optional local diagnostic. No prompts, messages, credentials, or session mutation.
import { createHash } from 'node:crypto';
const args = process.argv.slice(2);
if (args.length !== 2 || args[0] !== '--session-id' || !/^[A-Za-z0-9_-]{1,200}$/.test(args[1])) {
  console.error('Usage: node tools/native-session-probe.mjs --session-id ID');
  process.exitCode = 2;
} else {
  const sessionId = args[1];
  let core;
  try {
    const { ClineCore } = await import('@cline/sdk');
    core = await ClineCore.create({clientName:'cline-auto-resume-readonly-probe',backendMode:'hub',automation:false});
    const session = await core.get(sessionId);
    const returnedId = session?.sessionId ?? session?.id ?? session?.manifest?.sessionId;
    if (returnedId !== sessionId) throw new Error('session identity not verified');
    console.log(JSON.stringify({sessionFound:true,sessionHash:createHash('sha256').update(sessionId).digest('hex').slice(0,12),mode:'hub',readOnly:true}));
  } catch {
    console.error('Read-only session probe failed; no message sent. Check installed SDK, Hub and the disposable session ID.');
    process.exitCode = 1;
  } finally {
    if(core) {
      try { await core.dispose(); }
      catch { console.error('Probe cleanup incomplete.'); process.exitCode=1; }
    }
  }
}
