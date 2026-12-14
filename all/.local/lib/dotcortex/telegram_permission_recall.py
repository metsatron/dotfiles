#!/usr/bin/env python3
"""Write a recorded outcome onto the gate notifier's own Telegram cards.

Usage: telegram_permission_recall.py --outcome   (JSON {item, outcome} on stdin)
See agents-approval-telegram-recall.org. It never guesses a message id.
"""
import json
import hashlib
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

LOG = Path(os.path.expanduser('~/.local/state/dotcortex/telegram-permission-recall.jsonl'))


def _log(**row):
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open('a', encoding='utf-8') as handle:
            handle.write(json.dumps({'ts': time.strftime('%Y-%m-%dT%H:%M:%S%z'), **row}) + '\n')
    except OSError:
        pass


def _token(state_dir):
    try:
        text = (state_dir / '.env').read_text(encoding='utf-8')
    except OSError:
        return None
    for line in text.splitlines():
        match = re.fullmatch(r'\s*TELEGRAM_BOT_TOKEN\s*=\s*(\S+)\s*', line)
        if match:
            return match.group(1)
    return None


def _chat(state_dir):
    try:
        access = json.loads((state_dir / 'access.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    chats = access.get('allowFrom') if isinstance(access, dict) else None
    if not isinstance(chats, list) or len(chats) != 1 or not re.fullmatch(r'-?\d+', str(chats[0])):
        return None
    return str(chats[0])


def _call(base, token, method, payload):
    request = urllib.request.Request(
        f'{base}/bot{token}/{method}', data=json.dumps(payload).encode(),
        headers={'Content-Type': 'application/json'}, method='POST')
    try:
        with urllib.request.urlopen(request, timeout=3) as response:
            return json.loads(response.read() or b'{}')
    except urllib.error.HTTPError as exc:
        try:
            return json.loads(exc.read() or b'{}')
        except ValueError:
            return {'ok': False, 'description': f'http {exc.code}'}
    except (OSError, ValueError):
        return {'ok': False, 'description': 'transport'}


OUTCOMES = {
    'hold_timeout': '⏱️ Denied on idle, queued for the Desk',
    'timeout': '⏱️ Denied on idle, queued for the Desk',
    'away_flag': '⏸️ Denied while away, queued for the Desk',
    'unavailable': '⚠️ Delivery unavailable, queued for the Desk',
    'hold_unavailable': '⚠️ Delivery unavailable, queued for the Desk',
    'done_by_another_route': '✅ Done by another route',
    'resolved': '✅ Resolved on the Desk',
    'desk_approved': '✅ Approved from the Desk',
    'desk_declined': '❌ Declined from the Desk',
    'denied': '⏸️ Denied, queued for the Desk',
    'human_denied': '⛔ Denied, queued for the Desk',
}


def markdown_text(text):
    return re.sub(r'([_*\[\]()~`>#+\-=|{}.!\\])',r'\\\1',text)


def edit_outcome(base, token, chat, message_id, outcome):
    return _call(base,token,'editMessageText',{
        'chat_id':chat,'message_id':message_id,
        'text':markdown_text(OUTCOMES.get(outcome,OUTCOMES['denied'])),
        'parse_mode':'MarkdownV2','reply_markup':{'inline_keyboard':[]}}).get('ok') is True


def settle(item, outcome):
    """Write the outcome onto the cards the gate's own notifier sent, found by their recorded ids."""
    session=item.get('session','')
    state=os.environ.get('TELEGRAM_STATE_DIR')
    token=os.environ.get('APPROVAL_TELEGRAM_BOT_TOKEN')
    chat=os.environ.get('APPROVAL_TELEGRAM_CHAT_ID')
    base=os.environ.get('APPROVAL_TELEGRAM_API_BASE')
    if not (token and chat and base) and state:
        token,chat=_token(Path(state)),_chat(Path(state))
        base=os.environ.get('TELEGRAM_API_BASE','https://api.telegram.org')
    if not token or not chat or not base:
        _log(session=session,action='cleanup_failed',why='credentials_unavailable');return False
    digest=item.get('notification_sha')
    bot_key=hashlib.sha256((token+':'+chat).encode()).hexdigest()
    ids=set()
    receipts=Path.home()/'.local/state/dotcortex/approval-telegram-receipts.jsonl'
    try:
        for line in receipts.read_text().splitlines():
            row=json.loads(line)
            if digest and row.get('request_sha')==digest and row.get('bot_key')==bot_key and type(row.get('message_id')) is int:ids.add(row['message_id'])
    except FileNotFoundError:pass
    except (OSError,ValueError):
        _log(session=session,action='cleanup_failed',why='receipts_unreadable');return False
    if not ids:
        _log(session=session,action='cleanup_failed',why='no_bound_message');return False
    ok=True
    for message_id in sorted(ids):
        edited=edit_outcome(base,token,chat,message_id,outcome);ok=ok and edited
        _log(session=session,action='outcome_edited' if edited else 'cleanup_failed',message_id=message_id)
    return ok


def main(argv):
    if len(argv)==2 and argv[1]=='--outcome':
        try:
            value=json.loads(sys.stdin.read(1024*1024));return 0 if settle(value['item'],value['outcome']) else 1
        except (OSError,ValueError,KeyError,TypeError):
            _log(action='cleanup_failed',why='invalid_outcome_request');return 1
    # The hooks still start this after a decision with the hook's start time. The plugin fork owns
    # those cards; guessing at message ids from here stripped the buttons off the live one.
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
