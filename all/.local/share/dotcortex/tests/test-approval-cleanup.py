#!/usr/bin/env python3
"""Isolated approval lifecycle regression checks; no live state or network."""
import copy
import datetime
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch, MagicMock

REPO=Path(__file__).resolve().parents[5]
LIB=REPO/'all/.local/lib/dotcortex'
BIN=REPO/'all/.local/bin'
def load(name,path):
    spec=importlib.util.spec_from_loader(name,importlib.machinery.SourceFileLoader(name,str(path)))
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);return module

runtime=load('cleanup_runtime',LIB/'claude_approval_runtime.py')
recall=load('cleanup_recall',LIB/'telegram_permission_recall.py')
notify=load('cleanup_notify',BIN/'approval-telegram-notify')

class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.home=Path(self.tmp.name)
        self.queue=self.home/'queue.jsonl'
        self.manifest={'coordinator_ops':{'seat_account':'fixture@example.invalid'}}
        self.env=patch.dict(os.environ,{'HOME':str(self.home),'SO_APPROVAL_MORNING_QUEUE':str(self.queue)},clear=True)
        self.env.start();self.addCleanup(self.env.stop)
        self.argv=patch.object(sys,'argv',['fixture-owner']);self.argv.start();self.addCleanup(self.argv.stop)
        self.event={'tool_name':'Bash','tool_input':{'command':'printf fixture'},'session_id':'fixture-session','cwd':'/fixture'}

    def records(self):
        with self.queue.open() as stream:return runtime._queue_read(stream)

    def enqueue(self,**changes):
        return runtime._queue_upsert(self.event|changes,'hold_timeout','presence',self.manifest)

    def test_cwd_falls_back_before_identity_history_and_context(self):
        original=copy.deepcopy(self.event)
        for cwd in (None,'relative','',42):
            with self.subTest(cwd=cwd),patch.object(runtime.os,'getcwd',return_value='/process'):
                item=self.enqueue(cwd=cwd)
                row=next(r for r in self.records() if r['id']==item)
                self.assertEqual(row['cwd'],'/process')
                self.assertEqual(row['request']['cwd'],'/process')
                self.assertIn(row['request'],row['requests'])
        self.assertEqual(self.event,original)
        self.assertEqual(len(self.records()),1)

    def test_removed_process_directory_falls_back_to_absolute_home(self):
        with patch.object(runtime.os,'getcwd',side_effect=FileNotFoundError):
            item=self.enqueue(cwd=None)
        self.assertEqual(self.records()[0]['cwd'],str(self.home))
        with patch.object(runtime.os,'getcwd',side_effect=AssertionError('unexpected fallback')):
            self.enqueue()

    def test_pty_manifest_uses_same_settings_assignment_as_hook(self):
        path=self.home/'private.json';path.write_text(json.dumps(self.manifest))
        settings=self.home/'settings.json'
        settings.write_text(json.dumps({'hooks':{'PermissionRequest':[{'hooks':[{'command':'SO_APPROVAL_KIKIN_MANIFEST=$HOME/private.json claude-hook-permission-request-kikin'}]}]}}))
        for args in (['owner','--settings='+str(settings)],['owner','--settings',str(settings)]):
            with patch.object(runtime.sys,'argv',args):
                manifest=runtime._runtime_manifest()
                self.assertEqual(runtime._queue_identity({},manifest)[0],'fixture@example.invalid')
                self.assertEqual(runtime._queue_identity({}, {})[0],'fixture@example.invalid')

    def test_missing_manifest_uses_private_seat_binding_and_guard_log(self):
        with patch.dict(os.environ,{'SO_APPROVAL_QUEUE_SEAT':'fixture@example.invalid'}):
            self.assertEqual(runtime._queue_identity({}, {})[0],'fixture@example.invalid')
            runtime._queue_upsert(self.event,'hold_timeout','hold_timeout',{})
        self.assertEqual(self.records()[0]['seat'],'fixture@example.invalid')
        log=self.home/'.local/state/dotcortex/approval-guard.jsonl'
        self.assertIn('private-binding',json.loads(log.read_text().splitlines()[0])['event'])
        # Without the private binding, the account's own journal is the recovery
        # identity: one unambiguous recorded seat, never a home path.
        self.assertEqual(runtime._queue_identity({}, {})[0],'fixture@example.invalid')
        self.assertIn('own-journal',json.loads(log.read_text().splitlines()[-1])['event'])
        self.assertNotEqual(self.records()[0]['seat'],str(self.home))
        self.queue.unlink()
        with self.assertRaisesRegex(ValueError,'seat unavailable'):runtime._queue_identity({}, {})

    def test_ambiguous_settings_manifest_refuses_instead_of_guessing(self):
        paths=[]
        for n in (1,2):
            path=self.home/f'settings{n}.json'
            path.write_text(json.dumps({'hooks':{'PermissionRequest':[{'hooks':[{'command':f'SO_APPROVAL_KIKIN_MANIFEST=/fixture/{n}.json hook'}]}]}}))
            paths.append(str(path))
        with patch.object(runtime.sys,'argv',['owner','--settings',paths[0],'--settings',paths[1]]):
            with self.assertRaisesRegex(ValueError,'ambiguous'):runtime._runtime_manifest()

    def test_repair_backups_exact_bytes_updates_attached_request_and_is_idempotent(self):
        first=self.enqueue()
        data=json.loads(self.queue.read_text())
        data.update(cwd=None,seat=str(self.home));data['request']['cwd']=None
        data['requests']=[copy.deepcopy(data['request'])]
        raw=json.dumps(data)+'\n';self.queue.write_text(raw)
        result=runtime._queue_repair(self.home,'fixture@example.invalid')
        self.assertEqual(result['changed'],1)
        backup=Path(result['backup'])
        self.assertEqual(backup.read_text(),raw);self.assertEqual(backup.stat().st_mode&0o777,0o600)
        row=self.records()[0]
        self.assertEqual((row['id'],row['cwd'],row['seat']),(first,str(self.home),'fixture@example.invalid'))
        self.assertEqual(row['request']['cwd'],str(self.home));self.assertIn(row['request'],row['requests'])
        repaired=self.queue.read_bytes()
        self.assertEqual(runtime._queue_repair(self.home,'fixture@example.invalid'),{'changed':0,'backup':None})
        self.assertEqual(self.queue.read_bytes(),repaired)

    def test_bad_repair_input_fails_before_backup_or_rewrite(self):
        self.queue.write_text('{bad}\n');before=self.queue.read_bytes()
        with self.assertRaises(ValueError):runtime._queue_repair(self.home,'fixture@example.invalid')
        self.assertEqual(self.queue.read_bytes(),before)
        self.assertEqual(list(self.home.glob('*.backup-*')),[])

    def test_hold_outcomes_cleanup_after_unlock_and_not_on_telegram_answer(self):
        for outcome in ('timeout','away_flag','unavailable','allow','deny'):
            with self.subTest(outcome=outcome):
                item=runtime._queue_upsert(self.event|{'session_id':outcome},'floor','presence',self.manifest,status='held')
                nonce=runtime._queue_begin_hold(item,self.manifest)
                def cleaned(row,reason):
                    # Taking the real lock proves delivery is outside it.
                    with runtime._morning_queue_file():pass
                    self.assertNotIn('hold_nonce',row)
                with patch.object(runtime,'_telegram_outcome',side_effect=cleaned) as cleanup:
                    self.assertTrue(runtime._finish_hold(item,nonce,outcome))
                    cleanup.assert_called_once()
        item=runtime._queue_upsert(self.event,'floor','presence',self.manifest,status='held')
        nonce=runtime._queue_begin_hold(item,self.manifest)
        runtime._queue_update(item,lambda row:row.update(hold_answer='deny'))
        with patch.object(runtime,'_telegram_outcome') as cleanup:
            runtime._finish_hold(item,nonce,'deny');cleanup.assert_not_called()

    def test_resolve_held_from_desk_and_sweep_expired_hold_cleanup(self):
        item=runtime._queue_upsert(self.event,'floor','presence',self.manifest,status='held')
        nonce=runtime._queue_begin_hold(item,self.manifest)
        with patch.object(runtime,'_telegram_outcome') as cleanup:
            self.assertTrue(runtime._queue_resolve(item,'reviewed on Desk'))
            self.assertEqual(runtime._queue_hold_result(item,nonce),'resolved')
            cleanup.assert_called_once()
        item=runtime._queue_upsert(self.event,'floor','presence',self.manifest,status='held')
        runtime._queue_begin_hold(item,self.manifest)
        runtime._queue_update(item,lambda row:row.update(hold_deadline=0))
        with patch.object(runtime,'_telegram_outcome') as cleanup:
            runtime._queue_sweep();cleanup.assert_called_once()
            self.assertEqual(cleanup.call_args.args[1],'hold_timeout')

    def notifier_env(self):
        # Synthetic transport values, assembled to avoid real identifiers.
        return {'APPROVAL_TELEGRAM_BOT_TOKEN':str(1)+':SYNTHETIC',
                'APPROVAL_TELEGRAM_CHAT_ID':str(1),
                'APPROVAL_TELEGRAM_API_BASE':'https://example.invalid'}

    def test_notifier_records_exact_returned_id_and_escapes_markdown(self):
        response=MagicMock();response.__enter__.return_value.read.return_value=b'{"ok":true,"result":{"message_id":7}}'
        message={'schema':'dotcortex.approval.notification.v1','request_sha':'a'*16,'queued':True}
        with patch.dict(os.environ,self.notifier_env()),patch.object(notify.sys,'stdin',io.StringIO(json.dumps(message))),patch.object(notify.urllib.request,'urlopen',return_value=response) as send:
            self.assertEqual(notify.main(),0)
            body=json.loads(send.call_args.args[0].data)
            self.assertEqual(body['parse_mode'],'MarkdownV2');self.assertIn('\\.',body['text'])
        receipt=json.loads((self.home/'.local/state/dotcortex/approval-telegram-receipts.jsonl').read_text())
        self.assertEqual((receipt['request_sha'],receipt['message_id']),('a'*16,7))
        self.assertNotIn('SYNTHETIC',json.dumps(receipt))

    def test_every_outcome_edits_exact_message_and_clears_inline_buttons(self):
        receipts=self.home/'.local/state/dotcortex/approval-telegram-receipts.jsonl'
        receipts.parent.mkdir(parents=True)
        receipts.write_text(json.dumps({'request_sha':'a'*16,'message_id':7,'bot_key':hashlib.sha256((str(1)+':SYNTHETIC:'+str(1)).encode()).hexdigest()})+'\n')
        for outcome in ('hold_timeout','away_flag','hold_unavailable','resolved'):
            with self.subTest(outcome=outcome),patch.dict(os.environ,self.notifier_env()),patch.object(recall,'_call',return_value={'ok':True}) as call,patch.object(recall,'_log'):
                self.assertTrue(recall.settle({'notification_sha':'a'*16},outcome))
                args=call.call_args.args
                self.assertEqual(args[2],'editMessageText')
                self.assertEqual(args[3]['message_id'],7)
                self.assertEqual(args[3]['reply_markup'],{'inline_keyboard':[]})
                self.assertEqual(args[3]['parse_mode'],'MarkdownV2')

    def test_cleanup_error_logs_fixed_reason_without_credentials(self):
        with patch.dict(os.environ,self.notifier_env()),patch.object(recall,'_log') as log:
            self.assertFalse(recall.settle({'notification_sha':'b'*16},'resolved'))
            self.assertNotIn('SYNTHETIC',str(log.call_args))

    def test_markdown_v2_escapes_every_reserved_character(self):
        reserved='_*[]()~`>#+-=|{}.!\\'
        self.assertEqual(recall.markdown_text(reserved),''.join('\\'+x for x in reserved))


class PtyHoldDedupTests(unittest.TestCase):
    """A PTY hold must carry and deduplicate the real request (Admiral 7741).

    Fixtures are synthetic rewrites of a real Claude Code Bash permission
    screen: the box wraps at a fixed width exactly like the renderer, so the
    parser's rejoin is pinned, and no private path enters this repo.
    """
    COMMAND=('T=/fixture/scratch; rm -rf "$T"; mkdir -p "$T" && cd /fixture/work &&'
        ' cp fixture-a.org fixture-b.org "$T"/ && cd "$T" && python3 -m py_compile'
        ' /fixture/scratch/engine.py && echo compiled')
    DESCRIPTION='Tangle the fixture engine into scratch and compile'

    def dialog_screen(self,rows,description=DESCRIPTION,heading=True,foreign=False):
        lines=[]
        if heading:
            lines+=[('Write file' if foreign else 'Bash command'),
                'Tip: auto mode handles these prompts for you',description]
        else:
            lines.append(description)
        lines.append('╌'*92)
        lines+=[' │ '+row for row in rows]
        lines+=['╌'*92," A variable in this command can't be checked before it runs",
            ' Do you want to proceed?',' ❯ 1. Yes','   2. No',' Esc to cancel · Tab to amend','']
        return '\n'.join(lines)

    def wrapped_rows(self,command=COMMAND,width=40):
        return [command[index:index+width] for index in range(0,len(command),width)]

    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.home=Path(self.tmp.name)
        self.queue=self.home/'queue.jsonl'
        self.manifest={'coordinator_ops':{'seat_account':'fixture@example.invalid'}}
        self.env=patch.dict(os.environ,{'HOME':str(self.home),'SO_APPROVAL_MORNING_QUEUE':str(self.queue)},clear=True)
        self.env.start();self.addCleanup(self.env.stop)
        self.argv=patch.object(sys,'argv',['fixture-owner']);self.argv.start();self.addCleanup(self.argv.stop)

    def records(self):
        with self.queue.open() as stream:return runtime._queue_read(stream)

    def hook_event(self,**extra):
        return {'tool_name':'Bash','tool_input':{'command':self.COMMAND,'description':self.DESCRIPTION},
            'cwd':'/fixture','session_id':'fixture-session',**extra}

    def pty_event(self,screen,**extra):
        return {'hook_event_name':'PermissionRequest','hold_pty':True,'tool_name':'PTYPermission',
            'cwd':'/fixture','session_id':'fixture-session','profile':'claude-code','prompt_identity':'digest@7',
            'tool_input':{'profile':'claude-code','prompt_identity':'digest@7','screen_text':screen,
                'session_id':'fixture-session'},**extra}

    def test_dialog_fallback_recovers_tool_command_and_intent(self):
        screen=self.dialog_screen(self.wrapped_rows())
        parsed=runtime._parse_permission_dialog(screen)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed['tool'],'Bash')
        self.assertEqual(parsed['command'],self.COMMAND)
        self.assertEqual(parsed['description'],self.DESCRIPTION)
        self.assertIn(self.COMMAND,parsed['variants'])
        self.assertIn(' '.join(self.wrapped_rows()),parsed['variants'])
        # Heading scrolled off: the description still sits directly above the rule.
        headingless=runtime._parse_permission_dialog(self.dialog_screen(self.wrapped_rows(),heading=False))
        self.assertEqual((headingless['tool'],headingless['description']),('Bash',self.DESCRIPTION))
        # Unknown dialog shapes and boxless screens are never guessed.
        self.assertIsNone(runtime._parse_permission_dialog(self.dialog_screen(self.wrapped_rows(),foreign=True)))
        self.assertIsNone(runtime._parse_permission_dialog('rm OLD\nDo you want to proceed?\nEsc to cancel'))

    def test_pty_hold_then_same_command_succeeding_resolves_the_item(self):
        item=runtime._queue_pty_hold(self.pty_event(self.dialog_screen(self.wrapped_rows())),
            'hold_timeout','hold_timeout',self.manifest)
        row=next(r for r in self.records() if r['id']==item)
        self.assertEqual((row['tool'],row['command'],row['intent'],row['status']),
            ('Bash',self.COMMAND,self.DESCRIPTION,'open'))
        self.assertIn('screen_text',row['request'])
        with patch.object(runtime,'_telegram_outcome') as cleanup:
            self.assertEqual(runtime._queue_live_allow(self.hook_event(hook_event_name='PostToolUse'),self.manifest),[item])
            cleanup.assert_called_once();self.assertEqual(cleanup.call_args.args[1],'done_by_another_route')
        self.assertEqual(self.records()[0]['status'],'resolved')

    def test_hook_and_pty_items_for_one_request_render_as_one_card(self):
        hook=runtime._queue_upsert(self.hook_event(),'floor','presence',self.manifest)
        pty=runtime._queue_pty_hold(self.pty_event(self.dialog_screen(self.wrapped_rows())),
            'hold_timeout','hold_timeout',self.manifest)
        self.assertEqual(hook,pty)
        rows=self.records()
        self.assertEqual(len(rows),1)
        row=rows[0]
        self.assertEqual(row['count'],2)
        self.assertEqual((row['tool'],row['command'],row['intent']),('Bash',self.COMMAND,self.DESCRIPTION))
        self.assertEqual(sorted(row['pty_hold']),['hold_started','profile','prompt_identity','screen_text_snippet'])
        self.assertEqual(len(row['requests']),2)

    def test_unparseable_hold_keeps_the_legacy_shape(self):
        screen='rm OLD\nDo you want to proceed?\nEsc to cancel'
        item=runtime._queue_pty_hold(self.pty_event(screen),'hold_timeout','hold_timeout',self.manifest)
        row=next(r for r in self.records() if r['id']==item)
        self.assertEqual(row['tool'],'PTYPermission')
        self.assertIn('screen_text',row['request']['tool_input'])

    def test_sweep_resolves_a_request_the_session_has_since_allowed(self):
        item=runtime._queue_upsert(self.hook_event(),'floor','presence',self.manifest)
        row=next(r for r in self.records() if r['id']==item)
        sha=runtime._request_sha('Bash','/fixture',{'command':self.COMMAND,'description':self.DESCRIPTION})[:12]
        log=self.home/'.local/state/dotcortex/claude-approval-kikin.jsonl'
        log.parent.mkdir(parents=True)
        def append(ts):
            with log.open('a') as stream:
                stream.write(json.dumps({'ts':ts,'session':'fixture-session','tool':'Bash',
                    'decision':'allow','reason':'decider_allow','input_sha':sha})+'\n')
        started=datetime.datetime.fromisoformat(row['first_seen'])
        day=datetime.timedelta(days=1)
        append((started-day).isoformat())
        self.assertIsNone(runtime._queue_obsolete_reason(row))
        append((started+day).isoformat())
        self.assertEqual(runtime._queue_obsolete_reason(row),'done by another route')
        with patch.object(runtime,'_telegram_outcome') as cleanup:
            self.assertEqual(runtime._queue_sweep(),[item])
            self.assertEqual(cleanup.call_args.args[1],'done_by_another_route')
        self.assertEqual(self.records()[0]['status'],'obsolete')

    def legacy_item(self,identifier,screen,session='fixture-session',first_seen='2026-10-17T00:00:00+00:00'):
        return {'schema':'dotcortex.approval.queue.v2','id':identifier,'seat':'fixture@example.invalid',
            'count':1,'first_seen':first_seen,'last_seen':first_seen,'command_hashes':[],'requests':[],
            'context':{},'timestamp':first_seen,'tool':'PTYPermission','command':'','cwd':'/fixture',
            'session':session,'intent':'','reason':'hold_timeout','away_reason':'hold_timeout','status':'open',
            'request':{'hook_event_name':'PermissionRequest','hold_pty':True,'tool_name':'PTYPermission',
                'cwd':'/fixture','session_id':session,'prompt_identity':'digest@'+identifier[:4],
                'profile':'claude-code','tool_input':{'profile':'claude-code',
                    'prompt_identity':'digest@'+identifier[:4],'screen_text':screen,'session_id':session}}}

    def test_repair_recovers_resolves_and_is_idempotent_on_a_scratch_queue(self):
        repo=self.home/'repo';repo.mkdir()
        def git(*args):subprocess.run(['git','-C',str(repo),*args],stdin=subprocess.DEVNULL,
            capture_output=True,timeout=30,check=True)
        git('init','-b','master');git('config','user.name','YOUR_TEST_USER');git('config','user.email','YOUR_USER@YOUR_HOST.helm')
        (repo/'fixture.org').write_text('synthetic');git('add','--','fixture.org');git('commit','-m','fixture')
        git('branch','fixture-feature');git('merge','--no-ff','-q','-m','Fixture merge','fixture-feature')
        merge_command=f'cd {repo} && git merge --no-ff -q -m "Fixture merge" fixture-feature && git log --oneline -1'
        sha=hashlib.sha256(json.dumps({'command':self.COMMAND,'description':self.DESCRIPTION},
            sort_keys=True,default=str).encode()).hexdigest()[:12]
        log=self.home/'kikin.jsonl'
        log.write_text(json.dumps({'ts':'2026-10-18T00:00:00+00:00','session':'fixture-session','tool':'Bash',
            'decision':'allow','reason':'decider_allow','input_sha':sha})+'\n')
        items=[self.legacy_item('a'*24,self.dialog_screen(self.wrapped_rows())),
            self.legacy_item('b'*24,'mystery dialog\nDo you want to proceed?\nEsc to cancel'),
            self.legacy_item('c'*24,self.dialog_screen(self.wrapped_rows(command=merge_command,width=40)))]
        original=''.join(json.dumps(item)+'\n' for item in items)
        with patch.dict(os.environ,{'SO_APPROVAL_KIKIN_LOG':str(log)}):
            self.queue.write_text(original)
            result=runtime._queue_repair_pty()
            second=runtime._queue_repair_pty()
        self.assertEqual(result['changed'],4)
        self.assertEqual(second['changed'],0);self.assertIsNone(second['backup'])
        backup=Path(result['backup'])
        self.assertEqual(backup.read_text(),original)
        self.assertEqual(backup.stat().st_mode&0o777,0o600)
        report={entry['id']:entry for entry in result['items']}
        self.assertEqual(report['a'*24]['resolved'],'done by another route')
        self.assertFalse(report['b'*24]['parsed'])
        self.assertEqual(report['c'*24]['resolved'],'merge landed by another route')
        rows={row['id']:row for row in self.records()}
        self.assertEqual(rows['a'*24]['status'],'obsolete')
        self.assertEqual(rows['a'*24]['command'],self.COMMAND)
        self.assertEqual(rows['b'*24]['status'],'open')
        self.assertEqual(rows['c'*24]['status'],'obsolete')

class QueueCompactionTests(unittest.TestCase):
    """The journal folds to its latest revision per id, archived and verified first."""
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.home=Path(self.tmp.name)
        self.queue=self.home/'state'/'queue.jsonl'
        self.queue.parent.mkdir()
        self.env=patch.dict(os.environ,{'HOME':str(self.home),'SO_APPROVAL_MORNING_QUEUE':str(self.queue),
            'CLAUDE_IDLE_GUARD_LOG':str(self.home/'guard.jsonl')},clear=True)
        self.env.start();self.addCleanup(self.env.stop)

    def row(self,ident,revision,status='open',pad=0):
        return {'schema':'dotcortex.approval.queue.v2','id':ident,'seat':'fixture@example.invalid','revision':revision,
            'status':status,'pad':'x'*pad}

    def write(self,rows):
        text=''.join(json.dumps(r,separators=(',',':'))+'\n' for r in rows)
        self.queue.write_text(text);return text

    def compact(self,threshold):
        with runtime._morning_queue_file() as stream:
            return runtime._queue_compact(stream,threshold)

    def folded(self):
        with self.queue.open() as stream:return runtime._queue_read(stream)

    def test_keeps_the_latest_revision_per_id_and_archives_the_whole_original(self):
        rows=[self.row('a',1,pad=500),self.row('b',1,pad=500),self.row('a',2,pad=500),self.row('a',3,'resolved',pad=500),self.row('b',2,pad=500)]
        original=self.write(rows)
        summary=self.compact(100)
        self.assertEqual((summary['rows_before'],summary['rows_after']),(5,2))
        left=[json.loads(l) for l in self.queue.read_text().splitlines()]
        self.assertEqual([(r['id'],r['revision'],r['status']) for r in left],[('a',3,'resolved'),('b',2,'open')])
        import gzip
        archived=gzip.open(summary['archive'],'rb').read()
        self.assertEqual(archived.decode(),original)
        self.assertEqual(hashlib.sha256(archived).hexdigest(),summary['sha256'])
        self.assertEqual(oct(Path(summary['archive']).stat().st_mode&0o777),'0o600')

    def test_open_items_survive_and_the_fold_reads_the_same(self):
        rows=[self.row('a',1),self.row('b',1),self.row('b',2,'resolved'),self.row('c',1),self.row('c',2),self.row('c',3)]
        self.write(rows);before={r['id']:(r['status'],r['revision']) for r in self.folded()}
        self.assertIsNotNone(self.compact(10))
        after={r['id']:(r['status'],r['revision']) for r in self.folded()}
        self.assertEqual(before,after)
        self.assertEqual({k for k,v in after.items() if v[0]=='open'},{'a','c'})

    def test_below_the_threshold_or_already_folded_nothing_happens(self):
        text=self.write([self.row('a',1),self.row('b',1)])
        self.assertIsNone(self.compact(10**9))
        self.assertIsNone(self.compact(10))
        self.assertEqual(self.queue.read_text(),text)
        self.assertFalse((self.queue.parent/'approval-queue-archive').exists())

    def test_unreadable_or_id_less_rows_refuse_compaction_and_change_nothing(self):
        for bad in ('not json\n',json.dumps({'tool':'legacy'})+'\n'):
            with self.subTest(bad=bad[:12]):
                text=self.write([self.row('a',1),self.row('a',2)])+bad
                self.queue.write_text(text)
                self.assertIsNone(self.compact(10))
                self.assertEqual(self.queue.read_text(),text)

    def test_archive_failure_leaves_the_journal_untouched(self):
        text=self.write([self.row('a',1),self.row('a',2)])
        with patch.object(os,'fsync',side_effect=OSError('disk')) as sync:
            with runtime._morning_queue_file() as stream:
                result=runtime._queue_compact(stream,10)
        self.assertIsNone(result);self.assertEqual(self.queue.read_text(),text)
        self.assertEqual(list((self.queue.parent/'approval-queue-archive').glob('*')),[])

    def test_a_crash_before_the_rename_leaves_the_original_whole_and_only_adds_an_archive(self):
        text=self.write([self.row('a',1),self.row('a',2),self.row('b',1)])
        with patch.object(runtime.os,'replace',side_effect=OSError('crash before rename')):
            with runtime._morning_queue_file() as stream:
                with self.assertRaises(OSError):runtime._queue_compact(stream,10)
        self.assertEqual(self.queue.read_text(),text,'the live journal is byte for byte the original')
        self.assertEqual(list(self.queue.parent.glob('*.compact-*')),[],'no temp file is left behind')
        archives=list((self.queue.parent/'approval-queue-archive').glob('queue-*.jsonl.gz'))
        self.assertEqual(len(archives),1,'a duplicate archive exists, nothing was lost')

    def test_the_archive_index_names_every_id_so_a_row_can_be_found_after_it_leaves_the_queue(self):
        self.write([self.row('a',1),self.row('b',1),self.row('a',2),self.row('c',1,'resolved'),self.row('b',2)])
        summary=self.compact(10)
        index=[json.loads(l) for l in (self.queue.parent/'approval-queue-archive'/'index.jsonl').read_text().splitlines()]
        self.assertEqual(len(index),1)
        self.assertEqual(index[0]['archive'],Path(summary['archive']).name)
        self.assertEqual(index[0]['sha256'],summary['sha256'])
        self.assertEqual(index[0]['ids'],['a','b','c'])
        self.compact(10)
        self.assertEqual(len((self.queue.parent/'approval-queue-archive'/'index.jsonl').read_text().splitlines()),1,'an already folded journal adds nothing')

    def test_a_writer_waiting_on_the_old_inode_reopens_the_replaced_file(self):
        import threading
        self.write([self.row('a',n,pad=300) for n in range(1,30)])
        inside=threading.Event();release=threading.Event();seen={}
        def holder():
            with runtime._morning_queue_file() as stream:
                inside.set();release.wait(5)
                runtime._queue_compact(stream,10)   # renames a folded file over the path while holding the old lock
        def waiter():
            inside.wait(5)
            with runtime._morning_queue_file() as stream:
                seen['rows']=len(runtime._queue_read(stream))
                runtime._queue_append(stream,self.row('z',0))
        t1=threading.Thread(target=holder);t2=threading.Thread(target=waiter);t1.start();t2.start()
        time.sleep(0.2);release.set();t1.join(10);t2.join(10)
        self.assertEqual(seen.get('rows'),1,'the waiter read the compacted file, not the unlinked one')
        ids=sorted(r['id'] for r in self.folded())
        self.assertEqual(ids,['a','z'],'the waiter append reached the live journal')

    def test_append_compacts_a_queue_over_the_limit_and_stays_under_the_collector_cap(self):
        rows=[self.row('a',n,pad=60000) for n in range(1,40)]
        self.write(rows)
        self.assertGreater(self.queue.stat().st_size,2*1024*1024)
        with runtime._morning_queue_file() as stream:
            runtime._queue_append(stream,self.row('b',0))
        size=self.queue.stat().st_size
        self.assertLess(size,runtime.QUEUE_COMPACT_BYTES);self.assertLess(size,4*1024*1024)
        ids=[(r['id'],r['revision']) for r in self.folded()]
        self.assertEqual(sorted(ids),[('a',39),('b',1)])

class QueueTornLineTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.home=Path(self.tmp.name)
        self.queue=self.home/'queue.jsonl'
        self.env=patch.dict(os.environ,{'HOME':str(self.home),'SO_APPROVAL_MORNING_QUEUE':str(self.queue)},clear=True)
        self.env.start();self.addCleanup(self.tmp.cleanup);self.addCleanup(self.env.stop)
        self.good=json.dumps({'id':'a','status':'open','revision':1})+'\n'

    def ids(self):
        with runtime._morning_queue_file() as stream:
            return [r['id'] for r in runtime._queue_read(stream)]

    def test_cut_off_last_line_is_saved_aside_and_the_queue_keeps_working(self):
        torn='{"id":"b","status":"op'
        self.queue.write_text(self.good+torn)
        with runtime._morning_queue_file() as stream:
            runtime._queue_append(stream,{'id':'c','status':'open'})
        self.assertEqual(self.ids(),['a','c'])
        self.assertEqual([p.read_text() for p in self.home.glob('queue.jsonl.torn-*')],[torn])

    def test_complete_last_line_without_newline_is_set_aside_too(self):
        tail=json.dumps({'id':'b','status':'replay_claimed','revision':1})
        self.queue.write_text(self.good+tail)
        self.assertEqual(self.ids(),['a'])
        self.assertEqual(self.queue.read_text(),self.good)
        self.assertEqual([p.read_text() for p in self.home.glob('queue.jsonl.torn-*')],[tail])

    def test_paired_records_roll_back_together(self):
        self.queue.write_text(self.good)
        real=os.write
        def full(fd,data):
            if full.calls:raise OSError(28,'No space left on device')
            full.calls+=1
            return real(fd,bytes(data[:len(data)-5]))
        full.calls=0
        with runtime._morning_queue_file() as stream:
            with patch.object(runtime.os,'write',full),self.assertRaises(OSError):
                runtime._queue_append_many(stream,{'id':'target','status':'open'},{'id':'merged','status':'obsolete'})
        self.assertEqual(self.queue.read_text(),self.good)

    def test_damage_before_the_last_line_still_fails(self):
        self.queue.write_text('{"id":"x","sta\n'+self.good)
        with self.assertRaises(ValueError):self.ids()

    def test_append_that_hits_a_full_disk_rolls_itself_back(self):
        self.queue.write_text(self.good)
        real=os.write
        def full(fd,data):
            if full.calls:raise OSError(28,'No space left on device')
            full.calls+=1
            return real(fd,bytes(data[:10]))
        full.calls=0
        with runtime._morning_queue_file() as stream:
            with patch.object(runtime.os,'write',full),self.assertRaises(OSError):
                runtime._queue_append(stream,{'id':'c','status':'open'})
        self.assertEqual(self.queue.read_text(),self.good)

if __name__=='__main__':unittest.main()
