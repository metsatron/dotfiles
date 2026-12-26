#!/usr/bin/env python3
"""Synchronous unsubmitted wake cancellation; disposable PTY, no provider/mail."""
import contextlib, importlib.machinery, importlib.util, json, os
from pathlib import Path
import pty, select, signal, socket, subprocess, sys, tempfile, time, unittest, uuid
from unittest import mock
ROOT=Path(os.environ.get('DOTCORTEX_TEST_ROOT',Path(__file__).resolve().parents[5])).resolve()
BIN=ROOT/'all/.local/bin'
SID='123e4567-e89b-42d3-a456-426614174000'
TEXT='MailCortex synthetic wake obligation: preserve exactly one pending batch.'
def load(path,name):
 loader=importlib.machinery.SourceFileLoader(name,str(path));spec=importlib.util.spec_from_loader(name,loader);module=importlib.util.module_from_spec(spec);sys.modules[name]=module;loader.exec_module(module);return module

def rpc(path,payload):
 with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
  client.settimeout(15);client.connect(str(path));client.sendall(json.dumps(payload).encode()+b'\n');return json.loads(client.recv(65536))

def driver():
 root=Path(sys.argv[2]);source_root=Path(sys.argv[3]);mode=sys.argv[4]
 c=load(source_root/'all/.local/bin/mailcortex_claude.py','rollback_driver_mail')
 original=importlib.machinery.SourceFileLoader.exec_module
 def patched(loader,module):
  result=original(loader,module)
  if loader.name=='mailcortex_warm_owner':
   # Virtual wall clock only, driven explicitly by the test; actual owner
   # selector/PTY/barrier/index/archive/install/relaunch remain production.
   module.time.time=lambda:float((root/'clock').read_text());module.CACHE_WINDOW_COMPACT_SECONDS=60;module.TRANSCRIPT_QUIESCENCE_SECONDS=0
  return result
 importlib.machinery.SourceFileLoader.exec_module=patched
 real_wait=c.wake_wait_screen;failed=[False]
 def wait(owner,text):
  observed=real_wait(owner,text)
  if text is not None and not failed[0]:
   failed[0]=True
   if mode=='telemetry':
    # Queue an actual background hook while the synchronous owner is waiting;
    # rollback's bounded drain must acknowledge it without moving main time.
    import threading
    hook=dict(kind='event',channel=owner.channel,event='session-activity',session_id=owner.session_id)
    threading.Thread(target=lambda:rpc(owner.socket_path,hook),daemon=True).start()
    until=time.monotonic()+2
    while not select.select([owner.socket],[],[],0)[0]:
     if time.monotonic()>=until:raise AssertionError('background hook was not queued')
     time.sleep(.01)
   if mode=='changed-source':
    with owner.transcript_path.open('a') as output:output.write(json.dumps({'type':'user','uuid':'new','message':{'role':'user','content':'genuine new input'}})+'\n')
   return False
  return observed
 c.wake_wait_screen=wait
 if mode=='enter-error':
  real_write=c.write_wake
  def write(fd,data):
   real_write(fd,data)
   if data==b'\r':raise OSError('after successful Enter write')
  c.write_wake=write
  c.wake_wait_screen=real_wait
 raise SystemExit(c.launch(['--resume',SID]))

def fake_cli():
 import tty
 tty.setraw(0);root=Path(os.environ['FIXTURE_ROOT']);mode=os.environ['FIXTURE_MODE'];sid=sys.argv[sys.argv.index('--resume')+1];source=root/'projects/sample'/(sid+'.jsonl')
 initial=not (root/'initial-done').exists()
 if initial:source.write_bytes((root/'large-source').read_bytes());(root/'initial-done').touch()
 def event(name):return rpc(Path(os.environ['CLAUDE_IDLE_CONTROL_SOCKET']),dict(kind='event',channel=os.environ['CLAUDE_IDLE_CHANNEL'],event=name,session_id=sid,transcript_path=str(source),stop_hook_active=False))
 def box(text=''):os.write(1,('\x1b[2J\x1b[H❯ '+text+'\r\n────────\x1b[1A\r\x1b[2C').encode())
 box();time.sleep(.1);event('session-start')
 if initial:event('stop')
 if mode=='record-types':
  with source.open('a',encoding='utf-8') as output:
   for row in (
    {'type':'call-started','sessionId':sid,'name':'Bash','input':{'command':'true'},'toolUseId':'toolu_1','lastRowUuid':'a1','promptUuid':'u1','timestamp':'1970-01-01T00:15:55Z'},
    {'type':'declined-call','sessionId':sid,'call':{'name':'Bash','input':{'command':'true'},'message':{'role':'assistant','content':'declined'}}},
   ):output.write(json.dumps(row)+'\n')
 box()
 if sid!=SID:(root/'derived').write_text(sid)
 draft=b''
 while True:
  data=os.read(0,65536)
  if not data:return
  with (root/'native-input').open('ab') as output:output.write(data)
  if data==b'\x03':
   if mode!='cancel-failure':draft=b'';box()
  elif data==b'\r':
   if draft==b'/exit':return
   with (root/'submissions').open('ab') as output:output.write(draft+b'\n')
   draft=b'';box()
  else:draft+=data;box(draft.decode(errors='replace'))

class PtyOwner:
 def __init__(self,mode='normal'):
  self.tmp=tempfile.TemporaryDirectory(prefix='wr-',dir='/tmp');self.root=Path(self.tmp.name);self.mode=mode;self.output=bytearray()
 def __enter__(self):
  root=self.root
  for p in ('run','state','home','projects/sample'):(root/p).mkdir(parents=True)
  (root/'clock').write_text('1000');rows=[];parent=None
  for n in range(60):
   for role in ('user','assistant'):
    uid=str(uuid.uuid4());rows.append(dict(type=role,uuid=uid,parentUuid=parent,sessionId=SID,isSidechain=False,timestamp='1970-01-01T00:15:00Z',message=dict(role=role,content=[dict(type='text',text='synthetic '+str(n)+' '+('x'*4000 if n<50 else 'tail'))])));parent=uid
  data=''.join(json.dumps(row)+'\n' for row in rows);(root/'large-source').write_text(data);(root/'projects/sample'/(SID+'.jsonl')).write_text(''.join(json.dumps(row)+'\n' for row in rows[:2]))
  fake=root/'fake';fake.write_text('#!/bin/sh\nexec /usr/bin/python3 '+str(Path(__file__).resolve())+' --fake "$@"\n');fake.chmod(0o700)
  self.master,slave=pty.openpty();self.tty=os.ttyname(slave)
  env={'PATH':'/usr/bin:/bin','HOME':str(root/'home'),'XDG_RUNTIME_DIR':str(root/'run'),'XDG_STATE_HOME':str(root/'state'),'XDG_CONFIG_HOME':str(root/'home/config'),'LANG':'C.UTF-8','TERM':'xterm-256color','TMUX_PANE':'%1','MAILCORTEX_CLAUDE_WAKE':'1','HERDR_ENV':'0','FIXTURE_ROOT':str(root),'FIXTURE_MODE':self.mode,'CLAUDE_IDLE_REAL_EXECUTABLE':str(fake),'CLAUDE_PROJECTS_DIR':str(root/'projects'),'CLAUDE_IDLE_COMPACT_STATE_DIR':str(root/'archive'),'CLAUDE_IDLE_COMPACT_CEILING_TOKENS':'5000','CLAUDE_IDLE_COMPACT_HARNESS_TOKENS':'1000','CLAUDE_IDLE_COMPACT_FIXED_OVERHEAD_TOKENS':'1000','CLAUDE_IDLE_COMPACT_MIN_TOKENS':'1000','CLAUDE_IDLE_COMPACT_DECIDER':'off','CLAUDE_IDLE_COMPACT_MODE':'deterministic','CLAUDE_IDLE_COMPACT_STRATEGY':'index','CLAUDE_IDLE_WATCHED_SERVERS':'','CLAUDE_IDLE_COMPACT_TRANSCRIPT_QUIESCENCE_SECONDS':'0','CLAUDE_WARM_OFFLINE_COMPACT_MODULE':str(ROOT/'all/.local/lib/dotcortex/offline_compact.py')}
  self.process=subprocess.Popen(['/usr/bin/python3',str(Path(__file__).resolve()),'--driver',str(root),str(ROOT),self.mode],stdin=slave,stdout=slave,stderr=slave,env=env,start_new_session=True);os.close(slave)
  self.wait(lambda:self.state().get('timer_deadline')==1060.)
  time.sleep(.3);self.drain()
  return self
 def state(self):
  self.drain()
  paths=list((self.root/'run/claude-idle-compaction').glob('*/state.json'))
  if not paths:return {}
  try:return json.loads(paths[0].read_text())
  except (ValueError,FileNotFoundError):return {}
 def drain(self):
  while select.select([self.master],[],[],0)[0]:
   try:self.output.extend(os.read(self.master,65536))
   except OSError:break
 def wait(self,predicate,seconds=15):
  end=time.monotonic()+seconds
  while time.monotonic()<end:
   self.drain()
   if predicate():return
   if self.process.poll() is not None:raise AssertionError('owner exited: '+self.output.decode(errors='replace'))
   time.sleep(.02)
  raise AssertionError('fixture timeout: '+self.output.decode(errors='replace')[-5000:])
 def admit(self,text=TEXT):
  state=self.state();owner=dict(channel=state['channel'],session_id=state['session_id'],supervisor_pid=self.process.pid,supervisor_start_time=state['supervisor_start_time'],epoch=state['completed_turn_epoch'],pane_id='%1',pane_tty=self.tty)
  return rpc(Path(state['control_socket']),dict(kind='control',command='mailcortex-admit',channel=state['channel'],protocol='claude.mailcortex_idle.v2',request_id=uuid.uuid4().hex,owner=owner,target=dict(tmux_socket=str(self.root/'tmux'),tmux_session='fixture',runtime_dir=str(self.root/'run')),text=text))
 def __exit__(self,*args):
  if self.process.poll() is None:os.killpg(self.process.pid,signal.SIGKILL);self.process.wait(timeout=5)
  os.close(self.master);self.tmp.cleanup()

class RollbackUnit(unittest.TestCase):
 def setUp(self):
  baseline=load(ROOT/'all/.local/share/dotcortex/tests/test-mailcortex-claude.py','rollback_baseline')
  self.fixture=baseline.ClaudeWakeTests();self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)
  self.c=self.fixture.c
 def run_attempt(self,change=None,enter_error=False,cancel_ack=True,after_cancel=None,text_error=False):
  o=self.fixture.fake_owner();w=self.fixture.fake_warm();o.pid=os.getpid();o.turn_open=False;o.activity_only_active=False;o.timer_deadline=1060.;o.timer_kind='main-idle';o.dirty=True;o.transcript_activity_at=10;o.last_transcript_turn_at=10;o.last_local_input_classification=None;o._restart_source_identity=lambda:('source',1,10,'hash');o._drain_compaction_events=lambda:None;o._pty_still_owned=lambda:True
  initial_generation=o.timer_generation;writes=[];real_wait=self.c.wake_wait_screen
  def write(fd,data):
   writes.append(data)
   if data==b'\x03':
    if cancel_ack:o.frames.append(self.fixture.box(''))
    if after_cancel:after_cancel(o)
   elif data==b'\r':
    self.assertTrue(o.mailcortex_delivery['submit_attempted']);o.frames.append(self.fixture.box(''))
    if enter_error:raise OSError('Enter delivered before failure')
   else:
    o.frames.append(self.fixture.box(data.decode()))
    if text_error:raise OSError('text delivered before write error')
  w.write_all=mock.Mock(side_effect=write)
  def wait(owner,text):
   result=real_wait(owner,text)
   if text is not None and not enter_error:
    if change:change(o)
    return False
   return result
  with mock.patch.object(self.c,'owner_matches',side_effect=lambda owner,expected:not getattr(owner,'wrong_owner',False)),mock.patch.object(self.c,'pending_terminal',side_effect=lambda owner:getattr(owner,'queued',False)),mock.patch.object(self.c,'wake_wait_screen',side_effect=wait):
   reply=self.c.owner_control(o,self.fixture.request(),w)
  return o,reply,writes,initial_generation
 def test_exact_pre_enter_failure_restores_absolute_clock_and_fresh_generation(self):
  o,reply,writes,generation=self.run_attempt();self.assertEqual(reply['status'],'busy');self.assertEqual(writes,[b'short wake',b'\x03']);self.assertEqual(o.timer_deadline,1060.);self.assertEqual(o.timer_generation,generation+2);self.assertEqual(o.last_normal_stop,10);self.assertEqual(o.last_lifecycle_activity,10);self.assertTrue(o.dirty);self.assertFalse(o.turn_open);self.assertFalse(o.mailcortex_input_dirty)
 def test_changed_provenance_never_cancels(self):
  changes={'owner':lambda o:setattr(o,'wrong_owner',True),'foreground':lambda o:setattr(o,'_pty_still_owned',lambda:False),'pid':lambda o:setattr(o,'pid',1),'epoch':lambda o:setattr(o,'completed_turn_epoch',2),'input':lambda o:setattr(o,'last_local_input',1001),'queued':lambda o:setattr(o,'queued',True),'source':lambda o:setattr(o,'_restart_source_identity',lambda:('changed',)),'generation':lambda o:setattr(o,'timer_generation',99),'stop':lambda o:setattr(o,'last_normal_stop',1001),'dirty':lambda o:setattr(o,'mailcortex_input_dirty',True),'partial':lambda o:o.screen_classifier.feed(self.fixture.box('short')),'human':lambda o:o.screen_classifier.feed(self.fixture.box('human draft'))}
  for name,change in changes.items():
   with self.subTest(name=name):
    o,reply,writes,_=self.run_attempt(change);self.assertEqual(reply['status'],'unknown');self.assertNotIn(b'\x03',writes);self.assertTrue(o.mailcortex_input_dirty)
 def test_enter_attempted_even_if_write_raises_is_unknown_never_cancelled(self):
  o,reply,writes,_=self.run_attempt(enter_error=True);self.assertEqual(reply['status'],'unknown');self.assertTrue(o.mailcortex_delivery['submit_attempted']);self.assertNotIn(b'\x03',writes)
 def test_cancel_without_empty_ack_is_unknown(self):
  o,reply,writes,_=self.run_attempt(cancel_ack=False);self.assertEqual(reply['status'],'unknown');self.assertEqual(writes.count(b'\x03'),1);self.assertTrue(o.mailcortex_input_dirty)

 def test_real_input_or_stop_during_cancel_never_restores_old_clock(self):
  for field,value in (('last_local_input',1001),('completed_turn_epoch',2),('timer_generation',99)):
   with self.subTest(field=field):
    o,reply,writes,_=self.run_attempt(after_cancel=lambda owner:setattr(owner,field,value));self.assertEqual(reply['status'],'unknown');self.assertEqual(writes.count(b'\x03'),1);self.assertIsNone(o.timer_deadline);self.assertTrue(o.mailcortex_input_dirty)
 def test_pre_enter_write_error_requires_and_accepts_complete_observed_draft(self):
  o,reply,writes,_=self.run_attempt(text_error=True);self.assertEqual(reply['status'],'busy');self.assertEqual(writes,[b'short wake',b'\x03']);self.assertEqual(o.timer_deadline,1060.)
 def test_relaunch_keeps_gate_clock_and_tolerated_types(self):
  o=self.fixture.fake_owner();o._reset_transcript_cursor=mock.Mock()
  o.transcript_gate_blocked=True;o.transcript_gate_blocked_at=1234.;o.transcript_gate_pending_types={'future-type'};o.transcript_gate_pending_first_at={'future-type':1234.};o.transcript_gate_tolerated_types=set()
  self.c.forget_previous_child(o)
  self.assertTrue(o.transcript_gate_blocked);self.assertEqual(o.transcript_gate_blocked_at,1234.);self.assertEqual(o.transcript_gate_pending_first_at,{'future-type':1234.})

class RollbackPty(unittest.TestCase):
 def test_original_deadline_compaction_and_original_batch_retry_once(self):
  baseline=load(ROOT/'all/.local/share/dotcortex/tests/test-mailcortex-claude.py','rollback_receipts')
  f=baseline.ClaudeWakeTests();f.setUp()
  try:
   f.mail(1);original=(f.mailbox/'new/1').read_bytes();outcomes=[];prompts=[]
   with PtyOwner('telemetry') as o:
    def runner(argv,**kw):
     request=json.loads(kw['input'])
     outcome='idle'
     if request['operation']=='admit':
      prompts.append(request['text']);outcome=o.admit(request['text'])['status'];outcomes.append(outcome)
     return subprocess.CompletedProcess(argv,0,json.dumps(dict(protocol=f.c.PROTOCOL,target=request['target'],request_id=request['request_id'],owner=f.owner,status=outcome)),'')
    adapter=f.c.ClaudeSSHAdapter(f.w,runner=mock.Mock(side_effect=runner))
    self.assertEqual(f.w.locked_scan(f.registry,adapter,now=10),0)
    prior=o.state();self.assertEqual(f.w.locked_scan(f.registry,adapter,now=12),0);after=o.state()
    self.assertEqual(outcomes,['busy']);self.assertEqual(f.receipt(1)['wake_state'],'queued');self.assertEqual((f.mailbox/'new/1').read_bytes(),original)
    self.assertEqual(after['timer_deadline'],prior['timer_deadline']);self.assertEqual(after['last_normal_stop'],prior['last_normal_stop']);self.assertGreater(after['timer_generation'],prior['timer_generation']);self.assertEqual((o.root/'native-input').read_bytes(),prompts[0].encode()+b'\x03')
    (o.root/'clock').write_text('1059');time.sleep(.3);self.assertFalse((o.root/'derived').exists());self.assertEqual(o.state()['timer_deadline'],1060.)
    (o.root/'clock').write_text('1060');o.wait(lambda:(o.root/'derived').exists(),25);self.assertNotEqual((o.root/'derived').read_text(),SID);o.wait(lambda:o.state().get('status')=='idle')
    self.assertEqual(f.w.locked_scan(f.registry,adapter,now=14),1);self.assertEqual(f.receipt(1)['wake_state'],'injected');self.assertEqual(f.w.locked_scan(f.registry,adapter,now=15),0)
    self.assertEqual(outcomes,['busy','accepted']);self.assertEqual(prompts[0],prompts[1]);self.assertEqual((o.root/'submissions').read_text().splitlines(),[prompts[1]]);self.assertEqual((f.mailbox/'new/1').read_bytes(),original);self.assertTrue(list((o.root/'archive').rglob('elided.sqlite3')))
  finally:f.doCleanups()
 def test_post_enter_error_unknown_does_not_replay(self):
  with PtyOwner('enter-error') as o:
   reply=o.admit();self.assertEqual(reply['status'],'unknown');o.wait(lambda:(o.root/'submissions').exists());self.assertEqual((o.root/'submissions').read_text().splitlines(),[TEXT]);self.assertNotIn(b'\x03',(o.root/'native-input').read_bytes());self.assertTrue(o.state()['mailcortex_input_dirty'])
 def test_cancel_failure_keeps_unknown(self):
  with PtyOwner('cancel-failure') as o:
   reply=o.admit();self.assertEqual(reply['status'],'unknown');self.assertEqual((o.root/'native-input').read_bytes(),TEXT.encode()+b'\x03');self.assertTrue(o.state()['mailcortex_input_dirty'])
 def test_285_bookkeeping_sequence_admits_the_wake(self):
  with PtyOwner('record-types') as o:
   o.wait(lambda:o.state().get('last_transcript_classification') in ('unknown','internal-call-started','internal-declined-call'))
   time.sleep(.2)
   state=o.state();self.assertFalse(state['transcript_gate_blocked'])
   owner=dict(channel=state['channel'],session_id=state['session_id'],supervisor_pid=o.process.pid,supervisor_start_time=state['supervisor_start_time'],epoch=state['completed_turn_epoch'],pane_id='%1',pane_tty=o.tty)
   reply=rpc(Path(state['control_socket']),dict(kind='control',command='mailcortex-status',channel=state['channel'],protocol='claude.mailcortex_idle.v2',request_id=uuid.uuid4().hex,owner=owner,target=dict(tmux_socket=str(o.root/'tmux'),tmux_session='fixture',runtime_dir=str(o.root/'run'))))
   self.assertEqual(reply['status'],'idle',reply)

if __name__=='__main__':
 if len(sys.argv)>1 and sys.argv[1]=='--driver':driver()
 elif len(sys.argv)>1 and sys.argv[1]=='--fake':fake_cli()
 else:unittest.main()
