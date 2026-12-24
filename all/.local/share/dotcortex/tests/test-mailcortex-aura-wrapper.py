#!/usr/bin/env python3
"""Tests for Aura's MailCortex forced-command wrapper (services-mailcortex.org)."""
import shutil
import importlib.machinery
import importlib.util
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve()
WRAPPER = HERE.parents[5] / "all/.local/bin/mailcortex-aura-wrapper"

INBOX = ("seen\t111.1_a.kikin-kushi\tFri\thermes@kikin.helm\tOld\n"
         "new\t222.2_b.kikin-kushi\tSat\thermes@kikin.helm\tWake test ABC\n"
         "new\t333.3_c.kikin-kushi\tSat\tfable@kikin.helm\tHello\n")
MESSAGE = ("Date: Sat\nFrom: Hermes <hermes@kikin.helm>\nTo: aura@honey.helm\n"
           "Subject: Wake test ABC\nMessage-ID: <222.2.99@kikin.helm>\n\nbody\n")


class Fake:
    def __init__(self, send_rc=0):
        self.calls, self.send_rc = [], send_rc

    def __call__(self, argv, env=None, capture_output=False, text=False, **kw):
        args = argv[1:]
        self.calls.append(args)
        out = mock.Mock(returncode=0, stdout="", stderr="")
        if args[0] == "inbox":
            out.stdout = INBOX
        elif args[0] == "read":
            out.stdout = MESSAGE if args[2] == "222.2_b.kikin-kushi" else ""
            out.returncode = 0 if out.stdout else 1
        elif args[0] == "send":
            out.returncode = self.send_rc
        return out


def load(tmp):
    loader = importlib.machinery.SourceFileLoader("aura_wrapper_test", str(WRAPPER))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    mod.LAST = os.path.join(tmp, "last.json")
    mod.LOG = os.path.join(tmp, "lane.log")
    mod.REPLIED = os.path.join(tmp, "replied.json")
    mod.FENCE_LOCK = os.path.join(tmp, "replied.lock")
    return mod


def run(mod, fake, command, stdin=b""):
    env = {"SSH_ORIGINAL_COMMAND": command}
    buf = mock.Mock(buffer=io.BytesIO(stdin))
    with mock.patch.dict(os.environ, env), mock.patch.object(mod.subprocess, "run", fake), \
            mock.patch.object(sys, "stdin", buf), mock.patch("sys.stdout", new_callable=io.StringIO) as out, \
            mock.patch("sys.stderr", new_callable=io.StringIO) as err:
        try:
            mod.main()
        except SystemExit as stop:
            return stop.code, err.getvalue() + out.getvalue()
    return 0, err.getvalue() + out.getvalue()


class WrapperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="aura-wrapper-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.mod = load(self.tmp)
        self.mod.CONSORTS = os.path.join(self.tmp, "consorts")
        for name in ("aura", "bunta", "honey-badger"):
            os.makedirs(os.path.join(self.mod.CONSORTS, name))

    def test_read_next_opens_oldest_unread_and_remembers_it(self):
        fake = Fake()
        code, _ = run(self.mod, fake, "read next")
        self.assertEqual(code, 0)
        self.assertIn(["read", "aura@honey.helm", "222.2_b.kikin-kushi"], fake.calls)
        meta = json.load(open(self.mod.LAST))
        self.assertEqual(meta["message-id"], "<222.2.99@kikin.helm>")

    def test_mistyped_name_is_refused_with_the_short_form(self):
        code, err = run(self.mod, Fake(), "read 2222.2_b")
        self.assertEqual(code, 2)
        self.assertIn("read next", err)

    def test_reply_derives_recipient_thread_subject_and_receipt(self):
        fake = Fake()
        run(self.mod, fake, "read next")
        code, _ = run(self.mod, fake, "reply", b"received ABC\n")
        self.assertEqual(code, 0)
        send = [c for c in fake.calls if c[0] == "send"][0]
        self.assertEqual(send[send.index("--to") + 1], "hermes@kikin.helm")
        self.assertEqual(send[send.index("--in-reply-to") + 1], "<222.2.99@kikin.helm>")
        self.assertEqual(send[send.index("--subject") + 1], "Re: Wake test ABC")
        self.assertEqual(send[send.index("--from") + 1], "aura@honey.helm")
        self.assertIn(["receipt", "aura", "<222.2.99@kikin.helm>", "handling_completed"], fake.calls)

    def test_reply_sends_only_once_per_read(self):
        fake = Fake()
        run(self.mod, fake, "read next")
        run(self.mod, fake, "reply", b"one\n")
        code, err = run(self.mod, fake, "reply", b"two\n")
        self.assertEqual(code, 0)
        self.assertIn("already replied", err)
        self.assertIn("nothing to do", err)
        self.assertEqual(len([c for c in fake.calls if c[0] == "send"]), 1)

    def test_uncertain_send_keeps_the_fence_and_records_no_receipt(self):
        fake = Fake(send_rc=1)
        run(self.mod, fake, "read next")
        self.assertEqual(run(self.mod, fake, "reply", b"first\n")[0], 1)
        code, err = run(self.mod, fake, "reply", b"second\n")
        self.assertEqual(code, 2)
        self.assertIn("may have been delivered", err)
        self.assertEqual(len([c for c in fake.calls if c[0] == "send"]), 1)
        self.assertFalse([c for c in fake.calls if c[0] == "receipt"])

    def test_rereading_the_same_message_cannot_reply_twice(self):
        fake = Fake()
        run(self.mod, fake, "read next")
        run(self.mod, fake, "reply", b"first\n")
        run(self.mod, fake, "read 2")
        code, out = run(self.mod, fake, "reply", b"second\n")
        self.assertEqual(code, 0)
        self.assertIn("already replied", out)
        self.assertEqual(len([c for c in fake.calls if c[0] == "send"]), 1)

    def test_a_concurrent_dispatch_in_flight_blocks_a_second_reply(self):
        fake = Fake()
        run(self.mod, fake, "read next")
        json.dump({"<222.2.99@kikin.helm>": {"state": "dispatching"}}, open(self.mod.REPLIED, "w"))
        code, _ = run(self.mod, fake, "reply", b"x\n")
        self.assertEqual(code, 2)
        self.assertFalse([c for c in fake.calls if c[0] == "send"])

    def test_a_damaged_fence_refuses_without_sending_or_overwriting(self):
        for content in ("{", "[]", "null", '"x"'):
            fake = Fake()
            run(self.mod, fake, "read next")
            with open(self.mod.REPLIED, "w") as fh:
                fh.write(content)
            code, err = run(self.mod, fake, "reply", b"x\n")
            self.assertEqual(code, 2, content)
            self.assertIn("ledger", err)
            self.assertFalse([c for c in fake.calls if c[0] == "send"], content)
            self.assertEqual(open(self.mod.REPLIED).read(), content)

    def test_a_falsey_entry_for_this_message_still_fences(self):
        for value in ({}, None, "", 0):
            fake = Fake()
            run(self.mod, fake, "read next")
            json.dump({"<222.2.99@kikin.helm>": value}, open(self.mod.REPLIED, "w"))
            self.assertEqual(run(self.mod, fake, "reply", b"x\n")[0], 2, repr(value))
            self.assertFalse([c for c in fake.calls if c[0] == "send"], repr(value))

    def test_validation_failures_stay_retryable(self):
        fake = Fake()
        run(self.mod, fake, "read next")
        code, out = run(self.mod, fake, "reply", b"   \n")
        self.assertEqual(code, 0)
        self.assertIn("nothing sent yet", out)
        self.assertEqual(run(self.mod, fake, "reply", b"real\n")[0], 0)
        self.assertEqual(len([c for c in fake.calls if c[0] == "send"]), 1)

    def test_reply_without_a_read_or_with_arguments_is_refused(self):
        self.assertEqual(run(self.mod, Fake(), "reply", b"x\n")[0], 2)
        fake = Fake()
        run(self.mod, fake, "read next")
        self.assertEqual(run(self.mod, fake, "reply --to someone@kikin.helm", b"x\n")[0], 2)

    def test_reply_never_answers_her_own_mail(self):
        json.dump({"from": "aura@honey.helm", "message-id": "<1.2@kikin.helm>", "subject": "s"},
                  open(self.mod.LAST, "w"))
        self.assertEqual(run(self.mod, Fake(), "reply", b"x\n")[0], 2)

    def sent_to(self, fake):
        send = [c for c in fake.calls if c[0] == "send"]
        return send[-1][send[-1].index("--to") + 1] if send else None

    def test_send_normalises_the_recipient_forms_a_model_writes(self):
        for written, expected in (("Bunta <Bunta@Honey.helm>", "bunta@honey.helm"),
                                  ("'bunta@honey.helm'", "bunta@honey.helm"),
                                  ("<bunta@honey.helm>", "bunta@honey.helm"),
                                  ("bunta", "bunta@kikin.helm")):
            fake = Fake()
            code, err = run(self.mod, fake, f'send --to "{written}" --subject Hi', b"hello\n")
            self.assertEqual(code, 0, (written, err))
            self.assertEqual(self.sent_to(fake), expected, written)

    def test_send_accepts_equals_forms_and_a_body_argument(self):
        fake = Fake()
        code, err = run(self.mod, fake, 'send --to=bunta@honey.helm --subject="Hi there" --body="hello Bunta"')
        self.assertEqual(code, 0, err)
        send = [c for c in fake.calls if c[0] == "send"][0]
        self.assertEqual(send[send.index("--subject") + 1], "Hi there")
        self.assertEqual(send[send.index("--from") + 1], "aura@honey.helm")

    def test_a_bad_recipient_is_refused_with_what_was_received_and_the_way_out(self):
        for written in ("bunta@honey", "nobody", "bunta@example.com"):
            fake = Fake()
            code, err = run(self.mod, fake, f"send --to {written} --subject Hi", b"x\n")
            self.assertEqual(code, 2, written)
            self.assertIn(written, err)
            self.assertIn("contacts", err)
            self.assertFalse([c for c in fake.calls if c[0] == "send"], written)

    def test_a_bad_send_usage_shows_a_working_example(self):
        code, err = run(self.mod, Fake(), "send --recipient bunta@honey.helm", b"x\n")
        self.assertEqual(code, 2)
        self.assertIn("Example:", err)

    def test_the_sender_still_cannot_be_chosen(self):
        fake = Fake()
        code, _ = run(self.mod, fake, "send --to bunta@honey.helm --subject Hi --from x@kikin.helm", b"x\n")
        self.assertEqual(code, 2)
        self.assertFalse([c for c in fake.calls if c[0] == "send"])

    def test_contacts_lists_mailboxes_and_an_example(self):
        code, out = run(self.mod, Fake(), "contacts")
        self.assertEqual(code, 0)
        self.assertIn("bunta@kikin.helm", out)
        self.assertIn("Example:", out)

    def test_no_unread_mail_is_not_a_failure(self):
        fake = Fake()
        run(self.mod, fake, "read next")
        with mock.patch.object(self.mod, "inbox_rows", return_value=[["seen", "222.2_b.kikin-kushi"]]):
            code, out = run(self.mod, fake, "read next")
        self.assertEqual(code, 0)
        self.assertIn("inbox is clear", out)

    def test_receipt_after_a_reply_is_already_done(self):
        for command in ("receipt last", "receipt last handling_completed",
                        "receipt '<222.2.99@kikin.helm>' handling_completed"):
            fake = Fake()
            run(self.mod, fake, "read next")
            if not os.path.exists(self.mod.REPLIED):
                run(self.mod, fake, "reply", b"ok\n")
            fake.calls.clear()
            code, out = run(self.mod, fake, command)
            self.assertEqual(code, 0, command)
            self.assertIn("nothing to do", out)
            self.assertFalse([c for c in fake.calls if c[0] == "receipt"], command)

    def test_a_different_receipt_state_after_a_reply_still_goes_through(self):
        fake = Fake()
        run(self.mod, fake, "read next")
        run(self.mod, fake, "reply", b"ok\n")
        code, _ = run(self.mod, fake, "receipt last handling_deferred")
        self.assertEqual(code, 0)
        self.assertIn(["receipt", "aura", "<222.2.99@kikin.helm>", "handling_deferred"], fake.calls)

    def test_receipt_without_a_reply_still_needs_a_state(self):
        fake = Fake()
        run(self.mod, fake, "read next")
        code, err = run(self.mod, fake, "receipt last")
        self.assertEqual(code, 2)
        self.assertIn("usage: receipt", err)

    def test_reply_accepts_a_body_argument(self):
        fake = Fake()
        run(self.mod, fake, "read next")
        code, err = run(self.mod, fake, 'reply --body "received ABC"')
        self.assertEqual(code, 0, err)
        self.assertEqual(len([c for c in fake.calls if c[0] == "send"]), 1)

    def test_bare_read_is_read_next(self):
        fake = Fake()
        code, _ = run(self.mod, fake, "read")
        self.assertEqual(code, 0)
        self.assertIn(["read", "aura@honey.helm", "222.2_b.kikin-kushi"], fake.calls)

    def test_a_row_past_the_end_names_the_range_and_the_newest_row(self):
        code, err = run(self.mod, Fake(), "read 7")
        self.assertEqual(code, 2)
        self.assertIn("rows 1-3", err)
        self.assertIn("row 3", err)
        self.assertIn("mailcortex-aura read 3", err)
        self.assertIn("2 unread", err)

    def test_a_row_past_the_end_opens_the_only_unread_mail(self):
        global INBOX
        saved = INBOX
        INBOX = INBOX.replace("new\t333.3_c", "seen\t333.3_c")
        fake = Fake()
        try:
            code, out = run(self.mod, fake, "read 9")
        finally:
            INBOX = saved
        self.assertEqual(code, 0)
        self.assertIn(["read", "aura@honey.helm", "222.2_b.kikin-kushi"], fake.calls)
        self.assertIn("no row 9", out)
        self.assertIn("only unread mail, row 2", out)

    def test_read_last_reopens_the_message_last_read(self):
        fake = Fake()
        run(self.mod, fake, "read next")
        code, _ = run(self.mod, fake, "read last")
        self.assertEqual(code, 0)
        self.assertEqual([c for c in fake.calls if c[0] == "read"][-1], ["read", "aura@honey.helm", "222.2_b.kikin-kushi"])

    def test_a_message_id_opens_its_message(self):
        global INBOX
        fake = Fake()
        saved = INBOX
        INBOX = INBOX.replace("222.2_b.kikin-kushi", "222222222222333.4242_b.kikin-kushi")
        try:
            run(self.mod, fake, "read '<222222222222.4242.99@kikin.helm>'")
        finally:
            INBOX = saved
        self.assertIn(["read", "aura@honey.helm", "222222222222333.4242_b.kikin-kushi"], fake.calls)

    def test_a_unique_fragment_opens_and_an_ambiguous_one_lists_rows(self):
        fake = Fake()
        run(self.mod, fake, "read 2.2_b.k")
        self.assertIn(["read", "aura@honey.helm", "222.2_b.kikin-kushi"], fake.calls)
        code, err = run(self.mod, Fake(), "read kikin-kushi")
        self.assertEqual(code, 2)
        self.assertIn("matches 3 messages", err)

    def test_an_unknown_name_offers_the_nearest_match(self):
        fake = Fake()
        run(self.mod, fake, "read 333.3_c.kikin-kush")
        self.assertIn(["read", "aura@honey.helm", "333.3_c.kikin-kushi"], fake.calls)
        code, err = run(self.mod, Fake(), "read 333.4_c")
        self.assertEqual(code, 2)
        self.assertIn("Nearest: row 3", err)

    def test_an_empty_send_asks_for_the_text_and_sends_nothing(self):
        fake = Fake()
        code, out = run(self.mod, fake, "send --to bunta@honey.helm --subject Hi", b"")
        self.assertEqual(code, 0)
        self.assertIn("nothing sent yet", out)
        self.assertIn("--body", out)
        self.assertFalse([c for c in fake.calls if c[0] == "send"])

    def test_inbox_rows_come_numbered(self):
        fake = Fake()
        code, out = run(self.mod, fake, "inbox")
        self.assertEqual(code, 0)
        self.assertIn("row 1\tseen\t111.1_a.kikin-kushi", out)
        self.assertIn("row 3\tnew\t333.3_c.kikin-kushi", out)
        self.assertNotIn("row 4", out)

    def test_refusals_log_the_shape_never_the_content(self):
        run(self.mod, Fake(), "send --to nobody --subject secret-words --body hidden-text")
        logged = open(self.mod.LOG).read()
        self.assertIn("[send --to <6> --subject <12> --body <11>]", logged)
        self.assertNotIn("hidden-text", logged)
        self.assertNotIn("secret-words", logged)


if __name__ == "__main__":
    unittest.main()
