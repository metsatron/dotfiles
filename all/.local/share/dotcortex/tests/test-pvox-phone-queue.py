#!/usr/bin/env python3
import fcntl, os, pathlib, shutil, subprocess, sys, tempfile, time
script=(pathlib.Path(sys.argv[1]) if len(sys.argv)>1 else pathlib.Path(__file__).resolve().parents[5]/"termux/.local/bin/pvox-phone-play").resolve()
with tempfile.TemporaryDirectory(prefix='phone-queue-test-') as t:
 root=pathlib.Path(t); home=root/'home'; tmp=root/'tmp'; bins=root/'bin'
 for p in [home,tmp,bins]: p.mkdir()
 helpers={
 'pvox-speech-receipt':'printf "%s\\n" "$*" >> "$HOME/receipts"\n',
 'sox':'if [ "$2" = "-t" ]; then cat >> "$HOME/played"; else cat "$2"; fi\n',
 'pvox-pcm-start-gate':'cat\n',
 'termux-wake-lock':'exit 0\n','termux-wake-unlock':'exit 0\n'}
 for n,s in helpers.items():
  p=bins/n;p.write_text('#!/bin/sh\n'+s);p.chmod(0o755)
 env={**os.environ,'HOME':str(home),'TMPDIR':str(tmp),'PATH':str(bins)+':/usr/bin:/bin','PVOX_REPLY_LOCK_WAIT':'10'}
 lock=open(home/'.pvox-reply-play.lock','w');fcntl.flock(lock,fcntl.LOCK_EX)
 payload=b'queue-survival-audio-fixture'
 result=subprocess.run(['bash',str(script),'helmastra','queue-test'],input=payload,env=env,capture_output=True,timeout=5)
 assert result.returncode==0,result.stderr
 deadline=time.monotonic()+3
 while time.monotonic()<deadline and not (home/'receipts').exists():time.sleep(.02)
 assert 'queued' in (home/'receipts').read_text()
 files=list(home.rglob('pvox-reply-*.wav'))
 # Simulate precisely the observed failure: Termux scratch is cleared while a voice waits.
 for p in tmp.iterdir():
  if p.is_file():p.unlink()
 fcntl.flock(lock,fcntl.LOCK_UN);lock.close()
 deadline=time.monotonic()+7
 while time.monotonic()<deadline:
  if (home/'receipts').exists() and 'player_exited' in (home/'receipts').read_text():break
  time.sleep(.03)
 assert (home/'played').exists() and (home/'played').read_bytes()==payload,'queued audio was lost after TMPDIR sweep'
 assert not list(home.rglob('pvox-reply-*.wav')),'completed audio not removed'
 assert len(files)==1,'queued audio must live outside disposable scratch'
 assert files[0].parent==home/'.local/state/pvox-phone-play/queue'
 print('PASS: queued audio survives scratch sweep, plays exact bytes, and is cleaned afterward')
