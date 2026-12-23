#!/usr/bin/env python3
"""Synthetic requests only; no live manifest, Telegram or fleet mutation."""
import contextlib
import datetime as dt
import importlib.util
import io
import json
import os
from pathlib import Path
import selectors
import shlex
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock
import zoneinfo

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location('seat_fixture', HERE / 'test-claude-approval-unattended.py')
fixture = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(fixture)
e = fixture.e
REPO = fixture.REPO
SUBPROCESS_TIMEOUT = fixture.SUBPROCESS_TIMEOUT


class RemotePresenceTests(unittest.TestCase):
    setUp = fixture.UnattendedCoordinatorTests.setUp
    git = fixture.UnattendedCoordinatorTests.git
    loaded = fixture.UnattendedCoordinatorTests.loaded
    event = fixture.UnattendedCoordinatorTests.event

    def configure(self):
        self.stamp = self.base / 'last-seen'
        self.manifest['gate_inversion'] = {'enabled': True, 'present_refusal': 'ask'}
        self.manifest['unattended'].update(presence_file=str(self.stamp), presence_window_minutes=10,
            hold_timeout_minutes=0.001, admiral_telegram_user_id='123456')
        self.manifest['coordinator_ops']['peer_host'] = 'YOUR_PEER_HOST'
        self.manifest['classes'][0]['enabled'] = True

    def hook(self, event, hold=None):
        self.path.write_text(json.dumps(self.manifest))
        out = io.StringIO()
        env = {'SO_APPROVAL_KIKIN_MANIFEST': str(self.path), 'SO_APPROVAL_KIKIN_LOG': str(self.ledger),
               'SO_APPROVAL_MORNING_QUEUE': str(self.queue)}
        with mock.patch.dict(os.environ, env), mock.patch.object(e.sys, 'stdin', io.StringIO(json.dumps(event))), \
                contextlib.redirect_stdout(out), mock.patch.object(e, '_notify_admiral', return_value='sent'), \
                mock.patch.object(e, '_hold_admiral', return_value=hold or ('timeout', None)):
            self.assertEqual(e.main(), 0)
        return json.loads(out.getvalue())['hookSpecificOutput']['decision'] if out.getvalue().strip() else {'behavior': 'ask'}

    def idle_hook(self, event):
        self.path.write_text(json.dumps(self.manifest))
        env = os.environ.copy()
        env.update({
            'PATH': str(REPO / 'all/.local/bin') + ':' + env.get('PATH', ''),
            'SO_APPROVAL_KIKIN_MANIFEST': str(self.path),
            'CLAUDE_IDLE_CHANNEL': 'claude-' + 'a' * 32,
            'CLAUDE_IDLE_OWNER': 'emacs',
        })
        return subprocess.run(
            [str(REPO / 'all/.local/bin/claude-hook-idle-event')],
            input=json.dumps(event), env=env, capture_output=True, text=True,
            timeout=SUBPROCESS_TIMEOUT, check=False)

    @contextlib.contextmanager
    def queue_env(self):
        with mock.patch.dict(os.environ, {'SO_APPROVAL_MORNING_QUEUE': str(self.queue)}):
            yield

    def records(self):
        with self.queue.open() as file:
            return e._queue_read(file)

    def test_inert_verbs_and_plain_variables(self):
        self.configure()
        for command in ['command -v claude', 'type claude', 'which claude',
                        'readlink -f /usr/bin/claude', 'echo "XDG=$XDG_RUNTIME_DIR"',
                        'printf "%s" "${XDG_RUNTIME_DIR}"',
                        'ps aux | grep claude; echo "XDG=$XDG_RUNTIME_DIR"; ls . | grep org',
                        'command -v claude; readlink -f "$(command -v claude)"; claude --version']:
            with self.subTest(command=command):
                self.assertTrue(e._decide_request(self.event(command), self.loaded())[0])

    def test_unsafe_expansions_and_output_destinations(self):
        self.configure()
        for command in ['echo ${VAR:-$(kill 123)}', 'echo ${VAR@P}', 'echo $((1+2))',
                        'printf -v VAR text', 'echo $VAR > /outside/report',
                        'readlink -f "$(echo /outside/report)"', 'command -v "$(kill 123)"']:
            with self.subTest(command=command), mock.patch.object(e, '_decider_decide', return_value=(True, 'accepted', 0, 'allow')):
                self.assertFalse(e._decide_request(self.event(command), self.loaded())[0])

    def test_content_names_and_scratch_only_root_default(self):
        self.configure()
        self.manifest['coordinator_ops']['classes'] = {name: False for name in fixture.NAMES}
        for tool in ['Write', 'Edit', 'MultiEdit', 'NotebookEdit']:
            key = 'notebook_path' if tool == 'NotebookEdit' else 'file_path'
            for target in [self.scratch / 'athanor-evidence.md', self.repo / 'agents-example.org']:
                with self.subTest(tool=tool, target=target):
                    event = self.event('', tool_name=tool, tool_input={key: str(target),
                        'content': '# Evidence\nOPENROUTER_API_KEY is a variable NAME; no value.\n'})
                    self.assertEqual(e._decide_request(event, self.loaded()), (True, 'root_default_allow'))

    def test_write_floor_includes_git_gate_and_secrets(self):
        self.configure()
        for target in [self.repo / '.git/config', self.repo / '.env', self.scratch / 'approval-morning-queue.jsonl',
                       self.repo / 'agents-approval.org', self.repo / 'agents-hooks.org',
                       self.scratch / 'approval-presence', self.scratch / 'claude-hook-admiral-presence',
                       self.scratch / 'claude-hook-approval-inverted', self.scratch / 'claude-approval.local.json',
                       self.base / 'outside.md']:
            event = self.event('', tool_name='Write', tool_input={'file_path': str(target), 'content': 'x'})
            with self.subTest(target=target), mock.patch.object(e, '_decider_decide') as decider:
                self.assertFalse(e._decide_request(event, self.loaded())[0])
                decider.assert_not_called()

    def test_actual_credential_assignments_stay_floor(self):
        self.configure()
        for content in ['OPENROUTER_API_KEY=SYNTHETIC_VALUE_12345',
                        'OPENROUTER_API_KEY="SYNTHETIC_VALUE_12345"',
                        '{"OPENROUTER_API_KEY": "SYNTHETIC_VALUE_12345"}',
                        "{'OPENROUTER_API_KEY': 'SYNTHETIC_VALUE_12345'}"]:
            event=self.event('', tool_name='Write', tool_input={'file_path':str(self.scratch/'report.md'), 'content':content})
            with self.subTest(content=content), mock.patch.object(e, '_decider_decide') as decider:
                self.assertEqual(e._decide_request(event,self.loaded()),(False,'true_floor'))
                decider.assert_not_called()

    def test_remote_mail_copy_and_both_dispatch_shapes(self):
        self.configure()
        dispatch = 'nohup codex exec --model YOUR_MODEL --approve-for-me --skip-git-repo-check "$(cat /tmp/YOUR_SEAT/prompt.txt)" < /dev/null > /tmp/YOUR_SEAT/worker.log 2>&1 &'
        commands = [f'scp {self.prompt} YOUR_PEER_HOST:/tmp/YOUR_SEAT/report.md',
            'ssh YOUR_PEER_HOST mailcortex send --from YOUR_SEAT@YOUR_HOST.helm --to YOUR_REVIEWER@YOUR_HOST.helm --subject review-ready --body-file /tmp/YOUR_SEAT/report.md',
            'ssh YOUR_PEER_HOST ' + shlex.quote('mailcortex send --subject "review ready — café ✓" --body-file /tmp/YOUR_SEAT/report.md --print-id --to YOUR_REVIEWER@YOUR_HOST.helm --from YOUR_SEAT@YOUR_HOST.helm'),
            'ssh YOUR_PEER_HOST ' + shlex.quote('mailcortex send --from YOUR_SEAT@YOUR_HOST.helm --to YOUR_REVIEWER@YOUR_HOST.helm --subject review-ready --body-file /tmp/YOUR_SEAT/report.md --print-id 2>&1 | tail -4'),
            'ssh YOUR_PEER_HOST ' + shlex.quote(dispatch),
            'ssh YOUR_PEER_HOST ' + shlex.quote('ssh YOUR_BUILD_HOST ' + shlex.quote(dispatch))]
        with mock.patch.object(e, '_coordinator_remote_proof', return_value=True) as proof:
            for command in commands:
                with self.subTest(command=command):
                    allow, reason = e._decide_request(self.event(command), self.loaded())
                    self.assertTrue(allow, reason)
                    self.assertTrue(reason.startswith('coordinator_'), reason)
            self.assertTrue(proof.called)

    def test_heredoc_copy_mail_compound(self):
        self.configure()
        path = self.scratch / 'YOUR_SEAT-evidence.md'
        command = f"cat > {path} <<'EOF'\nOPENROUTER_API_KEY (name only)\nEOF\nscp {path} YOUR_PEER_HOST:/tmp/YOUR_SEAT/evidence.md\nssh YOUR_PEER_HOST mailcortex send --from YOUR_SEAT@YOUR_HOST.helm --to YOUR_REVIEWER@YOUR_HOST.helm --subject evidence --body-file /tmp/YOUR_SEAT/evidence.md"
        with mock.patch.object(e, '_coordinator_remote_proof', return_value=True):
            self.assertFalse(e._decide_request(self.event(command), self.loaded())[0])

    def test_remote_floor_every_position_even_with_allow_decider(self):
        self.configure()
        bad = ["ssh YOUR_PEER_HOST 'rm -rf x'", "ssh YOUR_PEER_HOST 'echo x\ncat <<EOF\nx\nEOF'",
               'ssh YOUR_PEER_HOST mailcortex send --from SOMEONE_ELSE@YOUR_HOST.helm --to X@Y.helm --subject x --body-file /tmp/YOUR_SEAT/x.md',
               f'scp {self.prompt} YOUR_PEER_HOST:/tmp/OTHER_SEAT/x.md',
               f'scp {self.prompt} YOUR_PEER_HOST:/tmp/YOUR_SEAT/.git/config']
        with mock.patch.object(e, '_decider_decide', return_value=(True, 'accepted', 0, 'allow')) as decider, \
                mock.patch.object(e, '_coordinator_remote_proof', return_value=True):
            for command in bad:
                for compound in [command, 'true; ' + command, command + '; true']:
                    self.assertFalse(e._decide_request(self.event(compound), self.loaded())[0], compound)
            decider.assert_not_called()

    def test_presence_quiet_fresh_stale_flag_and_missing_daytime(self):
        self.configure()
        self.manifest['unattended']['quiet_hours']['enabled'] = True
        now = dt.datetime(2026, 1, 2, 14, tzinfo=dt.timezone.utc)
        self.stamp.touch()
        os.utime(self.stamp, (now.timestamp(), now.timestamp()))
        self.assertEqual(e._away_status(self.loaded(), now=now), (False, 'presence'))
        os.utime(self.stamp, (now.timestamp()-1201, now.timestamp()-1201))
        self.assertEqual(e._away_status(self.loaded(), now=now), (True, 'away'))
        self.stamp.unlink()
        self.assertEqual(e._away_status(self.loaded(), now=now + dt.timedelta(hours=12)), (True, 'away'))
        self.stamp.touch()
        self.flag.touch()
        self.assertEqual(e._away_status(self.loaded(), now=now), (True, 'away_flag'))

    def test_authenticated_telegram_verdict_refreshes_presence(self):
        self.configure()
        self.stamp.unlink()
        self.path.write_text(json.dumps(self.manifest))
        sender = self.manifest['unattended']['admiral_telegram_user_id']
        payload = {'id': 'synthetic-item', 'nonce': 'synthetic-nonce',
                   'behavior': 'allow', 'sender': sender}
        env = {'SO_APPROVAL_KIKIN_MANIFEST': str(self.path),
               'SO_APPROVAL_MORNING_QUEUE': str(self.queue)}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(e.sys, 'stdin', io.StringIO(json.dumps(payload))), \
                mock.patch.object(e, '_queue_answer', return_value=True):
            self.assertEqual(e.verdict_main(), 0)
        self.assertTrue(self.stamp.exists())

    def test_present_hold_timeout_queues_and_note_has_id(self):
        # idle-is-idle (2026-12-11): the Desk never depends on the PTY
        # owner's screen reader. When the Admiral is present the gate still
        # returns the NATIVE ask (no decision output; the harness relay shows
        # the prompt exactly as today), but it files the held request on the
        # Desk AT ONCE, carrying its reason, a hold nonce and a deadline.
        # The PTY owner's hold timeout (claude-warm; covered by
        # test-approval-pty-hold.py) then only declines an item already on
        # the Desk.
        self.configure()
        self.stamp.touch()
        self.manifest['unattended'].pop('hold_notify_argv', None)
        result = self.hook(self.event('rm report'))
        self.assertEqual(result['behavior'], 'ask')
        self.assertTrue(self.queue.exists(),
                        'ask must file the held request on the Desk at once')
        records = self.records()
        self.assertEqual(len(records), 1)
        item = records[0]
        self.assertEqual(item['status'], 'held')
        self.assertTrue(item.get('reason'), 'the held Desk item carries its reason')
        self.assertRegex(item.get('hold_nonce') or '', r'^[0-9a-f]{32}$')
        self.assertGreater(item.get('hold_deadline', 0), time.time())
        self.assertTrue(item.get('away_reason'))

    def test_later_policy_allow_resolves_same_request(self):
        self.configure()
        self.flag.touch()
        request = self.event('make test', tool_input={'command': 'make test', 'description': 'verify build'})
        self.manifest['gate_inversion']['enabled'] = False
        self.hook(request)
        self.flag.unlink()
        self.manifest['gate_inversion']['enabled'] = True
        self.assertEqual(self.hook(request)['behavior'], 'allow')
        self.assertEqual(self.records()[0]['status'], 'resolved')
        self.assertTrue(self.records()[0]['resolution'].startswith('approved live at '))
        self.assertEqual(json.loads(self.ledger.read_text().splitlines()[-1])['decision'], 'allow')

    def test_queue_dedupe_by_hash_intent_and_seat(self):
        self.configure()
        with self.queue_env():
            a = self.event('command-one', approval_intent='deliver evidence')
            b = self.event('command-two', approval_intent='deliver evidence')
            first = e._queue_upsert(a, 'true_floor', 'away_flag', self.loaded())
            second = e._queue_upsert(a, 'true_floor', 'away_flag', self.loaded())
            third = e._queue_upsert(b, 'true_floor', 'away_flag', self.loaded())
            self.assertEqual(first, second)
            self.assertEqual(first, third)
            records = self.records()
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]['count'], 3)
            self.assertEqual(records[0]['intent'], 'deliver evidence')
            self.assertLessEqual(records[0]['first_seen'], records[0]['last_seen'])
            other = self.loaded(); other['coordinator_ops']['seat_account'] = 'OTHER_SEAT@YOUR_HOST.helm'
            self.assertNotEqual(e._queue_upsert(a, 'true_floor', 'away_flag', other), first)

    def test_queue_resolution_and_automatic_same_intent(self):
        self.configure()
        with self.queue_env():
            request = self.event('old', approval_intent='deliver evidence')
            item = e._queue_upsert(request, 'true_floor', 'away_flag', self.loaded())
            e._queue_resolve(item, 'sent via reviewed local mail')
            self.assertEqual(self.records()[0]['status'], 'resolved')
            self.assertEqual(e._queue_live_allow(self.event('new', approval_intent='deliver evidence'), self.loaded()), [])
            item = e._queue_upsert(request, 'true_floor', 'away_flag', self.loaded())
            self.assertEqual(e._queue_live_allow(self.event('new', approval_intent='deliver evidence'), self.loaded()), [item])
            self.assertEqual(self.records()[-1]['status'], 'resolved')

    def test_sweep_missing_worktree_and_uncertain_items(self):
        self.configure()
        with self.queue_env():
            gone = self.event('old', cwd=str(self.base / 'DotCortex-wt-test/gone'))
            gone['approval_context'] = {'worktree': gone['cwd']}
            item = e._queue_upsert(gone, 'true_floor', 'away_flag', self.loaded())
            keep = e._queue_upsert(self.event('uncertain'), 'true_floor', 'away_flag', self.loaded())
            e._queue_sweep()
            self.assertEqual(next(x for x in self.records() if x['id'] == item)['status'], 'obsolete')
            self.assertEqual(next(x for x in self.records() if x['id'] == keep)['status'], 'open')

    def test_replay_rechecks_open_needed_confirmation_and_honours_once(self):
        self.configure()
        with self.queue_env():
            item = e._queue_upsert(self.event('unknown'), 'true_floor', 'away_flag', self.loaded())
            self.assertFalse(e._queue_claim(item, 'no-confirmation', self.loaded())[0])
            token = e._queue_confirm(item, True, 'YOUR_SESSION')
            self.assertFalse(e._queue_claim(item, token, self.loaded())[0])
            self.assertTrue(e._queue_authorize(item,'123456',self.loaded()))
            self.assertTrue(e._queue_claim(item, token, self.loaded())[0])
            self.assertFalse(e._queue_claim(item, token, self.loaded())[0])

    def test_same_intent_duplicate_cannot_replace_held_preview(self):
        self.configure()
        with self.queue_env():
            original=self.event('first command',approval_intent='deliver evidence')
            duplicate=self.event('second command',approval_intent='deliver evidence',session_id='SECOND_SESSION')
            item=e._queue_upsert(original,'true_floor','presence',self.loaded(),status='held')
            nonce=e._queue_begin_hold(item,self.loaded())
            self.assertEqual(e._queue_upsert(duplicate,'true_floor','presence',self.loaded(),status='held'),item)
            record=self.records()[0]
            self.assertEqual(record['request'],original)
            self.assertEqual(record['session'],original['session_id'])
            self.assertEqual(record['hold_nonce'],nonce)
            self.assertEqual(record['count'],2)
            self.assertEqual(record['requests'],[original,duplicate])

    def test_hold_one_use_authenticated_callback_and_timeout(self):
        self.configure()
        self.manifest['unattended']['hold_timeout_minutes']=1
        with self.queue_env(), mock.patch.object(e.time, 'time', return_value=1000) as wall_clock:
            item = e._queue_upsert(self.event('rm report'), 'true_floor', 'presence', self.loaded(), status='held')
            nonce = e._queue_begin_hold(item, self.loaded())
            self.assertFalse(e._queue_answer(item, nonce, 'allow', '999', self.loaded()))
            self.assertTrue(e._queue_answer(item, nonce, 'allow', '123456', self.loaded()))
            self.assertFalse(e._queue_answer(item, nonce, 'deny', '123456', self.loaded()))
            self.assertEqual(e._queue_hold_result(item, nonce), 'allow')
            another = e._queue_upsert(self.event('different'), 'true_floor', 'presence', self.loaded(), status='held')
            token = e._queue_begin_hold(another, self.loaded())
            self.assertEqual(self.records()[-1]['hold_deadline'], 1060)
            wall_clock.return_value = 1060
            self.assertFalse(e._queue_answer(another, token, 'allow', '123456', self.loaded()))

    def test_hold_timeout_exact_deadline_and_queue_transition(self):
        self.configure()
        elapsed = 0.0
        sleeps = []
        def sleep(seconds):
            nonlocal elapsed
            self.assertGreater(seconds, 0)
            self.assertLessEqual(seconds, 0.05)
            # The record must stay held until the complete timeout is consumed.
            self.assertEqual(self.records()[0]['status'], 'held')
            sleeps.append(seconds)
            elapsed += seconds
        clock = SimpleNamespace(monotonic=lambda: elapsed, time=lambda: 1000 + elapsed, sleep=sleep)
        manifest = self.loaded()
        with self.queue_env(), mock.patch.object(e, 'time', clock), \
                mock.patch.object(e, '_notify_hold', return_value='sent'), \
                mock.patch.object(e, '_queue_context', return_value={}):
            result, item = e._hold_admiral(self.event('rm report'), 'true_floor', manifest)
        self.assertEqual(result, 'timeout')
        self.assertEqual(elapsed, e._hold_seconds(manifest))
        self.assertEqual(len(sleeps), 2)
        record = self.records()[0]
        self.assertEqual(record['status'], 'open')
        self.assertEqual(record['away_reason'], 'hold_timeout')
        self.assertEqual(record['id'], item)
        self.assertNotIn('hold_nonce', record)

    def test_real_hold_timeout_elapsed_and_queue_transition(self):
        self.configure()
        manifest = self.loaded()
        with self.queue_env(), mock.patch.object(e, '_notify_hold', return_value='sent'), mock.patch.object(e,'_queue_context',return_value={}):
            started = time.monotonic()
            result, item = e._hold_admiral(self.event('rm report'), 'true_floor', manifest)
            elapsed = time.monotonic()-started
            self.assertEqual(result, 'timeout')
            self.assertGreaterEqual(elapsed, e._hold_seconds(manifest))
            self.assertLess(elapsed, SUBPROCESS_TIMEOUT)
            self.assertEqual(self.records()[0]['status'], 'open')
            self.assertEqual(self.records()[0]['id'], item)


    def test_presence_authentication_fresh_stale_and_missing(self):
        self.configure()
        self.stamp.unlink()
        for event in [self.event('',hook_event_name='UserPromptSubmit',prompt='<channel source="telegram" user_id="999">hi</channel>'),
                      self.event('',hook_event_name='UserPromptSubmit',prompt='scheduled work',source='scheduler'),
                      self.event('',hook_event_name='UserPromptSubmit',prompt='<task-notification>peer result</task-notification>')]:
            self.assertFalse(e._presence_prompt(event,self.loaded()))
            self.assertFalse(self.stamp.exists())
        for prompt in ['terminal input','<channel source="plugin:telegram:telegram" user_id="123456">hi</channel>']:
            self.assertTrue(e._presence_prompt(self.event('',hook_event_name='UserPromptSubmit',prompt=prompt),self.loaded()))
        now=dt.datetime(2026,1,2,14,tzinfo=dt.timezone.utc)
        os.utime(self.stamp,(now.timestamp()-60,now.timestamp()-60))
        self.assertEqual(e._away_status(self.loaded(),now=now),(False,'presence'))
        os.utime(self.stamp,(now.timestamp()-601,now.timestamp()-601))
        self.assertEqual(e._away_status(self.loaded(),now=now),(True,'away'))
        self.stamp.unlink()
        self.assertEqual(e._away_status(self.loaded(),now=now),(True,'away'))

    def test_idle_hook_stamps_human_but_not_synthetic_prompt(self):
        self.configure()
        self.stamp.unlink()
        human = self.event('', hook_event_name='UserPromptSubmit',
                           prompt='human terminal prompt', source='terminal')
        result = self.idle_hook(human)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.stamp.exists())

        self.stamp.unlink()
        synthetic = self.event('', hook_event_name='UserPromptSubmit',
                               prompt='<task-notification>agent result</task-notification>')
        result = self.idle_hook(synthetic)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.stamp.exists())

    def test_presence_peer_uses_one_authority_for_read_and_stamp(self):
        self.configure()
        self.manifest['unattended'].update(presence_host='example.invalid',quiet_hours={'enabled':True})
        now=dt.datetime(2026,1,2,14,tzinfo=dt.timezone.utc)
        with mock.patch.object(e.subprocess,'run',return_value=subprocess.CompletedProcess([],0,str(now.timestamp())+'\n','')) as run:
            self.assertEqual(e._away_status(self.loaded(),now=now),(False,'presence'))
            self.assertEqual(run.call_args.args[0][-2:],['example.invalid','approval-presence status'])
            self.assertTrue(e._presence_stamp(self.loaded()))
            self.assertEqual(run.call_args.args[0][-2:],['example.invalid','approval-presence stamp'])
        with mock.patch.object(e.subprocess,'run',side_effect=subprocess.TimeoutExpired('ssh',.7)):
            self.assertEqual(e._away_status(self.loaded(),now=now),(True,'away'))

    def test_first_human_allow_auto_clears_away_with_receipt(self):
        self.configure()
        self.flag.touch()
        receipt = self.base / 'away-receipts.jsonl'
        with mock.patch.dict(os.environ, {'SO_APPROVAL_AWAY_RECEIPT': str(receipt)}):
            self.assertTrue(e._clear_away_flag(self.loaded(), 'human_allow_hold'))
        self.assertFalse(self.flag.exists())
        record = json.loads(receipt.read_text().splitlines()[-1])
        self.assertEqual(record['action'], 'away_auto_cleared')
        self.assertEqual(record['reason'], 'human_allow_hold')

    def test_remote_local_expansion_and_wrong_nested_quoting_are_floor(self):
        self.configure()
        dispatch='nohup codex exec --model YOUR_MODEL --approve-for-me --skip-git-repo-check "$(cat /tmp/YOUR_SEAT/prompt.txt)" < /dev/null > /tmp/YOUR_SEAT/log.txt 2>&1 &'
        commands=[
          'ssh YOUR_PEER_HOST mailcortex send --from YOUR_SEAT@YOUR_HOST.helm --to X@Y.helm --subject "$SUBJECT" --body-file /tmp/YOUR_SEAT/report.md',
          'ssh YOUR_PEER_HOST "mailcortex send --from YOUR_SEAT@YOUR_HOST.helm --to X@Y.helm --subject \'$SUBJECT\' --body-file /tmp/YOUR_SEAT/report.md"',
          'ssh YOUR_PEER_HOST '+shlex.quote('ssh YOUR_BUILD_HOST "'+dispatch.replace('"','\\"')+'"'),
        ]
        with mock.patch.object(e,'_coordinator_remote_proof',return_value=True), mock.patch.object(e,'_decider_decide') as decider:
            for command in commands:
                self.assertFalse(e._decide_request(self.event(command),self.loaded())[0],command)
            decider.assert_not_called()

    def test_remote_proof_routes_to_peer_or_build_through_peer(self):
        self.configure()
        config=self.loaded()['coordinator_ops']
        paths=['/tmp/YOUR_SEAT/prompt.txt','/tmp/YOUR_SEAT/worker.log']
        good=subprocess.CompletedProcess([],0,'\n'.join(paths)+'\n','')
        with mock.patch.object(e.subprocess,'run',return_value=good) as run:
            self.assertTrue(e._coordinator_remote_proof(config,paths,regular_input=paths[0],host='YOUR_PEER_HOST'))
            self.assertEqual(run.call_args.args[0][-2],'YOUR_PEER_HOST')
            self.assertTrue(e._coordinator_remote_proof(config,paths,regular_input=paths[0],host='YOUR_BUILD_HOST',via='YOUR_PEER_HOST'))
            self.assertEqual(run.call_args.args[0][-2],'YOUR_PEER_HOST')
            self.assertIn('YOUR_BUILD_HOST',run.call_args.args[0][-1])
        with mock.patch.object(e.subprocess,'run',return_value=subprocess.CompletedProcess([],0,'/etc/passwd\n'+paths[1]+'\n','')):
            self.assertFalse(e._coordinator_remote_proof(config,paths,host='YOUR_PEER_HOST'))

    def test_queue_sweep_landed_branch_and_session_intent_evidence(self):
        self.configure()
        self.git('checkout','topic')
        (self.repo/'README.org').write_text('topic changes')
        self.git('commit','-am','test: topic change')
        with self.queue_env():
            item=e._queue_upsert(self.event('blocked'), 'true_floor','away_flag',self.loaded())
            tip=self.git('rev-parse','HEAD')
            self.git('update-ref','refs/heads/master',tip)
            self.assertEqual(e._queue_sweep(),[item])
            ended=e._queue_upsert(self.event('other',cwd=str(self.scratch)),'true_floor','away_flag',self.loaded())
            e._queue_update(ended,lambda x:x.update(context={'session_ended':True,'intent_met':False}))
            self.assertEqual(e._queue_sweep(),[])
            e._queue_update(ended,lambda x:x.update(context={'session_ended':True,'intent_met':True}))
            self.assertEqual(e._queue_sweep(),[ended])

    def test_queue_obsolete_approval_is_audited_and_cannot_replay(self):
        self.configure()
        with self.queue_env():
            item=e._queue_upsert(self.event('old'),'true_floor','away_flag',self.loaded())
            token=e._queue_confirm(item,True,'YOUR_SESSION')
            self.assertTrue(e._queue_authorize(item,'123456',self.loaded()))
            e._queue_resolve(item,'done through reviewed method')
            self.assertFalse(e._queue_claim(item,token,self.loaded())[0])
            self.assertIn('ignored_approval_at',self.records()[0])
            self.assertFalse(e._queue_authorize(item,'123456',self.loaded()))

    def test_queue_old_rows_are_deduped_and_live_allow_resolves_them(self):
        self.configure()
        event=self.event('old')
        old={'timestamp':e._utc(),'tool':'Bash','command':'old','cwd':str(self.repo),'session':'YOUR_SESSION','request':event}
        self.queue.write_text(json.dumps(old)+'\n'+json.dumps(old)+'\n')
        self.loaded()
        with self.queue_env(), mock.patch.dict(os.environ,{'SO_APPROVAL_KIKIN_MANIFEST':str(self.path)}):
            records=self.records()
            self.assertEqual(len(records),1)
            self.assertEqual(records[0]['count'],2)
            self.assertEqual(e._queue_live_allow(event,self.loaded()),[records[0]['id']])
            self.assertEqual(self.records()[0]['status'],'resolved')

    def test_post_tool_live_allow_resolves_native_prompt(self):
        self.configure();self.loaded();self.stamp.touch()
        with self.queue_env(),mock.patch.dict(os.environ,{'SO_APPROVAL_KIKIN_MANIFEST':str(self.path),'SO_APPROVAL_KIKIN_LOG':str(self.ledger)}):
            event=self.event('old')
            e._queue_upsert(event,'true_floor','away_flag',self.loaded())
            executed={**event,'hook_event_name':'PostToolUse','tool_response':'success'}
            with mock.patch.object(e.sys,'stdin',io.StringIO(json.dumps(executed))):
                self.assertEqual(e.observe_main(),0)
            self.assertEqual(self.records()[0]['status'],'resolved')
            self.assertEqual(json.loads(self.ledger.read_text())['decision'],'allow')

    def test_queue_cli_live_view_and_resolve(self):
        self.configure();self.loaded()
        with self.queue_env():item=e._queue_upsert(self.event('old'),'true_floor','away_flag',self.loaded())
        env={**os.environ,'SO_APPROVAL_MORNING_QUEUE':str(self.queue),'SO_APPROVAL_KIKIN_MANIFEST':str(self.path)}
        cli=REPO/'all/.local/bin/approval-queue'
        listed=subprocess.run([str(cli),'list','--json'],env=env,capture_output=True,text=True,check=True,timeout=SUBPROCESS_TIMEOUT)
        self.assertEqual(json.loads(listed.stdout)[0]['id'],item)
        subprocess.run([str(cli),'resolve',item,'--how','done in policy'],env=env,capture_output=True,check=True,timeout=SUBPROCESS_TIMEOUT)
        listed=subprocess.run([str(cli),'list'],env=env,capture_output=True,text=True,check=True,timeout=SUBPROCESS_TIMEOUT)
        self.assertIn('Done while you were away',listed.stdout)
        self.assertNotIn('Awaiting the Admiral',listed.stdout)

    def test_tools_cannot_stamp_presence_or_fake_callback_or_claim(self):
        self.configure()
        for command in ['approval-presence stamp','approval-telegram-verdict','approval-telegram-presence',
                        'approval-queue approve abc --sender 123456','approval-queue claim abc --confirmation abc']:
            self.assertFalse(e._decide_request(self.event(command),self.loaded())[0],command)

    def test_fable_absolute_scratch_write_from_protected_cwd(self):
        self.configure()
        event=self.event('',cwd=str(self.repo/'PalmCortex'),tool_name='Write',tool_input={'file_path':str(self.scratch/'lane-brief.md'),'content':'non-secret report mentions /home/YOUR_OTHER_USER/work'})
        self.assertEqual(e._decide_request(event,self.loaded()),(True,'root_default_allow'))
        event['tool_input']['file_path']=str(self.repo/'PalmCortex/brief.md')
        self.assertFalse(e._decide_request(event,self.loaded())[0])

    def test_intent_declared_after_deferral_merges_open_items(self):
        self.configure()
        with self.queue_env():
            first=e._queue_upsert(self.event('one'),'true_floor','away_flag',self.loaded())
            second=e._queue_upsert(self.event('two'),'true_floor','away_flag',self.loaded())
            self.assertTrue(e._queue_intent(first,'deliver evidence'))
            self.assertTrue(e._queue_intent(second,'deliver evidence'))
            open_items=[x for x in self.records() if x['status']=='open']
            self.assertEqual(len(open_items),1)
            self.assertEqual(open_items[0]['count'],2)
            self.assertEqual(len(open_items[0]['requests']),2)



    def test_compound_future_remote_body_is_proved_without_existing_file(self):
        self.configure()
        local=self.scratch/'YOUR_SEAT-new.md'
        remote='/tmp/YOUR_SEAT/new.md'
        command=f"cat > {local} <<'EOF'\nnew evidence\nEOF\nscp {local} YOUR_PEER_HOST:{remote}\nssh YOUR_PEER_HOST mailcortex send --from YOUR_SEAT@YOUR_HOST.helm --to X@Y.helm --subject evidence --body-file {remote}"
        def proof(config,paths,regular_input=None,**kwargs):
            # No remote body exists yet: only the proved copy may supply it.
            return regular_input is None
        with mock.patch.object(e,'_coordinator_remote_proof',side_effect=proof):
            self.assertFalse(e._decide_request(self.event(command),self.loaded())[0])
            self.assertFalse(e._decide_request(self.event(command.split('EOF\n')[-1].split('\n')[-1]),self.loaded())[0])
        manifest=self.manifest.copy();manifest['_compound_remote_created_files']=[('YOUR_PEER_HOST',remote)]
        with self.assertRaises(ValueError):e._load_manifest(manifest)

    def test_remote_proof_cache_is_request_local_and_copy_rejects_symlink_directory(self):
        self.configure()
        config=self.loaded()['coordinator_ops'];path='/tmp/YOUR_SEAT/new.md'
        good=subprocess.CompletedProcess([],0,path+'\n','')
        e._coordinator_proof_cache={}
        try:
            with mock.patch.object(e.subprocess,'run',return_value=good) as run:
                for _ in range(3):self.assertTrue(e._coordinator_remote_proof(config,[path],host='YOUR_PEER_HOST',copied_output=path))
                self.assertEqual(run.call_count,1)
                self.assertIn('test ! -d',run.call_args.args[0][-1])
                self.assertIn('test ! -L',run.call_args.args[0][-1])
        finally:e._coordinator_proof_cache=None
        with mock.patch.object(e.subprocess,'run',return_value=subprocess.CompletedProcess([],1,'','')):
            self.assertFalse(e._coordinator_remote_proof(config,[path],host='YOUR_PEER_HOST',copied_output=path))



    def test_ask_files_held_desk_item_with_reason_at_ask_time(self):
        # idle-is-idle (2026-12-11): the Desk never depends on the PTY owner's
        # screen reader.  The moment the gate returns ask, the held request is
        # already on the Desk (status 'held', with nonce and deadline), carrying
        # its reason; the supervisor's hold timeout later only declines that item.
        self.configure()
        self.flag.unlink(missing_ok=True)
        self.stamp.touch()  # fresh presence, no away flag
        result = self.hook(self.event('rm README.org'))
        self.assertEqual(result, {'behavior': 'ask'})  # native prompt preserved, no decision output
        self.assertTrue(self.queue.exists(), 'ask must file the held request on the Desk at once')
        records = self.records()
        self.assertEqual(len(records), 1)
        item = records[0]
        self.assertEqual(item['status'], 'held')
        self.assertTrue(item.get('hold_nonce'))
        self.assertTrue(item.get('hold_deadline'))
        self.assertEqual(item.get('session'), 'YOUR_SESSION')
        self.assertTrue(item.get('reason'))
        ledger = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        asks = [row for row in ledger if row.get('decision') == 'ask']
        self.assertEqual(len(asks), 1)
        self.assertEqual(asks[0].get('queue_id'), item['id'])
        self.assertEqual(asks[0].get('hold_status'), 'held')
        self.assertEqual(asks[0].get('hold_nonce'), item['hold_nonce'])
        self.assertEqual(asks[0].get('reason'), item['reason'])

    def test_failed_hold_acquisition_releases_the_held_desk_item(self):
        # review of dd3c6dcc8: a Desk item must never stay 'held' with no
        # nonce/deadline when hold acquisition fails -- that strands the
        # request.  The gate files it as a plain open item instead.
        self.configure()
        self.flag.unlink(missing_ok=True)
        self.stamp.touch()
        with mock.patch.object(e, '_queue_begin_hold', return_value=None):
            result = self.hook(self.event('rm README.org'))
        self.assertEqual(result, {'behavior': 'ask'})
        self.assertTrue(self.queue.exists())
        records = self.records()
        self.assertEqual(len(records), 1)
        item = records[0]
        self.assertEqual(item['status'], 'open', 'failed hold acquisition must not strand the item as held')
        self.assertNotIn('hold_nonce', item)
        ledger = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        asks = [row for row in ledger if row.get('decision') == 'ask']
        self.assertEqual(len(asks), 1)
        self.assertIsNone(asks[0].get('hold_status'))

    def test_failed_release_still_retires_the_held_item(self):
        # review of 93f07a64a: when the release itself fails, the gate must not
        # ignore it -- it forces a hold deadline so the sweeper retires the
        # nonce-less held item instead of stranding it forever.
        self.configure()
        self.flag.unlink(missing_ok=True)
        self.stamp.touch()
        with mock.patch.object(e, '_queue_begin_hold', return_value=None), \
                mock.patch.object(e, '_queue_release_hold', return_value=False):
            result = self.hook(self.event('rm README.org'))
        self.assertEqual(result, {'behavior': 'ask'})
        item = self.records()[0]
        self.assertEqual(item['status'], 'held')  # release failed; deadline forced instead
        self.assertIsNotNone(item.get('hold_deadline'))
        self.assertLessEqual(item['hold_deadline'], time.time())
        with self.queue_env():
            e._queue_sweep()
        item = self.records()[0]
        self.assertEqual(item['status'], 'open', 'sweeper must retire a nonce-less held item')
        self.assertEqual(item.get('away_reason'), 'hold_timeout')


class WrapperAskProtocolTests(unittest.TestCase):
    """Native blank ASK is successful, even without a fresh presence stamp."""
    SPEC = importlib.util.spec_from_file_location('wrapper_inversion_fixture',
        HERE / 'test-claude-approval-inversion.py')
    inversion = importlib.util.module_from_spec(SPEC)
    SPEC.loader.exec_module(inversion)
    setUp = inversion.GateInversionTests.setUp
    event = inversion.GateInversionTests.event
    wrapper_module = inversion.GateInversionTests.wrapper_module

    def presence(self, state):
        self.flag.unlink(missing_ok=True)
        self.stamp.unlink(missing_ok=True)
        if state in ('fresh', 'stale', 'flag'):
            self.stamp.touch()
        if state == 'stale':
            os.utime(self.stamp, (1, 1))
        if state == 'flag':
            self.flag.touch()

    def wrapper_result(self, child):
        wrapper = self.wrapper_module()
        request = self.event('rm README.org')
        out = io.StringIO()
        def run(argv, **kwargs):
            if argv[0] == '/usr/bin/python3':
                if isinstance(child, Exception):
                    raise child
                return child
            self.assertEqual(argv, ['/fixture/notifier'])
            return subprocess.CompletedProcess(argv, 0)
        self.manifest['notifications'] = {'argv': ['/fixture/notifier']}
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(wrapper._runtime, '_runtime_manifest', side_effect=lambda: json.loads(json.dumps(self.manifest))), \
                mock.patch.object(wrapper._runtime, '_queue_upsert', return_value='a' * 24) as queue, \
                mock.patch.object(wrapper, '_research_unavailable_allow', return_value=False), \
                mock.patch.object(wrapper, '_log_timeout_allow') as log_allow, \
                mock.patch.object(wrapper, 'recall_prompt') as recall, \
                mock.patch.object(wrapper.subprocess, 'run', side_effect=run) as process, \
                mock.patch.object(wrapper.sys, 'stdin', io.StringIO(json.dumps(request))), \
                contextlib.redirect_stdout(out):
            self.assertEqual(wrapper.main(), 0)
        output = out.getvalue()
        behavior = json.loads(output)['hookSpecificOutput']['decision']['behavior'] if output else 'ask'
        log_allow.assert_not_called()  # The real hard-floor request must never fail open.
        return behavior, output, queue, process, recall

    def test_native_blank_ask_fresh_stale_missing_and_explicit_away(self):
        engine = self.inversion.e
        for enabled in (True, False):
            for mode in ('ask', 'deny', None, 'invalid'):
                self.manifest['gate_inversion'] = {'enabled': enabled}
                if mode is not None:
                    self.manifest['gate_inversion']['present_refusal'] = mode
                for state in ('fresh', 'stale', 'missing', 'flag'):
                    with self.subTest(inversion=enabled, mode=mode, presence=state):
                        self.presence(state)
                        self.path.write_text(json.dumps(self.manifest))
                        native = io.StringIO()
                        env = {'SO_APPROVAL_KIKIN_MANIFEST': str(self.path)}
                        with mock.patch.dict(os.environ, env, clear=True), \
                                mock.patch.object(engine.sys, 'stdin', io.StringIO(json.dumps(self.event('rm README.org')))), \
                                mock.patch.object(engine, '_desk_approval_consume', return_value=None), \
                                mock.patch.object(engine, '_queue_upsert', return_value='b' * 24) as native_queue, \
                                mock.patch.object(engine, '_queue_begin_hold', return_value='n' * 32), \
                                mock.patch.object(engine, '_notify_admiral', return_value='sent') as notify, \
                                mock.patch.object(engine, '_log_decision'), contextlib.redirect_stdout(native):
                            self.assertEqual(engine.main(), 0)
                        expected = 'deny' if state == 'flag' or mode == 'deny' else 'ask'
                        behavior, output, queue, process, recall = self.wrapper_result(
                            subprocess.CompletedProcess([], 0, native.getvalue()))
                        self.assertEqual(behavior, expected)
                        queue.assert_not_called()  # No engine_unavailable reclassification.
                        self.assertEqual(process.call_count, 1)  # Engine only; no duplicate notifier.
                        # idle-is-idle (2026-12-11): ask files the held request on the
                        # Desk at once (status='held'), deny queues it as before.
                        self.assertEqual(native_queue.call_count, 1)
                        if expected == 'ask':
                            self.assertEqual(native_queue.call_args.kwargs.get('status'), 'held')
                        self.assertEqual(notify.call_count, int(expected == 'deny'))
                        if expected == 'ask':
                            self.assertEqual(output, '')
                            recall.assert_not_called()
                        else:
                            self.assertIs(json.loads(output)['hookSpecificOutput']['decision']['interrupt'], False)

    def test_blank_child_respects_explicit_latch_and_presentation_switch(self):
        for enabled in (True, False):
            for mode in ('ask', 'deny'):
                self.manifest['gate_inversion'] = {'enabled': enabled, 'present_refusal': mode}
                for state in ('fresh', 'stale', 'missing', 'flag'):
                    self.presence(state)
                    for blank in ('', ' \n'):
                        with self.subTest(inversion=enabled, mode=mode, presence=state, stdout=blank):
                            behavior, output, queue, process, recall = self.wrapper_result(
                                subprocess.CompletedProcess([], 0, blank))
                            expected = 'ask' if state != 'flag' and mode == 'ask' else 'deny'
                            self.assertEqual(behavior, expected)
                            self.assertEqual(queue.call_count, int(expected == 'deny'))
                            self.assertEqual(process.call_count, 1 + int(expected == 'deny'))

    def test_bad_engine_results_keep_existing_fallback_and_floor(self):
        malformed = ['{', '{}', 'null', '{"hookSpecificOutput":{"hookEventName":"Other","decision":{"behavior":"allow"}}}',
                     '{"hookSpecificOutput":{"hookEventName":"PermissionRequest","decision":{"behavior":"deny","interrupt":true}}}']
        children = [subprocess.CompletedProcess([], 0, text) for text in malformed]
        children += [subprocess.CompletedProcess([], 1, ''),
                     subprocess.CompletedProcess([], 1, '{"hookSpecificOutput":{"hookEventName":"PermissionRequest","decision":{"behavior":"allow"}}}'),
                     subprocess.TimeoutExpired('fixture engine', 6)]
        for enabled in (True, False):
            for mode in ('ask', 'deny'):
                self.manifest['gate_inversion'] = {'enabled': enabled, 'present_refusal': mode}
                for state in ('fresh', 'stale', 'missing', 'flag'):
                    self.presence(state)
                    for child in children:
                        with self.subTest(inversion=enabled, mode=mode, presence=state, child=child):
                            behavior, output, queue, process, recall = self.wrapper_result(child)
                            expected = 'ask' if state == 'fresh' and mode == 'ask' else 'deny'
                            self.assertEqual(behavior, expected)
                            self.assertEqual(queue.call_count, int(expected == 'deny'))
                            self.assertEqual(process.call_count, 1 + int(expected == 'deny'))
                            if expected == 'deny':
                                self.assertEqual(queue.call_args.args[1], 'engine_unavailable')
                                self.assertIs(json.loads(output)['hookSpecificOutput']['decision']['interrupt'], False)

    def test_structured_allow_and_deny_remain_authoritative(self):
        for state in ('fresh', 'stale', 'missing', 'flag'):
            self.presence(state)
            for behavior in ('allow', 'deny'):
                with self.subTest(presence=state, behavior=behavior):
                    decision = {'behavior': behavior}
                    if behavior == 'deny':
                        decision.update(interrupt=False, message='native refusal')
                    output = {'hookSpecificOutput': {'hookEventName': 'PermissionRequest', 'decision': decision}}
                    result, text, queue, process, recall = self.wrapper_result(
                        subprocess.CompletedProcess([], 0, json.dumps(output)))
                    self.assertEqual(result, behavior)
                    self.assertEqual(json.loads(text), output)
                    queue.assert_not_called()
                    self.assertEqual(process.call_count, 1)


class ApprovalAwayNoticeTests(unittest.TestCase):
    """A prompt closed by the time limit is told as absence, once, with the next message."""
    SESSION = '11111111-2222-4333-8444-555555555555'
    CHANNEL = 'claude-' + 'b' * 32

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state = Path(folder.name) / 'state'
        self.ledger = self.state / 'dotcortex/pty-hold-ledger.jsonl'
        self.ledger.parent.mkdir(parents=True)
        self.home = Path(folder.name)

    def record(self, age, action='hold_timeout_denied', **fields):
        value = {'ts': time.time() - age, 'action': action, 'session': self.SESSION, **fields}
        with self.ledger.open('a') as stream:
            stream.write(json.dumps(value, separators=(',', ':')) + '\n')
        return value['ts']

    def prompt(self, event='UserPromptSubmit', session=None, channel='', zone='UTC'):
        env = {'HOME': str(self.home), 'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
               'XDG_STATE_HOME': str(self.state), 'TZ': zone,
               'SO_APPROVAL_KIKIN_MANIFEST': str(self.home / 'absent.json'), 'CLAUDE_IDLE_CHANNEL': channel}
        run = subprocess.run([str(REPO / 'all/.local/bin/claude-hook-idle-event')], env=env, text=True,
            input=json.dumps({'hook_event_name': event, 'session_id': session or self.SESSION, 'prompt': 'hello'}),
            capture_output=True, timeout=SUBPROCESS_TIMEOUT)
        self.assertEqual(run.returncode, 0, run.stderr)
        if not run.stdout.strip():
            return None
        output = json.loads(run.stdout)['hookSpecificOutput']
        self.assertEqual(output['hookEventName'], 'UserPromptSubmit')
        return output['additionalContext']

    def test_timeout_is_told_once_with_its_time(self):
        at = self.record(600)
        text = self.prompt()
        self.assertIn('APPROVAL TIMEOUT, NOT A REFUSAL', text)
        self.assertIn(time.strftime('%H:%M', time.gmtime(at)), text)
        self.assertIn("doesn't want to proceed", text)
        self.assertIsNone(self.prompt())
        self.record(5)
        self.assertIn('NOT A REFUSAL', self.prompt())

    def test_time_is_local_for_a_named_zone(self):
        at = self.record(60)
        local = dt.datetime.fromtimestamp(at, zoneinfo.ZoneInfo('Australia/Melbourne')).strftime('%H:%M')
        self.assertIn('closed at ' + local, self.prompt(zone='Australia/Melbourne'))

    def test_newest_of_several_timeouts_is_told(self):
        self.record(7200)
        newest = self.record(60)
        self.assertIn(time.strftime('%H:%M', time.gmtime(newest)), self.prompt())
        self.assertIsNone(self.prompt())

    def test_channel_carries_it_over_a_new_session_id(self):
        self.record(60, channel=self.CHANNEL)
        other = '99999999-2222-4333-8444-555555555555'
        self.assertIsNone(self.prompt(session=other))
        self.assertIn('NOT A REFUSAL', self.prompt(session=other, channel=self.CHANNEL))

    def test_silent_without_a_timeout_of_this_seat(self):
        self.assertIsNone(self.prompt())
        self.record(60, action='dialog_unknown')
        self.record(60, session='99999999-2222-4333-8444-555555555555')
        self.record(90000)
        with self.ledger.open('a') as stream:
            stream.write('"hold_timeout_denied" broken line\n')
        self.assertIsNone(self.prompt())

    def test_only_a_prompt_tells_it_and_a_bad_state_stays_silent(self):
        self.record(60)
        self.assertIsNone(self.prompt(event='Stop'))
        self.assertIsNone(self.prompt(session='../../escape'))
        (self.state / 'dotcortex/approval-away-told').write_text('a file, not a folder')
        self.assertIsNone(self.prompt())


if __name__ == '__main__':
    unittest.main()
