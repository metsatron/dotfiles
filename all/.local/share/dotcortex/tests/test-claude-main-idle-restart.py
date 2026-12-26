#!/usr/bin/env python3
"""Disposable constructor/Stop/checkpoint/restart tests. No native/provider calls."""
import ast, contextlib, hashlib, importlib.machinery, importlib.util, json, os
from pathlib import Path
import subprocess, sys, tempfile, types, unittest, uuid
from unittest import mock
ROOT=Path(__file__).resolve().parents[5]
WARM=ROOT/'all/.local/bin/claude-warm'
SETTINGS=ROOT/'all/.local/lib/dotcortex/compaction_settings.py'
MAIL=ROOT/'all/.local/bin/mailcortex_claude.py'
SID='123e4567-e89b-42d3-a456-426614174000'
def load(path,name):
 loader=importlib.machinery.SourceFileLoader(name,str(path));spec=importlib.util.spec_from_loader(name,loader);m=importlib.util.module_from_spec(spec);sys.modules[name]=m;loader.exec_module(m);return m

def seed_previous_owner(warm_path,source,sid):
 w=load(Path(warm_path),'previous_owner');w.now=lambda:1000.
 o=w.Supervisor(['--resume',sid],'/bin/false')
 try:
  o._handle_event({'kind':'event','channel':o.channel,'event':'session-start','session_id':sid,'transcript_path':source})
  o._handle_event({'kind':'event','channel':o.channel,'event':'stop','session_id':sid,'transcript_path':source,'stop_hook_active':False})
 finally:o.cleanup()

class RestartIdle(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory(prefix='idle-restart-');self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name);(self.root/'run').mkdir();self.project=self.root/'projects/sample';self.project.mkdir(parents=True)
  self.source=self.project/(SID+'.jsonl');self.rows=[{'type':'user','uuid':'u1','parentUuid':None,'sessionId':SID,'timestamp':'1970-01-01T00:15:00Z','message':{'role':'user','content':[{'type':'text','text':'synthetic request'}]}},{'type':'assistant','uuid':'a1','parentUuid':'u1','sessionId':SID,'timestamp':'1970-01-01T00:15:50Z','message':{'role':'assistant','stop_reason':'end_turn','usage':{'input_tokens':12000},'content':[{'type':'text','text':'x'*40000}]}}]
  self.write_rows()
  self.env={'HOME':str(self.root/'home'),'XDG_RUNTIME_DIR':str(self.root/'run'),'XDG_STATE_HOME':str(self.root/'state'),'XDG_CONFIG_HOME':str(self.root/'config'),'CLAUDE_PROJECTS_DIR':str(self.root/'projects'),'CLAUDE_IDLE_COMPACT_CEILING_TOKENS':'5000','CLAUDE_IDLE_COMPACT_HARNESS_TOKENS':'1000','CLAUDE_IDLE_COMPACT_FIXED_OVERHEAD_TOKENS':'1000','CLAUDE_WARM_TEST':'1','HERDR_ENV':'0'}
  self.patch=mock.patch.dict(os.environ,self.env);self.patch.start();self.addCleanup(self.patch.stop)
  # The old constructor and real owner Stop run in a separate process. Its
  # actual PID has exited before the replacement validates the checkpoint.
  code="import runpy; m=runpy.run_path(%r); m['seed_previous_owner'](%r,%r,%r)"%(str(Path(__file__).resolve()),str(WARM),str(self.source),SID)
  subprocess.run([sys.executable,'-c',code],env={**os.environ,**self.env},check=True,timeout=15,capture_output=True)
  self.w=load(WARM,'restart_warm_'+uuid.uuid4().hex);self.w.CACHE_WINDOW_COMPACT_SECONDS=3300;self.clock=2000.;self.w.now=lambda:self.clock
  self.settings=load(SETTINGS,'restart_settings_'+uuid.uuid4().hex);self.addCleanup(mock.patch.stopall)
  mock.patch.object(self.settings.time,'time',side_effect=lambda:self.clock).start()
  self.mail=load(MAIL,'restart_mail_'+uuid.uuid4().hex)
  self.owner=self.w.Supervisor(['--resume',SID],'/bin/false');self.addCleanup(self.owner.cleanup)
  self.engine=types.SimpleNamespace(load_records=lambda p:[json.loads(v) for v in p.read_text().splitlines()],parent_chain=lambda rows:[r['uuid'] for r in rows if r.get('uuid')],load_pins=lambda s:[],load_facts=lambda s:[],index_fold=mock.Mock(return_value=types.SimpleNamespace(ok=False,reason='synthetic-refusal',report={})))
 def write_rows(self):self.source.write_text(''.join(json.dumps(r)+'\n' for r in self.rows))
 def prepare(self):return self.settings.startup_compact(self.owner,self.engine,strategy='index')
 def bind_and_ready(self):
  o=self.owner;o._handle_event({'kind':'event','channel':o.channel,'event':'session-start','session_id':SID,'transcript_path':str(self.source)})
  o.mailcortex_startup_pending=True;o.mailcortex_startup_idle_at=None;o.screen_state='idle';o.screen_classifier.feed('❯ \r\n'.encode());o._pty_still_owned=lambda:True;o.pid=os.getpid();o._read_snapshot=lambda:({},None)
  tree=ast.parse(MAIL.read_text());ns={'warm':self.w,'gate_blocked':self.mail.gate_blocked,'pending_terminal':lambda owner:False}
  for name in ('_mailcortex_classify_screen','_mailcortex_finish_startup'):
   fn=next(n for n in ast.walk(tree) if isinstance(n,ast.FunctionDef) and n.name==name);exec(compile(ast.Module(body=[fn],type_ignores=[]),str(MAIL),'exec'),ns);setattr(o,name,types.MethodType(ns[name],o))
  o._mailcortex_finish_startup();return o
 def checkpoint(self):return self.owner._main_idle_checkpoint_path(SID)
 def change_checkpoint(self,change):
  p=self.checkpoint();d=json.loads(p.read_text());change(d);p.write_text(json.dumps(d));p.chmod(0o600)
 def test_same_session_restart_retains_original_future_deadline(self):
  self.assertEqual(self.prepare(),'warm');o=self.bind_and_ready();self.assertTrue(o.dirty);self.assertEqual(o.last_normal_stop,1000.);self.assertEqual(o.completed_turn_epoch,1);self.assertEqual(o.timer_deadline,4300.);self.assertEqual(o.status,'idle');self.assertIsNone(self.mail.admission_refusal_reason(o));self.engine.index_fold.assert_not_called()
  self.clock=4300.;self.assertTrue(o._idle_compaction_pending());self.assertEqual(self.mail.admission_refusal_reason(o),'idle-compaction-due');self.assertEqual(o.timer_deadline,4300.)
 def test_background_completion_metadata_cannot_slide_restored_deadline(self):
  self.rows.append({'type':'system','subtype':'stop_hook_summary','sessionId':SID,'timestamp':'1970-01-01T00:30:00Z','hookEventName':'SubagentStop'});self.write_rows();self.assertEqual(self.prepare(),'warm');self.assertEqual(self.bind_and_ready().timer_deadline,4300.)
 def test_new_main_record_invalidates_previous_idle_epoch(self):
  self.rows.append({'type':'user','uuid':'u2','parentUuid':'a1','sessionId':SID,'timestamp':'1970-01-01T00:30:00Z','message':{'role':'user','content':'new real turn'}});self.write_rows();self.assertEqual(self.prepare(),'failed')
 def test_real_human_draft_invalidates_previous_checkpoint(self):
  self.assertEqual(self.prepare(),'warm');o=self.bind_and_ready();o._record_input_observations(o.input_classifier.feed(b'new human draft'));self.assertIsNone(json.loads(self.checkpoint().read_text())['main_idle'])
 def test_plain_terminal_exit_cannot_masquerade_as_administrative_intent(self):
  self.assertEqual(self.prepare(),'warm');o=self.bind_and_ready();o._record_input_observations(o.input_classifier.feed(b'/exit\r'));self.assertIsNone(json.loads(self.checkpoint().read_text())['main_idle'])
 def test_real_prompt_submission_invalidates_previous_checkpoint(self):
  self.assertEqual(self.prepare(),'warm');o=self.bind_and_ready();o._handle_event({'kind':'event','channel':o.channel,'event':'user-prompt-submit','session_id':SID});self.assertIsNone(json.loads(self.checkpoint().read_text())['main_idle'])
 def test_warm_large_without_main_checkpoint_is_blocked(self):
  self.checkpoint().unlink();self.assertEqual(self.prepare(),'failed');self.engine.index_fold.assert_not_called()
 def test_other_session_checkpoint_is_not_inherited(self):
  self.change_checkpoint(lambda d:d['main_idle'].update(session_id=str(uuid.uuid4())));self.assertEqual(self.prepare(),'failed')
 def test_changed_source_prefix_is_not_trusted(self):
  self.rows[0]['message']['content'][0]['text']='changed';self.write_rows();self.assertEqual(self.prepare(),'failed')
 def test_nonfinite_and_future_anchors_refuse(self):
  p=self.checkpoint();original=p.read_bytes()
  for value in (float('nan'),float('inf'),3000.,True):
   with self.subTest(value=value):
    p.write_bytes(original);self.change_checkpoint(lambda d:d['main_idle'].update(anchor=value));self.assertEqual(self.prepare(),'failed')
 def test_live_previous_owner_cannot_be_reused(self):
  self.change_checkpoint(lambda d:d.update(supervisor_pid=os.getpid()));self.assertEqual(self.prepare(),'failed')
 def test_nonprivate_checkpoint_refuses(self):
  self.checkpoint().chmod(0o644);self.assertEqual(self.prepare(),'failed')
 def test_small_history_remains_usable_without_checkpoint(self):
  self.checkpoint().unlink();self.rows[1]['message']['content'][0]['text']='small';self.write_rows();self.assertEqual(self.prepare(),'small');self.assertIsNone(self.owner.startup_idle_boundary)
 def test_cold_failure_never_launches_or_admits(self):
  self.clock=5000.;self.owner._compaction_workdir=lambda:self.root/'work';(self.root/'work').mkdir();self.assertEqual(self.prepare(),'failed');self.owner.launch=mock.Mock(side_effect=AssertionError("native launch attempted"))
  with mock.patch.object(self.w,'_compaction_settings_module',return_value=self.settings),mock.patch.object(self.w,'_offline_compact_module',return_value=self.engine):self.assertEqual(self.owner.run(),75)
  self.owner.launch.assert_not_called();self.owner.status='idle';self.assertEqual(self.mail.admission_refusal_reason(self.owner),'startup-preparation-blocked')
 def test_failed_startup_records_exact_refusal_for_nurse_joy(self):
  self.checkpoint().unlink();self.owner.herdr.agent='Opus';self.owner.launch=mock.Mock(side_effect=AssertionError('native launch attempted'))
  with mock.patch.object(self.w,'_compaction_settings_module',return_value=self.settings),mock.patch.object(self.w,'_offline_compact_module',return_value=self.engine):self.assertEqual(self.owner.run(),75)
  path=self.owner.state_root/'last-refusal.Opus.json';self.assertTrue(path.exists(),'startup refusal must reach Nurse Joy')
  record=json.loads(path.read_text());self.assertEqual(record['schema'],'claude.startup-refusal.v1');self.assertEqual(record['session_id'],SID);self.assertEqual(record['reason'],'main-idle-continuity-unverified');self.assertEqual(record['exit_code'],75);self.assertEqual(record['label'],'Opus');self.assertEqual(path.stat().st_mode & 0o777,0o600)
  self.owner.launch.assert_not_called()
 def test_preparation_exception_never_launches(self):
  self.owner.launch=mock.Mock(side_effect=AssertionError("native launch attempted"));bad=types.SimpleNamespace(startup_compact=mock.Mock(side_effect=ValueError('synthetic')))
  with mock.patch.object(self.w,'_compaction_settings_module',return_value=bad):self.assertEqual(self.owner.run(),75)
  self.owner.launch.assert_not_called()
 def test_missing_preparation_capability_never_launches_resume(self):
  self.owner.launch=mock.Mock(side_effect=AssertionError("native launch attempted"))
  with mock.patch.object(self.w,'_compaction_settings_module',return_value=None):self.assertEqual(self.owner.run(),75)
  self.owner.launch.assert_not_called()
 def test_missing_engine_refuses_resume(self):self.assertEqual(self.settings.startup_compact(self.owner,None,strategy='index'),'preparation-unavailable')
 def test_unsupported_startup_strategy_does_not_force_another_engine(self):
  self.clock=5000.;self.assertEqual(self.settings.startup_compact(self.owner,self.engine,strategy='page'),'failed');self.engine.index_fold.assert_not_called()
 def test_gate_clock_survives_turn_compaction_and_new_session_and_stays_tolerated(self):
  o=self.owner;o.transcript_path=self.source;o.session_id=SID;self.clock=2000.
  o._handle_event({'kind':'event','channel':o.channel,'event':'session-start','session_id':SID,'transcript_path':str(self.source)})
  o._record_transcript_observation('unknown',gate_blocked=True,record_type='future-turn-record')
  self.assertTrue(o.transcript_gate_active());self.assertEqual(o.transcript_gate_blocked_at,2000.)
  self.clock=2100.;o._record_transcript_observation('unknown',gate_blocked=True,record_type='future-turn-record')
  self.assertEqual(o.transcript_gate_blocked_at,2000.)
  self.clock=2200.;o._handle_event({'kind':'event','channel':o.channel,'event':'stop','session_id':SID,'transcript_path':str(self.source),'stop_hook_active':False})
  self.assertTrue(o.transcript_gate_blocked);self.assertEqual(o.transcript_gate_blocked_at,2000.)
  self.clock=2300.;o._handle_event({'kind':'event','channel':o.channel,'event':'post-compact','session_id':SID})
  self.assertTrue(o.transcript_gate_blocked);self.assertEqual(o.transcript_gate_blocked_at,2000.)
  new_sid=str(uuid.uuid4());new_source=self.project/(new_sid+'.jsonl');new_source.write_text('')
  self.clock=2400.;o._handle_event({'kind':'event','channel':o.channel,'event':'session-start','session_id':new_sid,'transcript_path':str(new_source)})
  self.assertTrue(o.transcript_gate_blocked);self.assertEqual(o.transcript_gate_blocked_at,2000.)
  self.clock=2500.;o._record_transcript_observation('unknown',gate_blocked=True,record_type='future-turn-record')
  self.assertEqual(o.transcript_gate_blocked_at,2000.)
  self.clock=2000.+self.w.TRANSCRIPT_GATE_MAX_SECONDS
  self.assertFalse(o.transcript_gate_active())
  self.assertIn('future-turn-record',o.transcript_gate_tolerated_types)
  self.clock+=10;o._record_transcript_observation('unknown',gate_blocked=True,record_type='future-turn-record')
  self.assertFalse(o.transcript_gate_active())
 def test_285_bookkeeping_sequence_after_checkpoint_keeps_idle_restart_and_wake(self):
  with self.source.open('a',encoding='utf-8') as stream:
   for row in (
    {'type':'call-started','sessionId':SID,'name':'Bash','input':{'command':'true'},'toolUseId':'toolu_1','lastRowUuid':'a1','promptUuid':'u1','timestamp':'1970-01-01T00:15:55Z'},
    {'type':'declined-call','sessionId':SID,'call':{'name':'Bash','input':{'command':'true'},'message':{'role':'assistant','content':'declined'}}},
   ):stream.write(json.dumps(row)+'\n')
  self.assertEqual(self.prepare(),'warm')
  o=self.bind_and_ready();self.assertTrue(o.dirty)
  self.assertFalse(o.transcript_gate_blocked)
  self.assertIsNone(self.mail.admission_refusal_reason(o))
 def test_open_tool_call_mid_turn_keeps_wake_and_compaction_busy(self):
  o=self.bind_and_ready();start=self.source.stat().st_size
  o._handle_event({'kind':'event','channel':o.channel,'event':'user-prompt-submit','session_id':SID})
  with self.source.open('a',encoding='utf-8') as stream:
   stream.write(json.dumps({'type':'assistant','uuid':'a-long','parentUuid':'a1','sessionId':SID,'timestamp':'1970-01-01T00:15:55Z','message':{'role':'assistant','id':'msg-long','content':[{'type':'tool_use','id':'toolu_long','name':'Bash','input':{}}]}})+'\n')
   stream.write(json.dumps({'type':'call-started','sessionId':SID,'name':'Bash','input':{},'toolUseId':'toolu_long','lastRowUuid':'a-long','promptUuid':'u1','timestamp':'1970-01-01T00:15:56Z'})+'\n')
  o.transcript_offset=start;o.transcript_inode=self.source.stat().st_ino;o._tail_transcript()
  self.assertTrue(self.w.transcript_has_open_tool_use(self.source))
  self.assertTrue(o.turn_open);self.assertEqual(o.status,'active')
  self.assertEqual(self.mail.admission_refusal_reason(o),'status-active')
  self.assertEqual(self.w.compaction_busy(o),'turn-open')
  o.status='idle';o.turn_open=False
  self.assertEqual(self.w.compaction_busy(o),'tool-use-open')
if __name__=='__main__':unittest.main(verbosity=2)
