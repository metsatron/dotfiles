#!/usr/bin/env python3
# Desk approval gate

# Every fixture is synthetic. The suite drives the real queue verbs (approve →
# confirm → claim) against a scratch queue and then re-runs the exact refused
# request through the assembled engine, proving: exact-hash single use, the ruled
# window, the grey-zone-only eligibility (hard floors and other hard refusals are
# never satisfied by a Desk approval), and the =desk_approval= decision journal
# label. Nothing here executes a submitted command or touches a live manifest.


# [[file:../../../../../agents-approval-tests-desk.org::*Desk approval gate][Desk approval gate:1]]
import contextlib
from concurrent.futures import ThreadPoolExecutor
import importlib.util
from importlib.machinery import SourceFileLoader
import io
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
from textwrap import dedent
import time
import unittest
from unittest import mock

REPO = Path(os.environ.get('APPROVAL_TEST_REPO') or Path(__file__).resolve().parents[5])
SPEC = importlib.util.spec_from_file_location('desk_engine', REPO / 'all/.local/lib/dotcortex/claude_approval_kikin.py')
e = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(e)


class DeskApprovalGateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='approval-desk.')
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / 'DotCortex'
        self.root.mkdir()
        (self.root / 'README.org').write_text('synthetic')
        self.worktree = self.base / 'DotCortex-wt-test'
        self.worktree.mkdir()
        self.outside = self.base / 'outside'
        self.outside.mkdir()
        self.path = self.base / 'manifest.json'
        self.queue = self.base / 'queue.jsonl'
        self.log = self.base / 'ledger.jsonl'
        self.flag = self.base / 'away'
        self.flag.touch()
        self.manifest = json.loads((REPO / 'all/.config/dotcortex/claude-approval-canary.kikin.v1.json').read_text())
        self.manifest['roots'] = [str(self.root)]
        self.manifest['scratch_roots'] = [str(self.root)]
        self.manifest['coordinator_ops']['repo_roots'] = [str(self.root)]
        self.manifest['coordinator_ops']['worktree_roots'] = [str(self.worktree)]
        self.manifest['coordinator_ops']['scratch_roots'] = [str(self.root)]
        self.manifest['coordinator_ops']['seat_account'] = 'fable@kikin-kushi.helm'
        self.manifest['gate_inversion'] = {'enabled': True, 'present_refusal': 'deny'}
        self.manifest['notifications'] = {'argv': ['YOUR_SEAT_TELEGRAM_NOTIFIER']}
        self.manifest['decider'].update(enabled=False)
        self.manifest['unattended'] = {'enabled': True, 'away_flag': str(self.flag),
            'admiral_telegram_user_id': '424242', 'desk_approval_window_hours': 24,
            'quiet_hours': {'enabled': False}}
        for item in self.manifest['classes']:
            item['enabled'] = False

    def event(self, command='unknown-command', **kwargs):
        return {'hook_event_name': 'PermissionRequest', 'tool_name': 'Bash',
                'tool_input': {'command': command, 'description': 'synthetic probe'},
                'cwd': str(self.outside), 'session_id': 'SYNTHETIC_SESSION', **kwargs}

    def env(self):
        return {'SO_APPROVAL_KIKIN_MANIFEST': str(self.path), 'SO_APPROVAL_KIKIN_LOG': str(self.log),
                'SO_APPROVAL_MORNING_QUEUE': str(self.queue)}

    def run_hook(self, event, answers=None, status='ok'):
        self.path.write_text(json.dumps(self.manifest))
        out = io.StringIO()
        env = {**self.env(), 'DOTCORTEX_APPROVAL_HOOK_STARTED_MS': str(time.time_ns() // 1_000_000)}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(e.sys, 'stdin', io.StringIO(json.dumps(event))), \
                mock.patch.object(e, '_decider_post', return_value=(answers, status)), \
                contextlib.redirect_stdout(out):
            self.assertEqual(e.main(), 0)
        if not out.getvalue().strip():
            return {'behavior': 'ask'}
        return json.loads(out.getvalue())['hookSpecificOutput']['decision']

    def ledger(self):
        return json.loads(self.log.read_text().splitlines()[-1])

    def queue_items(self):
        with mock.patch.dict(os.environ, self.env()):
            with e._morning_queue_file() as file:
                return e._queue_read(file)

    def queue_append(self, item):
        with mock.patch.dict(os.environ, self.env()):
            with e._morning_queue_file() as file:
                e._queue_append(file, item)

    def desk_cycle(self, event):
        """Approve the queued refusal through the real Desk verbs; return the queue id."""
        item = next(x for x in self.queue_items() if x['status'] == 'open')
        with mock.patch.dict(os.environ, self.env()):
            self.assertTrue(e._queue_authorize(item['id'], '424242', self.manifest))
            token = e._queue_confirm(item['id'], True, 'SYNTHETIC_SESSION')
            self.assertTrue(token)
            ok, request = e._queue_claim(item['id'], token)
        self.assertTrue(ok)
        self.assertEqual(request['tool_input']['command'], event['tool_input']['command'])
        return item['id']

    def prepare_claim(self, event, *, now, approval_age=0, confirmation_age=0):
        self.path.write_text(json.dumps(self.manifest))
        with mock.patch.dict(os.environ, self.env()):
            item_id = e._queue_upsert(event, 'no_match_decider', 'away_flag', self.manifest)
            with mock.patch.object(e.time, 'time', return_value=now - approval_age):
                self.assertTrue(e._queue_authorize(item_id, '424242', self.manifest))
            with mock.patch.object(e.time, 'time', return_value=now - confirmation_age):
                token = e._queue_confirm(item_id, True, 'SYNTHETIC_SESSION')
        self.assertTrue(token)
        return item_id, token

    def test_desk_approved_rerun_is_allowed_exactly_once(self):
        event = self.event()
        self.assertEqual(self.run_hook(event)['behavior'], 'deny')
        self.assertEqual(self.ledger()['reason'], 'no_match_decider')
        item_id = self.desk_cycle(event)
        self.assertEqual(self.run_hook(event)['behavior'], 'allow')
        record = self.ledger()
        self.assertEqual(record['decision'], 'allow')
        self.assertEqual(record['decision_path'], 'desk_approval')
        self.assertEqual(record['queue_id'], item_id)
        consumed = next(x for x in self.queue_items() if x['id'] == item_id)
        self.assertEqual(consumed['status'], 'resolved')
        self.assertEqual(consumed['resolution'], 'approved from the Desk and run')
        # Single use: a second identical request faces the normal gate again.
        self.assertEqual(self.run_hook(event)['behavior'], 'deny')
        self.assertNotEqual(self.ledger()['decision_path'], 'desk_approval')
        reopened = next(x for x in self.queue_items() if x.get('resolution') != 'approved from the Desk and run'
                        and x['status'] == 'open')
        self.assertEqual(reopened['reason'], 'no_match_decider')

    def test_hard_floor_refusal_is_never_satisfied_by_a_desk_approval(self):
        event = self.event('git push --force origin master')
        self.assertEqual(self.run_hook(event)['behavior'], 'deny')
        self.assertEqual(self.ledger()['reason'], 'true_floor')
        self.desk_cycle(event)
        self.assertEqual(self.run_hook(event)['behavior'], 'deny')
        self.assertEqual(self.ledger()['decision'], 'deny')
        self.assertNotEqual(self.ledger()['decision_path'], 'desk_approval')

    def test_ambiguous_shell_refusal_is_never_satisfied(self):
        event = self.event(tool_input={'command': 'unknown-command', 'surprise': 'value'})
        self.assertEqual(self.run_hook(event)['behavior'], 'deny')
        self.assertEqual(self.ledger()['reason'], 'ambiguous_shell')
        self.desk_cycle(event)
        self.assertEqual(self.run_hook(event)['behavior'], 'deny')
        self.assertNotEqual(self.ledger()['decision_path'], 'desk_approval')

    def test_decider_danger_veto_honours_a_desk_approval(self):
        self.manifest['decider'].update(enabled=True, honey_url='https://YOUR_DECIDER.invalid/decide',
            honey_api='r2d2d', kikin_url='https://YOUR_DECIDER.invalid/systemone', timeout_ms=500)
        event = self.event('make test', cwd=str(self.root))
        self.assertEqual(self.run_hook(event, answers={'approval.risky.v2': {'noul': 0.99}})['behavior'], 'deny')
        self.assertEqual(self.ledger()['reason'], 'decider_risky')
        self.desk_cycle(event)
        self.assertEqual(self.run_hook(event, answers={'approval.risky.v2': {'noul': 0.99}})['behavior'], 'allow')
        self.assertEqual(self.ledger()['decision_path'], 'desk_approval')

    def test_disabled_class_reasons_are_eligible(self):
        event = self.event()
        self.assertEqual(self.run_hook(event)['behavior'], 'deny')
        item_id = self.desk_cycle(event)
        with mock.patch.dict(os.environ, self.env()):
            consumed = e._desk_approval_consume(event, self.manifest, 'local_read_disabled')
        self.assertEqual(consumed, item_id)
        resolved = next(x for x in self.queue_items() if x['id'] == item_id)
        self.assertEqual(resolved['status'], 'resolved')

    def test_expired_claim_is_never_allowed_and_is_marked_obsolete(self):
        event = self.event()
        self.assertEqual(self.run_hook(event)['behavior'], 'deny')
        item_id = self.desk_cycle(event)
        stale = next(x for x in self.queue_items() if x['id'] == item_id)
        stale['approved_at'] = time.time() - 25 * 3600
        self.queue_append(stale)
        self.assertEqual(self.run_hook(event)['behavior'], 'deny')
        expired = next(x for x in self.queue_items() if x['id'] == item_id)
        self.assertEqual(expired['status'], 'obsolete')
        self.assertEqual(expired['resolution'], 'desk approval expired')

    def test_claim_uses_ruled_desk_window_and_fresh_confirmation(self):
        event = self.event()
        now = 2_000_000_000.0
        cases = [(119, True), (121, True), (3600, True), (24 * 3600, True), (24 * 3600 + 1, False)]
        for age, expected in cases:
            with self.subTest(approval_age_seconds=age):
                self.queue.write_text('')
                item_id, token = self.prepare_claim(event, now=now, approval_age=age)
                with mock.patch.dict(os.environ, self.env()), mock.patch.object(e.time, 'time', return_value=now):
                    ok, request = e._queue_claim(item_id, token)
                self.assertEqual(ok, expected)
                if expected:
                    self.assertEqual(request, event)
                else:
                    expired = next(x for x in self.queue_items() if x['id'] == item_id)
                    self.assertEqual(expired['status'], 'obsolete')
                    self.assertEqual(expired['resolution'], 'desk approval expired')

    def test_claim_rejects_stale_confirmation_and_changed_identity(self):
        event = self.event()
        now = 2_000_000_000.0
        item_id, token = self.prepare_claim(event, now=now, confirmation_age=61)
        with mock.patch.dict(os.environ, self.env()), mock.patch.object(e.time, 'time', return_value=now):
            self.assertFalse(e._queue_claim(item_id, token)[0])

        self.queue.write_text('')
        item_id, token = self.prepare_claim(event, now=now)
        item = next(x for x in self.queue_items() if x['id'] == item_id)
        item['confirmed_session'] = 'OTHER_SYNTHETIC_SESSION'
        self.queue_append(item)
        with mock.patch.dict(os.environ, self.env()), mock.patch.object(e.time, 'time', return_value=now):
            self.assertFalse(e._queue_claim(item_id, token)[0])

        self.queue.write_text('')
        item_id, token = self.prepare_claim(event, now=now)
        item = next(x for x in self.queue_items() if x['id'] == item_id)
        item['request']['cwd'] = str(self.root)
        self.queue_append(item)
        with mock.patch.dict(os.environ, self.env()), mock.patch.object(e.time, 'time', return_value=now):
            self.assertFalse(e._queue_claim(item_id, token)[0])

        for key, value in [('approved_request_sha', '0' * 64), ('seat', 'OTHER_SEAT@YOUR_HOST.helm'),
                           ('session', 'OTHER_SYNTHETIC_SESSION')]:
            with self.subTest(changed_identity=key):
                self.queue.write_text('')
                item_id, token = self.prepare_claim(event, now=now)
                item = next(x for x in self.queue_items() if x['id'] == item_id)
                item[key] = value
                self.queue_append(item)
                with mock.patch.dict(os.environ, self.env()), mock.patch.object(e.time, 'time', return_value=now):
                    self.assertFalse(e._queue_claim(item_id, token)[0])

    def test_racing_claims_consume_the_confirmation_once(self):
        from concurrent.futures import ThreadPoolExecutor
        now = time.time()
        item_id, token = self.prepare_claim(self.event(), now=now)
        with mock.patch.dict(os.environ, self.env()):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda _: e._queue_claim(item_id, token, self.manifest), range(2)))
        self.assertEqual(sum(bool(allowed) for allowed, _request in results), 1)
        self.assertEqual(sum(not allowed for allowed, _request in results), 1)
        self.assertEqual(next(x for x in self.queue_items() if x['id'] == item_id)['status'], 'replay_claimed')

    def test_configured_window_is_honoured(self):
        self.manifest['unattended']['desk_approval_window_hours'] = 2
        event = self.event()
        self.assertEqual(self.run_hook(event)['behavior'], 'deny')
        item_id = self.desk_cycle(event)
        fresh = next(x for x in self.queue_items() if x['id'] == item_id)
        fresh['approved_at'] = time.time() - 3600
        self.queue_append(fresh)
        self.assertEqual(self.run_hook(event)['behavior'], 'allow')
        self.assertEqual(self.ledger()['decision_path'], 'desk_approval')

    def test_intent_only_match_never_allows(self):
        event = self.event('probe-one')
        self.assertEqual(self.run_hook(event)['behavior'], 'deny')
        self.desk_cycle(event)
        other = self.event('probe-two')
        self.assertEqual(self.run_hook(other)['behavior'], 'deny')
        self.assertNotEqual(self.ledger().get('decision_path'), 'desk_approval')

    def test_different_cwd_never_allows(self):
        event = self.event('probe-one')
        self.assertEqual(self.run_hook(event)['behavior'], 'deny')
        self.desk_cycle(event)
        other_cwd = self.base / 'elsewhere'
        other_cwd.mkdir()
        other = self.event('probe-one', cwd=str(other_cwd))
        self.assertEqual(self.run_hook(other)['behavior'], 'deny')

    def test_forged_approval_identity_is_rejected(self):
        event = self.event()
        self.assertEqual(self.run_hook(event)['behavior'], 'deny')
        sha = e._queue_identity(event, self.manifest)[1]
        now = time.time()
        self.queue_append({'schema': 'dotcortex.approval.queue.v2', 'id': 'forged01', 'seat': 'fable@kikin-kushi.helm',
            'status': 'replay_claimed', 'approved_by': '999', 'approved_at': now,
            'approved_request_sha': sha, 'claimed_at': now, 'command_hashes': [sha],
            'request': event, 'count': 1})
        self.queue_append({'schema': 'dotcortex.approval.queue.v2', 'id': 'forged02', 'seat': 'stranger@far.helm',
            'status': 'replay_claimed', 'approved_by': '424242', 'approved_at': now,
            'approved_request_sha': sha, 'claimed_at': now, 'command_hashes': [sha],
            'request': event, 'count': 1})
        self.assertEqual(self.run_hook(event)['behavior'], 'deny')
        self.assertNotEqual(self.ledger().get('decision_path'), 'desk_approval')
        self.assertEqual(next(x for x in self.queue_items() if x['id'] == 'forged01')['status'], 'replay_claimed')

    def test_approved_open_item_without_claim_is_not_honoured(self):
        event = self.event()
        self.assertEqual(self.run_hook(event)['behavior'], 'deny')
        item = next(x for x in self.queue_items() if x['status'] == 'open')
        with mock.patch.dict(os.environ, self.env()):
            self.assertTrue(e._queue_authorize(item['id'], '424242', self.manifest))
        self.assertEqual(self.run_hook(event)['behavior'], 'deny')
        self.assertNotEqual(self.ledger().get('decision_path'), 'desk_approval')

    def test_hard_and_invalid_reasons_never_reach_the_queue(self):
        self.path.write_text(json.dumps(self.manifest))
        with mock.patch.object(e, '_queue_identity', side_effect=AssertionError('queue touched')) as probe:
            for reason in ('true_floor', 'ambiguous_shell', 'coordinator_refused', 'not_permission_request',
                           'compound_refused:segment_1:cat:floor', 'engine_unavailable', 'error:ValueError'):
                self.assertIsNone(e._desk_approval_consume(self.event(), self.manifest, reason))
            probe.assert_not_called()

    def setup_card_proof(self):
        self.flag.unlink()
        self.manifest['gate_inversion']['present_refusal'] = 'ask'
        self.manifest['verdict_records'] = {'enabled': True}
        self.state = self.base / '.claude/channels/telegram-auryn'
        self.proof = self.state / 'card-proof'
        self.proof.mkdir(mode=0o700, parents=True)
        self.capability = self.proof / 'capability.json'
        self.write_proof(self.capability, schema=1, kind='capability', card_markers=True, pid=os.getpid())
        self.event_with_card = self.event()
        self.key = e.verdict_key('Bash', self.event_with_card['tool_input'])[1]
        self.marker = self.proof / (self.key[:32] + '.card.json')
        self.enterContext(mock.patch.dict(os.environ, {'HOME': str(self.base), 'TELEGRAM_STATE_DIR': str(self.state)}))
        self.enterContext(mock.patch.object(e, 'CARD_PROOF_WAIT_SECONDS', 0.25))
        self.enterContext(mock.patch.object(e, '_enter_card_wait', return_value=True))
        self.outcome = self.enterContext(mock.patch.object(e, '_telegram_outcome'))

    def write_proof(self, path, **fields):
        fields.setdefault('ts_ms', time.time_ns() // 1_000_000)
        temp = path.with_suffix('.tmp')
        temp.write_text(json.dumps(fields))
        temp.chmod(0o600)
        temp.replace(path)

    def write_card(self, **fields):
        self.write_proof(self.marker, **({'schema': 1, 'kind': 'card', 'key': self.key} | fields))

    def assert_no_card_deny(self, decision):
        self.assertEqual(decision['behavior'], 'deny')
        self.assertIs(decision['interrupt'], False)
        item, = (item for item in self.queue_items() if item['status'] == 'open')
        self.assertEqual(item['request'], self.event_with_card)
        self.assertNotIn('hold_nonce', item)
        for text in ('No Telegram card could be delivered', item['id'], 'Desk', 'Do not retry', 'Carry on'):
            self.assertIn(text, decision['message'])
        return item['id']

    def test_card_arrives_while_hook_is_running(self):
        self.setup_card_proof()
        def deliver():
            record = self.state / 'gate' / (self.key[:32] + '.1.json')
            deadline = time.monotonic() + 3
            while not record.is_file() and time.monotonic() < deadline:
                time.sleep(0.005)
            self.assertEqual(json.loads(record.read_text())['decision'], 'defer')
            time.sleep(0.075)
            self.write_card()

        with ThreadPoolExecutor(max_workers=1) as plugin, mock.patch.object(e, 'CARD_PROOF_WAIT_SECONDS', 2.0):
            sent = plugin.submit(deliver)
            self.assertEqual(self.run_hook(self.event_with_card), {'behavior': 'ask'})
            self.assertTrue(self.marker.is_file(), 'hook returned before card delivery')
            sent.result()
        self.assertEqual(self.queue_items()[0]['status'], 'held')

    def test_no_card_opens_desk_item_and_later_approval_is_relayable(self):
        self.setup_card_proof()
        item_id = self.assert_no_card_deny(self.run_hook(self.event_with_card))
        item, outcome = self.outcome.call_args.args
        self.assertEqual((item['id'], item['status'], outcome), (item_id, 'open', 'hold_unavailable'))
        self.assertEqual(self.desk_cycle(self.event_with_card), item_id)
        self.assertEqual(self.run_hook(self.event_with_card)['behavior'], 'allow')
        self.assertEqual(self.ledger()['decision_path'], 'desk_approval')

    def test_card_arriving_after_window_does_not_prevent_denial(self):
        self.setup_card_proof()
        decision = self.run_hook(self.event_with_card)
        self.write_card()
        self.assert_no_card_deny(decision)

    def test_input_too_long_for_the_relay_to_match_keeps_the_card_live(self):
        # Claude truncates a long preview, the plugin cannot key it, so a sent card never gets a marker.
        self.setup_card_proof()
        event = self.event()
        event['tool_input']['command'] += ' ' + 'x' * 4000
        self.assertEqual(self.run_hook(event), {'behavior': 'ask'})
        self.assertEqual(self.queue_items()[0]['status'], 'held')

    def test_card_wait_outlasts_the_plugins_hold_before_it_sends(self):
        # The plugin may sit on a card for its 10 s gate window before Telegram is even asked.
        self.assertGreaterEqual(e.CARD_PROOF_WAIT_SECONDS, 10 + 12)

    def test_card_timestamp_breaks_tie_when_the_last_poll_wakes_after_deadline(self):
        self.setup_card_proof()
        started_ms = time.time_ns() // 1_000_000
        for delivery_ms, missing in ((249, False), (251, True)):
            with self.subTest(delivery_ms=delivery_ms):
                self.marker.unlink(missing_ok=True)
                clock = 100.0
                def wake_after_deadline(_delay):
                    nonlocal clock
                    self.write_card(ts_ms=started_ms + delivery_ms)
                    clock = 100.251
                with mock.patch.object(e.time, 'monotonic', side_effect=lambda: clock), \
                        mock.patch.object(e.time, 'time_ns', return_value=started_ms * 1_000_000), \
                        mock.patch.object(e.time, 'sleep', side_effect=wake_after_deadline):
                    self.assertIs(e._card_proof_missing(self.key, started_ms), missing)

    def test_stale_card_for_identical_request_is_ignored(self):
        self.setup_card_proof()
        write_verdict = e._write_verdict_record
        def write_and_deliver(*args):
            key = write_verdict(*args)
            self.write_card()
            return key
        with mock.patch.object(e, '_write_verdict_record', side_effect=write_and_deliver):
            self.assertEqual(self.run_hook(self.event_with_card), {'behavior': 'ask'})
        earlier, = self.queue_items()
        time.sleep(0.005)
        self.assert_no_card_deny(self.run_hook(self.event_with_card))
        held, = (item for item in self.queue_items() if item['status'] == 'held')
        self.assertEqual((held['id'], held['hold_nonce']), (earlier['id'], earlier['hold_nonce']))

    def indented_event(self):
        # A heredoc body: Claude collapses these runs of spaces before the plugin keys the card.
        return self.event('cat > /tmp/probe.sh <<EOF\n  first indented line\n    deeper line\nEOF\nbash /tmp/probe.sh')

    def plugin_key(self, event):
        """What the plugin keys: the preview Claude sent, runs of spaces in the command collapsed (Kikin 2026-12-15)."""
        shown = dict(event['tool_input'], command=re.sub(r' {2,}', ' ', event['tool_input']['command']))
        return e.verdict_key('Bash', shown)[1]

    def test_card_keyed_by_claudes_collapsed_preview_is_proof(self):
        # 2026-12-15: items 838ea9b7 and e891f29a were refused although their cards reached Telegram.
        # The plugin keyed the collapsed preview, the hook keyed the raw input, so the plugin never saw
        # the defer record (card held for its whole 10 s window) and the hook never found the marker.
        self.setup_card_proof()
        event = self.indented_event()
        raw_key, plugin_key = e.verdict_key('Bash', event['tool_input'])[1], self.plugin_key(event)
        self.assertNotEqual(raw_key, plugin_key)
        def deliver():
            record = self.state / 'gate' / (plugin_key[:32] + '.1.json')
            deadline = time.monotonic() + 1.5
            while not record.is_file() and time.monotonic() < deadline:
                time.sleep(0.005)
            if not record.is_file():
                return 'plugin saw no record under its own key'
            self.assertEqual(json.loads(record.read_text())['key'], plugin_key)
            self.write_proof(self.proof / (plugin_key[:32] + '.card.json'), schema=1, kind='card', key=plugin_key)
            return 'delivered'

        with ThreadPoolExecutor(max_workers=1) as plugin, mock.patch.object(e, 'CARD_PROOF_WAIT_SECONDS', 2.0):
            sent = plugin.submit(deliver)
            decision = self.run_hook(event)
            self.assertEqual(sent.result(), 'delivered')
        self.assertEqual(decision, {'behavior': 'ask'})
        self.assertEqual(self.queue_items()[0]['status'], 'held')
        self.assertEqual(self.ledger()['card_proof'], 'alias')

    def test_marker_under_the_plugins_key_is_proof_without_waiting_for_a_record(self):
        self.setup_card_proof()
        event = self.indented_event()
        key = self.plugin_key(event)
        self.write_proof(self.proof / (key[:32] + '.card.json'), schema=1, kind='card', key=key,
                         ts_ms=time.time_ns() // 1_000_000 + 60_000)
        self.assertEqual(self.run_hook(event), {'behavior': 'ask'})

    def test_every_record_kind_is_published_under_the_plugins_key_too(self):
        self.setup_card_proof()
        event = self.indented_event()
        raw_key, plugin_key = e.verdict_key('Bash', event['tool_input'])[1], self.plugin_key(event)
        for decision in ('allow', 'defer', 'deny'):
            with self.subTest(decision=decision):
                e._write_verdict_record(event, self.manifest, decision, 'synthetic')
                for key in (raw_key, plugin_key):
                    records = sorted((self.state / 'gate').glob(key[:32] + '.*.json'))
                    self.assertTrue(records, (decision, key[:8]))
                    self.assertEqual({json.loads(r.read_text())['key'] for r in records}, {key})
                    self.assertEqual(json.loads(records[-1].read_text())['decision'], decision)
        # Input with nothing to collapse keeps exactly one record.
        plain = self.event()
        e._write_verdict_record(plain, self.manifest, 'defer', 'synthetic')
        self.assertEqual(len(list((self.state / 'gate').glob(e.verdict_key('Bash', plain['tool_input'])[1][:32] + '.*.json'))), 1)

    def test_card_marker_no_request_claims_is_proof_whatever_its_key(self):
        # Defence against the next change in how Claude previews an input: a card that left after this
        # hook started, whose key no gate record claims, must never be refused.
        self.setup_card_proof()
        key = 'ab' * 32
        self.write_proof(self.proof / (key[:32] + '.card.json'), schema=1, kind='card', key=key,
                         ts_ms=time.time_ns() // 1_000_000 + 500)  # sent just after the hook started
        self.assertEqual(self.run_hook(self.event_with_card), {'behavior': 'ask'})
        self.assertEqual(self.ledger()['card_proof'], 'unclaimed')

    def test_card_marker_claimed_by_another_request_is_not_proof(self):
        self.setup_card_proof()
        other = self.event('some-other-command')
        other_key = e.verdict_key('Bash', other['tool_input'])[1]
        e._write_verdict_record(other, self.manifest, 'defer', 'synthetic')
        self.write_proof(self.proof / (other_key[:32] + '.card.json'), schema=1, kind='card', key=other_key)
        self.assert_no_card_deny(self.run_hook(self.event_with_card))

    def test_stale_unclaimed_marker_is_not_proof(self):
        self.setup_card_proof()
        key = 'cd' * 32
        self.write_proof(self.proof / (key[:32] + '.card.json'), schema=1, kind='card', key=key,
                         ts_ms=time.time_ns() // 1_000_000 - 60_000)
        self.assert_no_card_deny(self.run_hook(self.event_with_card))

    def test_dead_pid_keeps_native_ask(self):
        self.setup_card_proof()
        with subprocess.Popen(['/bin/true']) as child:
            dead_pid = child.pid
        self.write_proof(self.capability, schema=1, kind='capability', card_markers=True, pid=dead_pid)
        self.assertEqual(self.run_hook(self.event_with_card), {'behavior': 'ask'})

    def test_unsafe_capability_and_directory_keep_native_ask(self):
        self.setup_card_proof()
        for path, mode in ((self.capability, 0o620), (self.capability, 0o602), (self.proof, 0o750)):
            with self.subTest(path=path.name, mode=oct(mode)):
                old_mode = path.stat().st_mode & 0o777
                path.chmod(mode)
                self.assertEqual(self.run_hook(self.event_with_card), {'behavior': 'ask'})
                path.chmod(old_mode)
        for path in (self.capability, self.proof):
            with self.subTest(symlink=path.name):
                target = path.with_name(path.name + '.real')
                path.rename(target)
                path.symlink_to(target)
                self.assertEqual(self.run_hook(self.event_with_card), {'behavior': 'ask'})
                path.unlink()
                target.rename(path)

    def test_unsafe_card_markers_are_ignored(self):
        self.setup_card_proof()
        write_verdict = e._write_verdict_record
        for fault in ('mode', 'symlink', 'size', 'key'):
            with self.subTest(fault=fault):
                def write_and_deliver(*args):
                    result = write_verdict(*args)
                    self.write_card(key='f' * 64 if fault == 'key' else self.key)
                    if fault == 'mode':
                        self.marker.chmod(0o622)
                    elif fault == 'symlink':
                        target = self.marker.with_suffix('.real')
                        self.marker.rename(target)
                        self.marker.symlink_to(target)
                    elif fault == 'size':
                        with self.marker.open('a') as file:
                            file.write(' ' * 4096)
                    return result

                with mock.patch.object(e, '_write_verdict_record', side_effect=write_and_deliver):
                    self.assert_no_card_deny(self.run_hook(self.event_with_card))
                self.marker.unlink()

    def test_wait_error_keeps_native_ask(self):
        self.setup_card_proof()
        open_file = os.open
        for error in (PermissionError, TimeoutError):
            def fail_on_card(path, *args, **kwargs):
                if path == self.marker.name:
                    raise error('fixture')
                return open_file(path, *args, **kwargs)

            with self.subTest(error=error.__name__), mock.patch.object(e.os, 'open', side_effect=fail_on_card):
                self.assertEqual(self.run_hook(self.event_with_card), {'behavior': 'ask'})
        self.assertEqual(self.queue_items()[0]['status'], 'held')

    def test_no_capability_keeps_native_ask(self):
        self.setup_card_proof()
        self.capability.unlink()
        self.assertEqual(self.run_hook(self.event_with_card), {'behavior': 'ask'})

    def test_no_telegram_state_keeps_native_ask(self):
        self.setup_card_proof()
        os.environ.pop('TELEGRAM_STATE_DIR')
        self.assertEqual(self.run_hook(self.event_with_card), {'behavior': 'ask'})

    def prepare_card_wait_timeout(self):
        self.setup_card_proof()
        self.path.write_text(json.dumps(self.manifest))
        polling = self.base / 'polling'
        engine = self.base / 'slow-engine.py'
        engine.write_text(dedent(f'''\
            from pathlib import Path
            import sys
            import time
            sys.path.insert(0, {str(Path(e.__file__).parent)!r})
            import claude_approval_kikin as approval

            read_proof = approval._card_proof_read

            def stall_on_card(directory, name, kind):
                if kind == 'card':
                    Path({str(polling)!r}).touch()
                    time.sleep(60)
                return read_proof(directory, name, kind)

            approval._card_proof_read = stall_on_card
            raise SystemExit(approval.main())
        '''))
        env = {**os.environ, **self.env(), 'DOTCORTEX_KIKIN_APPROVAL_ENGINE': str(engine)}
        return env, polling

    def test_engine_subprocess_timeout_during_card_wait_keeps_native_ask(self):
        env, polling = self.prepare_card_wait_timeout()
        path = REPO / 'all/.local/bin/claude-hook-approval-inverted'
        spec = importlib.util.spec_from_loader('desk_wrapper', SourceFileLoader('desk_wrapper', str(path)))
        wrapper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(wrapper)
        raw = json.dumps(self.event_with_card)
        out = io.StringIO()
        run = subprocess.run

        def run_until_timeout(*args, **kwargs):
            with self.assertRaises(subprocess.TimeoutExpired) as timeout:
                run(*args, **(kwargs | {'timeout': 3}))
            self.assertTrue(polling.is_file(), 'engine timed out before polling for the card')
            raise timeout.exception

        with mock.patch.dict(os.environ, env), mock.patch.object(wrapper, 'recall_prompt') as recall:
            # The same request is eligible for the restored pre-wait fallback.
            self.assertEqual(wrapper.defer(raw)['hookSpecificOutput']['decision']['behavior'], 'allow')
            with mock.patch.object(wrapper, 'defer', wraps=wrapper.defer) as fallback, \
                    mock.patch.object(wrapper.sys, 'stdin', io.StringIO(raw)), \
                    mock.patch.object(wrapper.subprocess, 'run', side_effect=run_until_timeout), \
                    contextlib.redirect_stdout(out):
                self.assertEqual(wrapper.main(), 0)
            self.assertEqual(out.getvalue(), '')
            fallback.assert_not_called()
            recall.assert_not_called()
        self.assertEqual(self.queue_items()[0]['status'], 'held')

    def test_outer_hook_timeout_during_card_wait_emits_no_allow(self):
        env, polling = self.prepare_card_wait_timeout()
        path = REPO / 'all/.local/bin/claude-hook-approval-inverted'
        with subprocess.Popen(['/usr/bin/python3', str(path)], env=env, start_new_session=True,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as hook:
            try:
                hook.stdin.write(json.dumps(self.event_with_card))
                hook.stdin.close()
                hook.stdin = None
                deadline = time.monotonic() + 5
                while not polling.is_file() and hook.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(polling.is_file(), 'engine never reached the card wait')
                with self.assertRaises(subprocess.TimeoutExpired):
                    hook.communicate(timeout=0.05)
            finally:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(hook.pid, signal.SIGKILL)
            stdout, _ = hook.communicate(timeout=2)
        self.assertEqual(stdout, '')
        self.assertEqual(self.queue_items()[0]['status'], 'held')


class ReplayClaimReaperTests(unittest.TestCase):
    """A replay_claimed item is an Admiral approval waiting for its request."""

    SEAT = 'fable@kikin-kushi.helm'
    OTHER = 'auryn@kikin.helm'

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='approval-reaper.')
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.queue = self.base / 'queue.jsonl'

    def env(self):
        return {'SO_APPROVAL_MORNING_QUEUE': str(self.queue),
                'HOME': str(self.base), 'DOTCORTEX_HOME': str(self.base)}

    def claim(self, item_id, seat, age_seconds, now):
        stamp = now - age_seconds
        return {'schema': 'dotcortex.approval.queue.v2', 'id': item_id, 'seat': seat,
                'status': 'replay_claimed', 'approved_by': '424242', 'approved_at': stamp,
                'approved_request_sha': '0' * 64, 'claimed_at': stamp,
                'command_hashes': ['0' * 64], 'request': {'tool_name': 'Bash'}, 'count': 1}

    def append(self, items):
        with mock.patch.dict(os.environ, self.env()):
            with e._morning_queue_file() as file:
                for item in items:
                    e._queue_append(file, item)

    def items(self):
        with mock.patch.dict(os.environ, self.env()):
            with e._morning_queue_file() as file:
                return {x['id']: x for x in e._queue_read(file)}

    def reap(self, window, seat=None, now=None):
        with mock.patch.dict(os.environ, self.env()):
            with e._morning_queue_file() as file:
                return e._reap_replay_claims(file, window, seat=seat, now=now)

    def test_a_fresh_claim_is_left_alone(self):
        now = time.time()
        self.append([self.claim('fresh01', self.SEAT, 60, now)])
        self.assertEqual(self.reap(24 * 3600.0, now=now), [])
        self.assertEqual(self.items()['fresh01']['status'], 'replay_claimed')

    def test_an_expired_claim_becomes_obsolete_and_says_why(self):
        now = time.time()
        self.append([self.claim('stale01', self.SEAT, 48 * 3600, now)])
        self.assertEqual(self.reap(24 * 3600.0, now=now), ['stale01'])
        item = self.items()['stale01']
        self.assertEqual(item['status'], 'obsolete')
        self.assertEqual(item['resolution'], 'desk approval expired (never recurred)')
        self.assertTrue(item.get('resolved_at'))

    def test_a_claim_for_another_seat_is_not_touched(self):
        now = time.time()
        self.append([self.claim('mine01', self.SEAT, 48 * 3600, now),
                     self.claim('theirs01', self.OTHER, 48 * 3600, now)])
        self.assertEqual(self.reap(24 * 3600.0, seat=self.SEAT, now=now), ['mine01'])
        items = self.items()
        self.assertEqual(items['mine01']['status'], 'obsolete')
        self.assertEqual(items['theirs01']['status'], 'replay_claimed')


if __name__ == '__main__':
    unittest.main()
# Desk approval gate:1 ends here
