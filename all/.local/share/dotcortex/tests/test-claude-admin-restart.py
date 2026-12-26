#!/usr/bin/env python3
"""Owned administrative restart against disposable supervisor IPC and fake CLI PTY."""
import importlib.machinery, importlib.util, json, os
from pathlib import Path
import pty, select, signal, socket, subprocess, sys, tempfile, time, unittest, uuid
ROOT=Path(os.environ.get('DOTCORTEX_TEST_ROOT',Path(__file__).resolve().parents[5])).resolve()
SID='123e4567-e89b-42d3-a456-426614174000'
PROTOCOL='claude.owner.restart.v1'

def load(path,name):
 loader=importlib.machinery.SourceFileLoader(name,str(path));spec=importlib.util.spec_from_loader(name,loader);m=importlib.util.module_from_spec(spec);sys.modules[name]=m;loader.exec_module(m);return m

def request(path,payload):
 with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
  client.settimeout(15);client.connect(str(path));client.sendall(json.dumps(payload).encode()+b'\n');data=b''
  while b'\n' not in data:
   part=client.recv(65536)
   if not part:break
   data+=part
  return json.loads(data)

def fixture_driver():
 root=Path(sys.argv[2]);mode=sys.argv[3];clock=float(sys.argv[4]);source_root=Path(sys.argv[5])
 original=importlib.machinery.SourceFileLoader.exec_module
 def patched(loader,module):
  value=original(loader,module)
  if loader.name=='mailcortex_warm_owner':
   module.time.time=lambda:clock;module.CACHE_WINDOW_COMPACT_SECONDS=3300;module.TRANSCRIPT_QUIESCENCE_SECONDS=0
   real_monotonic=module.monotonic
   module.monotonic=lambda:real_monotonic()+(60 if (root/'expire-reservation').exists() else 0)
   if mode=='expire-during-exit-guard':
    original_source_identity=module.Supervisor._restart_source_identity
    source_calls=[0]
    def delayed_source_identity(owner):
     result=original_source_identity(owner);source_calls[0]+=1
     if source_calls[0]==2:(root/'expire-reservation').touch()
     return result
    module.Supervisor._restart_source_identity=delayed_source_identity
   if mode=='old-api':
    original_state=module.Supervisor.state
    def old_state(owner):
     state=original_state(owner);state.pop('restart_exit_protocol',None);return state
    module.Supervisor.state=old_state
  return value
 importlib.machinery.SourceFileLoader.exec_module=patched
 module=load(source_root/'all/.local/bin/mailcortex_claude.py','fixture_mail')
 args=['--resume',SID] if mode=='resume' else []
 raise SystemExit(module.launch(args))

def fake_cli():
 import tty
 tty.setraw(0);root=Path(os.environ['FIXTURE_ROOT']);mode=os.environ['FIXTURE_MODE'];source=root/'projects/sample'/(SID+'.jsonl')
 if mode!='resume':
  rows=[{'type':'user','uuid':'u1','parentUuid':None,'sessionId':SID,'timestamp':'1970-01-01T00:15:00Z','message':{'role':'user','content':[{'type':'text','text':'synthetic request'}]}},{'type':'assistant','uuid':'a1','parentUuid':'u1','sessionId':SID,'timestamp':'1970-01-01T00:15:50Z','message':{'role':'assistant','stop_reason':'end_turn','usage':{'input_tokens':12000},'content':[{'type':'text','text':'x'*40000}]}}]
  source.write_text(''.join(json.dumps(row)+'\n' for row in rows))
 def event(name):
  return request(Path(os.environ['CLAUDE_IDLE_CONTROL_SOCKET']),{'kind':'event','channel':os.environ['CLAUDE_IDLE_CHANNEL'],'event':name,'session_id':SID,'transcript_path':str(source),'stop_hook_active':False})
 def box(text=''):os.write(1,('\x1b[2J\x1b[H❯ '+text+'\r\n────────\x1b[1A\r\x1b[2C').encode())
 box();time.sleep(.1);event('session-start')
 if mode!='resume':event('stop')
 if mode=='record-types':
  with source.open('a',encoding='utf-8') as stream:
   for row in (
    {'type':'call-started','sessionId':SID,'name':'Bash','input':{'command':'true'},'toolUseId':'toolu_1','lastRowUuid':'a1','promptUuid':'u1','timestamp':'1970-01-01T00:15:55Z'},
    {'type':'declined-call','sessionId':SID,'call':{'name':'Bash','input':{'command':'true'},'message':{'role':'assistant','content':'declined'}}},
   ):stream.write(json.dumps(row)+'\n')
 elif mode=='open-tool':
  with source.open('a',encoding='utf-8') as stream:
   stream.write(json.dumps({'type':'assistant','uuid':'a-long','parentUuid':'a1','sessionId':SID,'timestamp':'1970-01-01T00:15:55Z','message':{'role':'assistant','id':'msg-long','content':[{'type':'tool_use','id':'toolu_long','name':'Bash','input':{}}]}})+'\n')
   stream.write(json.dumps({'type':'call-started','sessionId':SID,'name':'Bash','input':{},'toolUseId':'toolu_long','lastRowUuid':'a-long','promptUuid':'u1','timestamp':'1970-01-01T00:15:56Z'})+'\n')
 box();buf=b'';dialog=False
 for sig in (signal.SIGHUP,signal.SIGTERM):
  signal.signal(sig,lambda number,frame:(root/'termination-signal').write_text(str(number)))
 while True:
  data=os.read(0,4096)
  if not data:return
  with (root/'native-input.bin').open('ab') as output:output.write(data)
  buf+=data
  if not dialog and b'/exit\r' in buf:
   if mode in ('dialog-good','dialog-bad'):
    label='Exit and stop tasks' if mode=='dialog-good' else 'Unrecognised choice'
    os.write(1,('Background work is running\r\n1. '+label+'\r\n2. Move to background and exit\r\n3. Stay\r\n').encode());buf=b'';dialog=True
   else:return
  elif dialog and b'1\r' in buf:return
  elif not dialog:box(buf.decode(errors='replace'))

class FakeOwner:
 def __init__(self,root=None,mode='normal',clock=1000.):
  self.tmp=tempfile.TemporaryDirectory(prefix='ar-',dir='/tmp') if root is None else None;self.root=Path(self.tmp.name) if self.tmp else Path(root);self.mode=mode;self.clock=clock;self.output=bytearray()
  for p in ('run','state','home','projects/sample'):(self.root/p).mkdir(parents=True,exist_ok=True)
  self.fake=self.root/'fake-cli';self.fake.write_text('#!/bin/sh\nexec /usr/bin/python3 '+str(Path(__file__).resolve())+' --fake-cli\n');self.fake.chmod(0o700)
 def start(self):
  self.master,slave=pty.openpty()
  env={'PATH':'/usr/bin:/bin','HOME':str(self.root/'home'),'XDG_RUNTIME_DIR':str(self.root/'run'),'XDG_STATE_HOME':str(self.root/'state'),'XDG_CONFIG_HOME':str(self.root/'home/config'),'MAILCORTEX_CLAUDE_WAKE':'1','CLAUDE_IDLE_REAL_EXECUTABLE':str(self.fake),'CLAUDE_PROJECTS_DIR':str(self.root/'projects'),'CLAUDE_IDLE_COMPACT_CEILING_TOKENS':'5000','CLAUDE_IDLE_COMPACT_HARNESS_TOKENS':'1000','CLAUDE_IDLE_COMPACT_FIXED_OVERHEAD_TOKENS':'1000','CLAUDE_IDLE_COMPACT_DECIDER':'off','CLAUDE_IDLE_COMPACT_STRATEGY':'index','CLAUDE_IDLE_WATCHED_SERVERS':'','HERDR_ENV':'0','FIXTURE_ROOT':str(self.root),'FIXTURE_MODE':self.mode}
  self.process=subprocess.Popen(['/usr/bin/python3',str(Path(__file__).resolve()),'--driver',str(self.root),self.mode,str(self.clock),str(ROOT)],stdin=slave,stdout=slave,stderr=slave,env=env,start_new_session=True);os.close(slave)
  deadline=time.monotonic()+10
  while time.monotonic()<deadline:
   self.drain(.03)
   paths=list((self.root/'run/claude-idle-compaction').glob('*/state.json'))
   if paths:
    try:
     state=json.loads(paths[0].read_text())
     if state.get('status')=='idle' and state.get('timer_deadline')==4300.:
      self.state=state;self.path=Path(state['control_socket']);return self
    except (ValueError,FileNotFoundError):pass
   if self.process.poll() is not None:raise AssertionError(self.output.decode(errors='replace'))
  raise AssertionError('fixture did not establish original main idle deadline: '+self.output.decode(errors='replace'))
 def drain(self,duration=.03):
  deadline=time.monotonic()+duration
  while time.monotonic()<deadline:
   if select.select([self.master],[],[],max(0,deadline-time.monotonic()))[0]:
    try:self.output.extend(os.read(self.master,65536))
    except OSError:return
 def payload(self,command,**extra):
  return dict(kind='control',channel=self.state['channel'],command=command,protocol=PROTOCOL,expected_session_id=SID,expected_supervisor_pid=self.process.pid,expected_epoch=self.state['completed_turn_epoch'],**extra)
 def prepare(self,**changes):
  data=self.payload('restart-prepare');data.update(changes);return request(self.path,data)
 def exit(self,token,**changes):
  data=self.payload('restart-exit',token=token);data.update(changes);return request(self.path,data)
 def event(self,name):return request(self.path,dict(kind='event',channel=self.state['channel'],event=name,session_id=SID,transcript_path=str(self.root/'projects/sample'/(SID+'.jsonl')),stop_hook_active=False))
 def stop(self):
  if self.process.poll() is None:
   os.killpg(self.process.pid,signal.SIGKILL);self.process.wait(timeout=5)
  os.close(self.master)
  if self.tmp:self.tmp.cleanup()
 def __enter__(self):return self.start()
 def __exit__(self,*args):self.stop()

class AdministrativeRestart(unittest.TestCase):
 def test_fixed_exit_preserves_original_deadline_and_actual_restart(self):
  with tempfile.TemporaryDirectory(prefix='ar-flow-',dir='/tmp') as root:
   with FakeOwner(root) as owner:
    prepared=owner.prepare();self.assertTrue(prepared['ok'],prepared);self.assertEqual(prepared['main_idle_deadline'],4300.);exited=owner.exit(prepared['token']);self.assertTrue(exited['ok'],exited);owner.process.wait(timeout=5);self.assertEqual((Path(root)/'native-input.bin').read_bytes(),b'/exit\r');self.assertFalse((Path(root)/'termination-signal').exists())
   with FakeOwner(root,mode='resume',clock=2000.) as resumed:self.assertEqual(resumed.state['timer_deadline'],4300.);self.assertEqual(resumed.state['last_normal_stop'],1000.)
 @unittest.skipUnless(os.environ.get('NURSE_JOY_TEST_SCRIPT'), 'paired Nurse Joy source not supplied')
 def test_nurse_joy_uses_real_owner_reserved_administrative_exit(self):
  nurse=load(Path(os.environ['NURSE_JOY_TEST_SCRIPT']),'paired_nurse')
  with FakeOwner() as owner:
   def rpc(channel,command,**fields):return request(owner.path,dict(kind='control',channel=channel,command=command,**fields))
   self.assertTrue(nurse.guarded_bounce_exit(owner.state['channel'],owner.process.pid,SID,rpc))
   owner.process.wait(timeout=5);self.assertEqual((owner.root/'native-input.bin').read_bytes(),b'/exit\r')
   self.assertFalse((owner.root/'termination-signal').exists())
 def test_wrong_owner_session_epoch_and_extra_text_never_write(self):
  with FakeOwner() as owner:
   for changes in ({'expected_supervisor_pid':owner.process.pid+1},{'expected_session_id':str(uuid.uuid4())},{'expected_epoch':99},{'text':'arbitrary text'}):
    with self.subTest(changes=changes):self.assertFalse(owner.prepare(**changes)['ok'])
   self.assertFalse((owner.root/'native-input.bin').exists());self.assertIsNone(owner.process.poll())
 def test_wrong_token_never_writes_exit(self):
  with FakeOwner() as owner:
   self.assertTrue(owner.prepare()['ok']);self.assertFalse(owner.exit('f'*32)['ok']);self.assertFalse((owner.root/'native-input.bin').exists());self.assertIsNone(owner.process.poll())
 def test_expired_token_never_writes_exit(self):
  with FakeOwner() as owner:
   prepared=owner.prepare();self.assertTrue(prepared['ok']);(owner.root/'expire-reservation').touch();reply=owner.exit(prepared['token']);self.assertFalse(reply['ok']);self.assertEqual(reply['error'],'restart-token-invalid');self.assertIsNone(owner.process.poll());self.assertFalse((owner.root/'native-input.bin').exists())
 def test_expiry_crossed_inside_guard_refuses_at_final_write(self):
  with FakeOwner(mode='expire-during-exit-guard') as owner:
   prepared=owner.prepare();self.assertTrue(prepared['ok']);reply=owner.exit(prepared['token']);self.assertFalse(reply['ok'],reply);self.assertEqual(reply['error'],'restart-token-invalid');self.assertIsNone(owner.process.poll());self.assertFalse((owner.root/'native-input.bin').exists())
 def test_exit_rechecks_owner_session_and_epoch(self):
  with FakeOwner() as owner:
   prepared=owner.prepare();self.assertTrue(prepared['ok'])
   for changes in ({'expected_supervisor_pid':owner.process.pid+1},{'expected_session_id':str(uuid.uuid4())},{'expected_epoch':99},{'text':'arbitrary text'}):
    self.assertFalse(owner.exit(prepared['token'],**changes)['ok'])
   self.assertFalse((owner.root/'native-input.bin').exists());self.assertIsNone(owner.process.poll())
 def test_human_input_invalidates_token_and_remains_alive(self):
  with FakeOwner() as owner:
   prepared=owner.prepare();self.assertTrue(prepared['ok']);os.write(owner.master,b'human draft');time.sleep(.15);owner.drain();self.assertFalse(owner.exit(prepared['token'])['ok']);self.assertIsNone(owner.process.poll());self.assertNotIn(b'/exit\r',(owner.root/'native-input.bin').read_bytes())
 def test_new_main_turn_refuses_before_exit(self):
  with FakeOwner() as owner:
   prepared=owner.prepare();self.assertTrue(prepared['ok']);self.assertTrue(owner.event('user-prompt-submit')['ok']);self.assertFalse(owner.exit(prepared['token'])['ok']);self.assertIsNone(owner.process.poll());self.assertFalse((owner.root/'native-input.bin').exists())
 def test_source_change_invalidates_capability(self):
  with FakeOwner() as owner:
   prepared=owner.prepare();self.assertTrue(prepared['ok']);source=owner.root/'projects/sample'/(SID+'.jsonl')
   with source.open('a') as f:f.write(json.dumps({'type':'system','subtype':'turn_duration'})+'\n')
   self.assertFalse(owner.exit(prepared['token'])['ok']);self.assertIsNone(owner.process.poll());self.assertFalse((owner.root/'native-input.bin').exists())
 def test_285_bookkeeping_sequence_admits_restart_prepare(self):
  with FakeOwner(mode='record-types') as owner:
   prepared=owner.prepare();self.assertTrue(prepared['ok'],prepared);self.assertFalse(owner.state['transcript_gate_blocked'])
 def test_open_tool_call_is_not_restarted(self):
  with FakeOwner(mode='open-tool') as owner:
   reply=owner.prepare();self.assertFalse(reply['ok'],reply);self.assertEqual(reply.get('error'),'source-not-quiet')
 def test_pinned_native_dialog_uses_stop_tasks_only(self):
  with FakeOwner(mode='dialog-good') as owner:
   prepared=owner.prepare();self.assertTrue(prepared['ok']);reply=owner.exit(prepared['token']);self.assertTrue(reply['ok'],reply);owner.process.wait(timeout=5);self.assertEqual((owner.root/'native-input.bin').read_bytes(),b'/exit\r1\r');self.assertFalse((owner.root/'termination-signal').exists())
 def test_unrecognized_dialog_leaves_owner_and_child_alive(self):
  with FakeOwner(mode='dialog-bad') as owner:
   prepared=owner.prepare();self.assertTrue(prepared['ok']);reply=owner.exit(prepared['token']);self.assertFalse(reply['ok'],reply);self.assertIsNone(owner.process.poll());self.assertEqual((owner.root/'native-input.bin').read_bytes(),b'/exit\r');self.assertFalse((owner.root/'termination-signal').exists())
if __name__=='__main__':
 if len(sys.argv)>1 and sys.argv[1]=='--driver':fixture_driver()
 elif len(sys.argv)>1 and sys.argv[1]=='--fake-cli':fake_cli()
 else:unittest.main(verbosity=2)
