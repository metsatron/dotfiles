#!/usr/bin/env python3
#!/usr/bin/env python3
"""The gate never guesses at Telegram message ids, against a loopback fake Telegram."""
import hashlib
import http.server
import importlib.util
import json
import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

LIB = Path(__file__).resolve().parents[3] / 'lib/dotcortex/telegram_permission_recall.py'
spec = importlib.util.spec_from_file_location('recall', LIB)
recall = importlib.util.module_from_spec(spec)
spec.loader.exec_module(recall)

CHAT = '111'
CARD = '\U0001f510 Approval needed: Bash'


class FakeTelegram:
    """Messages: id -> dict(kind=user|bot, text, buttons, date)."""

    def __init__(self, messages):
        self.messages = messages
        self.deleted = []
        self.stripped = []
        self.edited = []
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', '0'))) or b'{}')
                method = self.path.rsplit('/', 1)[-1]
                reply = fake.handle(method, body)
                data = json.dumps(reply).encode()
                self.send_response(200 if reply.get('ok') else 400)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = http.server.HTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f'http://127.0.0.1:{self.server.server_address[1]}'

    def handle(self, method, body):
        self.calls = getattr(self, 'calls', []) + [(method, body.get('message_id'))]
        if body.get('message_id') in getattr(self, 'limited', ()):
            return {'ok': False, 'description': 'Too Many Requests: retry after 30', 'parameters': {'retry_after': 30}}
        message = self.messages.get(body.get('message_id'))
        if str(body.get('chat_id')) != CHAT:
            return {'ok': False, 'description': 'Bad Request: chat not found'}
        if message is None:
            return {'ok': False, 'description': 'Bad Request: message to edit not found'}
        if method == 'editMessageReplyMarkup':
            if message['kind'] == 'user':
                return {'ok': False, 'description': "Bad Request: message can't be edited"}
            if not message['buttons']:
                return {'ok': False, 'description': 'Bad Request: message is not modified'}
            message['buttons'] = False
            self.stripped.append(body['message_id'])
            return {'ok': True, 'result': {'message_id': body['message_id'], 'text': message['text'], 'date': message['date']}}
        if method == 'editMessageText':
            if message['kind'] == 'user':
                return {'ok': False, 'description': "Bad Request: message can't be edited"}
            message['buttons'] = False
            message['text'] = body['text']
            self.edited.append((body['message_id'], body['text']))
            return {'ok': True, 'result': True}
        if method == 'deleteMessage':
            self.deleted.append(body['message_id'])
            del self.messages[body['message_id']]
            return {'ok': True, 'result': True}
        return {'ok': False, 'description': 'unknown method'}


class NoGuessingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.state = self.home / 'state'
        self.state.mkdir()
        (self.state / '.env').write_text('TELEGRAM_BOT_TOKEN=1:fixture\n')
        (self.state / 'access.json').write_text(json.dumps({'allowFrom': [CHAT]}))
        self.telegram = FakeTelegram({i: dict(kind='bot', text=CARD, buttons=True, date=1) for i in (5, 6)})
        self.addCleanup(self.telegram.server.server_close)
        self.addCleanup(self.telegram.server.shutdown)
        self.env = {'HOME': str(self.home), 'TELEGRAM_STATE_DIR': str(self.state),
                    'TELEGRAM_API_BASE': self.telegram.base, 'PATH': os.environ['PATH']}

    def test_the_hook_form_touches_no_message_and_leaves_live_buttons(self):
        event = {'session_id': 's', 'tool_name': 'Bash', 'tool_input': {'command': 'true'}}
        for argv in (['1.0'], ['1.0', 'denied'], ['--clear', '1', '9']):
            done = subprocess.run(['/usr/bin/python3', str(LIB), *argv], input=json.dumps(event),
                                  text=True, env=self.env, capture_output=True, timeout=30)
            self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(getattr(self.telegram, 'calls', []), [])
        self.assertEqual(self.telegram.stripped, [])

    def test_an_outcome_is_written_only_to_a_recorded_card(self):
        receipts = self.home / '.local/state/dotcortex'
        receipts.mkdir(parents=True)
        key = hashlib.sha256(('1:fixture:' + CHAT).encode()).hexdigest()
        (receipts / 'approval-telegram-receipts.jsonl').write_text(
            json.dumps({'request_sha': 'a' * 16, 'bot_key': key, 'message_id': 5}) + '\n')
        with mock.patch.dict(os.environ, self.env), mock.patch.object(Path, 'home', return_value=self.home), \
                mock.patch.object(recall, 'LOG', self.home / 'log.jsonl'):
            self.assertTrue(recall.settle({'notification_sha': 'a' * 16}, 'desk_approved'))
            self.assertFalse(recall.settle({'notification_sha': 'b' * 16, 'first_seen': '2026-01-01T00:00:00+00:00',
                                            'request': {'transcript_path': '/nowhere'}}, 'desk_approved'))
        self.assertEqual({message_id for _, message_id in self.telegram.calls}, {5})
        self.assertTrue(self.telegram.messages[6]['buttons'])


if __name__ == '__main__':
    unittest.main()
