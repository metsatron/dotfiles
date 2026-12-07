#!/usr/bin/env python3
"""Provider-free disposable idle acceptance:60s smoke or --long for3300s. Never attaches to a live seat."""
import os,sys,json,time,pathlib,subprocess,uuid,hashlib,socket,select,signal,runpy
os.umask(0o077)
ROOT=pathlib.Path(__file__).resolve()
def dump(p,v):p.write_text(json.dumps(v,indent=2)+'\n');p.chmod(0o600)
def digest(p):return hashlib.sha256(p.read_bytes()).hexdigest()
def controls(path,msg):
 s=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM);s.settimeout(3);s.connect(str(path));s.sendall(json.dumps(msg).encode()+b'\n');data=b''
 while b'\n' not in data:
  v=s.recv(65536)
  if not v:break
  data+=v
 s.close();return json.loads(data)
def fake():
 import tty
 tty.setraw(0)
 root=pathlib.Path(os.environ['CANARY_ROOT']);sid=sys.argv[sys.argv.index('--resume')+1];project=root/'home/projects/synthetic';path=project/(sid+'.jsonl');first=not (root/'launched.jsonl').exists()
 if first:path.write_bytes((root/'seed.jsonl').read_bytes());path.chmod(0o600)
 rows=[json.loads(v) for v in path.read_text().splitlines()];ids={r['uuid'] for r in rows if r.get('uuid')};tip=next(r['uuid'] for r in reversed(rows) if r.get('uuid'));chain=[];by={r['uuid']:r for r in rows if r.get('uuid')};cursor=tip
 while cursor:
  if cursor in chain or cursor not in by:raise RuntimeError('invalid fixture parent chain')
  chain.append(cursor);cursor=by[cursor].get('parentUuid')
 with (root/'launched.jsonl').open('a') as f:f.write(json.dumps({'at':time.time(),'pid':os.getpid(),'sid':sid,'sha256':digest(path),'bytes':path.stat().st_size,'chain':len(chain),'parent_valid':True})+'\n')
 if not first:dump(root/'derived-loaded.json',{'at':time.time(),'sid':sid,'sha256':digest(path),'chain':len(chain),'bytes':path.stat().st_size})
 sock=pathlib.Path(os.environ['CLAUDE_IDLE_CONTROL_SOCKET']);channel=os.environ['CLAUDE_IDLE_CHANNEL']
 def event(name,**kw):
  try:return controls(sock,dict(kind='event',channel=channel,event=name,session_id=sid,transcript_path=str(path),**kw))
  except (OSError,TimeoutError):
   # Real hook timeout is a harmless no-op; never kill the synthetic CLI.
   return {'ok':False,'hook_timeout':True}
 children=[]
 if first:
  side=path.with_suffix('')/'subagents';side.mkdir(parents=True,exist_ok=True)
  tasks=root/'home/.claude/tasks';tasks.mkdir(parents=True,exist_ok=True)
  code="import json,time,sys,uuid;from pathlib import Path;p=Path(sys.argv[1]);deadline=time.monotonic()+3900\nwhile time.monotonic()<deadline:\n with p.open('a') as f:f.write(json.dumps({'type':'assistant','isSidechain':True,'uuid':str(uuid.uuid4()),'message':{'role':'assistant','content':[{'type':'text','text':'synthetic background progress'}]}})+'\\n')\n time.sleep(3)"
  children.append(subprocess.Popen([sys.executable,'-c',code,str(side/'agent-canary.jsonl')],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL))
  children.append(subprocess.Popen(['/bin/sh','-c','while :; do printf "background task progress\\n" >> "$1"; sleep 3; done','canary',str(tasks/'canary.output')],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL))
  dump(root/'background-children.json',{'pids':[c.pid for c in children],'sidechain':str(side/'agent-canary.jsonl'),'task_output':str(tasks/'canary.output')})
 # Paint an actual recognized empty prompt, then bind and complete the main turn.
 os.write(1,'\x1b[2K  ❯\n'.encode());time.sleep(.15);event('session-start')
 runtime=pathlib.Path(os.environ['CLAUDE_IDLE_RUNTIME_DIR']);dump(runtime/'status.json',{'channel':channel,'session_id':sid,'current_input_context_tokens':50000 if first else 3000,'context_window_tokens':1000000,'model':'synthetic','update_timestamp':time.time()})
 event('stop',stop_hook_active=False);dump(root/('main-stop.json' if first else 'derived-stop.json'),{'at':time.time(),'sid':sid})
 os.write(1,'\x1b[2K  ❯\n'.encode())
 next_notice=time.monotonic()+5;buf=b''
 while True:
  ready,_,_=select.select([0],[],[],.25)
  if ready:
   data=os.read(0,65536)
   if not data:return
   buf+=data
   if b'/exit\r' in buf:
    os.write(1,b'Background work is running\n1. Exit and stop tasks  2. Move to background and exit  3. Stay\n');buf=b''
   elif b'1\r' in buf:
    for c in children:c.terminate()
    for c in children:c.wait(timeout=3)
    return
  if first and time.monotonic()>=next_notice:
   event('session-activity');next_notice=time.monotonic()+5
   side=project/sid/'subagents';side.mkdir(parents=True,exist_ok=True);(side/'detached.jsonl').write_text(json.dumps({'type':'assistant','isSidechain':True,'message':{'content':[{'type':'text','text':'detached background progress'}]}})+'\n')
   with (root/'background-events.jsonl').open('a') as f:f.write(json.dumps({'at':time.time(),'sid':sid})+'\n')
def driver():
 # Process-wide audit wall: no TCP/DNS; AF_UNIX limited to disposable tree.
 root=pathlib.Path(os.environ['CANARY_ROOT']).resolve()
 def audit(event,args):
  if event in ('socket.getaddrinfo','socket.gethostbyname','socket.gethostbyaddr'):raise RuntimeError('canary DNS forbidden')
  if event=='socket.connect':
   addr=args[1]
   if not isinstance(addr,str) or not pathlib.Path(addr).is_relative_to(root):
    with (root/'blocked-network.jsonl').open('a') as f:f.write(json.dumps({'event':event,'blocked':True})+'\n')
    raise RuntimeError('canary network forbidden')
 sys.addaudithook(audit)
 source=sys.argv[2];sid=sys.argv[3];sys.argv=[source,'--resume',sid];runpy.run_path(source,run_name='__main__')
def main():
 import argparse
 ap=argparse.ArgumentParser();ap.add_argument('--source',default=str(pathlib.Path(__file__).resolve().parents[5]));ap.add_argument('--long',action='store_true');ap.add_argument('--output');args=ap.parse_args();cap=3300 if args.long else 60
 root=pathlib.Path(args.output or ('/tmp/ci55-'+uuid.uuid4().hex[:8]));root.mkdir(mode=0o700)
 if not root.resolve().is_relative_to('/tmp'):raise RuntimeError('Output must be /tmp')
 for p in ['home','r','state','home/projects','home/projects/synthetic','home/.config','home/.local','home/.claude']:(root/p).mkdir(mode=0o700,parents=True,exist_ok=True)
 source=pathlib.Path(args.source).resolve();warm=source/'all/.local/bin/claude-warm';hashes={str(p.relative_to(source)):digest(p) for p in [warm,source/'all/.local/lib/dotcortex/compaction_settings.py',source/'all/.local/lib/dotcortex/offline_compact.py']};sid=str(uuid.uuid4());parent=None;rows=[]
 import datetime
 for n in range(60):
  for role in ['user','assistant']:
   uid=str(uuid.uuid4());rows.append({'type':role,'uuid':uid,'parentUuid':parent,'sessionId':sid,'isSidechain':False,'timestamp':datetime.datetime.now(datetime.timezone.utc).isoformat(),'message':{'id':'m'+uid,'role':role,'content':[{'type':'text','text':(('synthetic instruction ' if role=='user' else 'synthetic observation ')+str(n)+' '+('x'*4000 if n<50 else 'tail'))}]}});parent=uid
 (root/'seed.jsonl').write_text(''.join(json.dumps(r)+'\n' for r in rows));(root/'home/projects/synthetic'/(sid+'.jsonl')).write_text(''.join(json.dumps(r)+'\n' for r in rows[:2]));fakepath=root/'fake-cli';fakepath.write_text('#!/bin/sh\nexec /usr/bin/python3 '+str(ROOT)+' --fake "$@"\n');fakepath.chmod(0o700)
 env={'PATH':'/usr/bin:/bin','HOME':str(root/'home'),'XDG_RUNTIME_DIR':str(root/'r'),'XDG_STATE_HOME':str(root/'state'),'XDG_CONFIG_HOME':str(root/'home/.config'),'LANG':'C.UTF-8','TERM':'xterm-256color','CANARY_ROOT':str(root),'CLAUDE_WARM_TEST':'1','CLAUDE_IDLE_REAL_EXECUTABLE':str(fakepath),'CLAUDE_WARM_DECIDER_MOD':str(root/'missing-mod'),'CLAUDE_PROJECTS_DIR':str(root/'home/projects'),'CLAUDE_IDLE_COMPACT_STATE_DIR':str(root/'compaction'),'CLAUDE_IDLE_COMPACT_DECIDER':'off','CLAUDE_IDLE_COMPACT_MODE':'deterministic','CLAUDE_IDLE_COMPACT_STRATEGY':'index','CLAUDE_IDLE_COMPACT_HARNESS_TOKENS':'1000','CLAUDE_IDLE_COMPACT_FIXED_OVERHEAD_TOKENS':'1000','CLAUDE_IDLE_COMPACT_CEILING_TOKENS':'5000','CLAUDE_IDLE_COMPACT_MIN_TOKENS':'1000','CLAUDE_IDLE_COMPACT_SECONDS':'10000','CLAUDE_WARM_CACHE_WINDOW_COMPACT_SECONDS':str(cap),'CLAUDE_IDLE_CACHE_PROFILE':'long','CLAUDE_IDLE_COMPACT_TRANSCRIPT_QUIESCENCE_SECONDS':'0.2','CLAUDE_IDLE_LIFECYCLE_WAIT_SECONDS':'30','FLEET_CACHE_POLICY_PATH':str(root/'missing-policy')}
 dump(root/'manifest.json',{'root':str(root),'source':str(source),'source_hashes_before':hashes,'cap':cap,'sid':sid,'runner_sha256':digest(ROOT),'started':time.time(),'credentials':'fresh environment allowlist; no inherited provider/auth tokens','source_pin':'active checkout snapshot; hash after must match for acceptance'})
 log=(root/'supervisor-output.log').open('wb');proc=subprocess.Popen(['/usr/bin/python3',str(ROOT),'--driver',str(warm),sid],stdin=subprocess.PIPE,stdout=log,stderr=subprocess.STDOUT,env=env,cwd=root,start_new_session=True)
 result={'root':str(root),'status':'RUNNING','pid':proc.pid};dump(root/'status.json',result);print(json.dumps(result),flush=True)
 deadline=time.monotonic()+cap+75;observations=[]
 try:
  while time.monotonic()<deadline:
   if proc.poll() is not None:break
   states=list((root/'r/claude-idle-compaction').glob('*/state.json'))
   if states:
    try:
     state=json.loads(states[0].read_text());observations.append({k:state.get(k) for k in ['session_id','last_normal_stop','timer_deadline','timer_kind','offline_compact_stage','status','last_state_transition']})
    except (OSError,ValueError):pass
   if (root/'derived-loaded.json').exists():time.sleep(1);break
   time.sleep(1)
  hashes_after={p:digest(source/p) for p in hashes};loaded=json.loads((root/'derived-loaded.json').read_text()) if (root/'derived-loaded.json').exists() else None
  notices=(root/'background-events.jsonl').read_text().splitlines() if (root/'background-events.jsonl').exists() else []
  guard=list((root/'state/claude-idle-compaction').glob('*.channel-guard.log'));events=[json.loads(v) for v in guard[0].read_text().splitlines()] if guard else []
  result.update(status='PASS' if loaded and loaded['sid']!=sid and hashes==hashes_after else 'HOLD',source_hashes_after=hashes_after,source_stable=hashes==hashes_after,derived=loaded,background_event_count=len(notices),observations=observations,guard_events=events,exit_before_cleanup=proc.poll(),finished=time.time(),limitations=['Real supervisor loop/PTY and deterministic index engine; synthetic child validates chain and bytes, not native Claude loader/signature acceptance','No actual provider or managed seat; 60s smoke does not prove3300s wall-clock timing','No input admission race injected in this runner; separate fake-admission probe covers source gap'])
 finally:
  # Only process group created by this disposable runner; never a native seat.
  if proc.poll() is None:os.killpg(proc.pid,signal.SIGTERM)
  try:proc.wait(timeout=5)
  except subprocess.TimeoutExpired:os.killpg(proc.pid,signal.SIGKILL);proc.wait(timeout=5)
  log.close()
  dump(root/'status.json',result)
 print(json.dumps({k:v for k,v in result.items() if k not in ['observations','guard_events']}),flush=True)
if __name__=='__main__':
 if len(sys.argv)>1 and sys.argv[1]=='--fake':fake()
 elif len(sys.argv)>1 and sys.argv[1]=='--driver':driver()
 else:main()
