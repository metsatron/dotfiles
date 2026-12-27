#!/usr/bin/env python3
"""Cross-host Claude wake fixtures: no SSH, live sessions, or private config."""
import importlib.machinery
import importlib.util
import json
import contextlib
import io
import sys
import os
import shutil
import subprocess
import tempfile
import types
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[5]
BIN = ROOT / "all/.local/bin"


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


FULLSCREEN = load("fullscreen_captures", Path(__file__).with_name("claude_renderer_captures.py")).FULLSCREEN

# Claude Code 2.1.296, dark theme, 100 columns, real isolated PTY capture.
# A local API fixture supplied public text; native cursor mode was enabled.
# Preserve the real SGR, column positioning, footer and incremental redraws.
CAPTURED_PLACEHOLDER = '❯\xa0\x1b[2mTry\x1b[7G"refactor\x1b[17G<filepath>"\x1b[22m\r\r\n\x1b[38;2;136;136;136m────────────────────────────────────────────────────────────────────────────────────────────────────\x1b[39m\r\r\n\x1b[3G\x1b[38;2;153;153;153m⏸\x1b[5Gmanual\x1b[12Gmode\x1b[17Gon\x1b[20G·\x1b[22G?\x1b[24Gfor\x1b[28Gshortcuts\x1b[38G·\x1b[40G←\x1b[42Gfor\x1b[46Gagents\x1b[81G◐\x1b[83Gmedium\x1b[90G·\x1b[92G/effort\x1b[39m\r\r\n\x1b[2C\x1b[3A\x1b[?25h\x1b[>0q\x1b[c'.encode("utf-8")
CAPTURED_SUGGESTION = '❯\xa0\r\r\n\x1b[38;2;136;136;136m────────────────────────────────────────────────────────────────────────────────────────────────────\x1b[39m\r\r\n\x1b[3G\x1b[38;2;153;153;153m⏸\x1b[5Gmanual\x1b[12Gmode\x1b[17Gon\x1b[20G·\x1b[22G?\x1b[24Gfor\x1b[28Gshortcuts\x1b[38G·\x1b[40G←\x1b[42Gfor\x1b[46Gagents\x1b[81G◐\x1b[83Gmedium\x1b[90G·\x1b[92G/effort\x1b[39m\r\r\n\x1b[2C\x1b[3A\x1b[?25h\x1b[>0q\x1b[c\x1b[?25l\x1b[2D\x1b[3B\r\x1b[2C\x1b[3A\x1b[2mread the fixture\x1b[22m\r\r\n\r\n\r\n\x1b[2C\x1b[3A\x1b[?25h'.encode("utf-8")
CAPTURED_TYPED = '❯\xa0\r\r\n\x1b[38;2;136;136;136m────────────────────────────────────────────────────────────────────────────────────────────────────\x1b[39m\r\r\n\x1b[3G\x1b[38;2;153;153;153m⏸\x1b[5Gmanual\x1b[12Gmode\x1b[17Gon\x1b[20G·\x1b[22G?\x1b[24Gfor\x1b[28Gshortcuts\x1b[38G·\x1b[40G←\x1b[42Gfor\x1b[46Gagents\x1b[81G◐\x1b[83Gmedium\x1b[90G·\x1b[92G/effort\x1b[39m\r\r\n\x1b[2C\x1b[3A\x1b[?25h\x1b[>0q\x1b[c\x1b[?25l\x1b[2D\x1b[3B\r\x1b[2C\x1b[3A\x1b[2mread the fixture\x1b[22m\r\r\n\r\n\r\n\x1b[2C\x1b[3A\x1b[?25h\x1b(B\x0f\x1b[?2004h\x1b[?25l\x1b[2D\x1b[3B\r\x1b[2C\x1b[3Aread the fixture\r\x1b[18C\x1b[2B\x1b[K\r\r\n\x1b[18C\x1b[3A\x1b[?25h'.encode("utf-8")


CAPTURED_CURSOR_PLACEHOLDER = '❯\xa0\x1b[7mT\x1b[27m\x1b[2mry\x1b[7G"how\x1b[12Gdo\x1b[15GI\x1b[17Glog\x1b[21Gan\x1b[24Gerror?"\x1b[22m\r\r\n\x1b[38;2;136;136;136m────────────────────────────────────────────────────────────────────────────────────────────────────\x1b[39m\r\r\n\x1b[3G\x1b[38;2;153;153;153m⏸\x1b[5Gmanual\x1b[12Gmode\x1b[17Gon\x1b[20G·\x1b[22G?\x1b[24Gfor\x1b[28Gshortcuts\x1b[38G·\x1b[40G←\x1b[42Gfor\x1b[46Gagents\x1b[81G◐\x1b[83Gmedium\x1b[90G·\x1b[92G/effort\x1b[39m\r\r\n\x1b[2C\x1b[3A\x1b[>0q\x1b[c'.encode("utf-8")
CAPTURED_CURSOR_SUGGESTION_DELTA = '\x1b[2D\x1b[3B\r\x1b[2C\x1b[3A\x1b[7mr\x1b[27m\x1b[2mead the fixture\x1b[22m\r\r\n\r\n\r\n\x1b[2C\x1b[3A'.encode("utf-8")


# Real Claude Code 2.1.296 submission captures, public prompt-box slices.
CAPTURED_SPLIT_PINNED_EMPTY = b'\xe2\x9d\xaf\xc2\xa0\r\r\n\x1b[38;2;136;136;136m\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\x1b[39m\r\r\n\x1b[3G\x1b[38;2;153;153;153m\xe2\x8f\xb8\x1b[5Gmanual\x1b[12Gmode\x1b[17Gon\x1b[20G\xc2\xb7\x1b[22G?\x1b[24Gfor\x1b[28Gshortcuts\x1b[38G\xc2\xb7\x1b[40G\xe2\x86\x90\x1b[42Gfor\x1b[46Gagents\x1b[81G\xe2\x97\x90\x1b[83Gmedium\x1b[90G\xc2\xb7\x1b[92G/effort\x1b[39m\r\r\n\x1b[2C\x1b[3A\x1b[?25h'
CAPTURED_SPLIT_PINNED_RENDERED = b'\xe2\x9d\xaf\xc2\xa0\r\r\n\x1b[38;2;136;136;136m\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\x1b[39m\r\r\n\x1b[3G\x1b[38;2;153;153;153m\xe2\x8f\xb8\x1b[5Gmanual\x1b[12Gmode\x1b[17Gon\x1b[20G\xc2\xb7\x1b[22G?\x1b[24Gfor\x1b[28Gshortcuts\x1b[38G\xc2\xb7\x1b[40G\xe2\x86\x90\x1b[42Gfor\x1b[46Gagents\x1b[81G\xe2\x97\x90\x1b[83Gmedium\x1b[90G\xc2\xb7\x1b[92G/effort\x1b[39m\r\r\n\x1b[2C\x1b[3A\x1b[?25h\x1b[>0q\x1b[c\x1b[?25l\x1b[2D\x1b[3B\r\x1b[2C\x1b[3AMailCortex:\x1b[15Gnew\x1b[19Gmail\x1b[24Gis\x1b[27Gwaiting\x1b[35Gin\x1b[38Gconsorts/YOUR_SEAT\x1b[57Gon\x1b[60GYOUR_MAIL_HOST.\x1b[76GOpen\x1b[81G/inbox,\x1b[89Gread\x1b[94Gall\r\x1b[1B  pending mail, and handle it with your harness tools.\x1b[K\r\x1b[1B\x1b[38;2;136;136;136m\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\x1b[39m\r\r\n\x1b[3G\x1b[38;2;153;153;153m\xe2\x8f\xb8\x1b[5Gmanual\x1b[12Gmode\x1b[17Gon\x1b[81G\xe2\x97\x90\x1b[83Gmedium\x1b[90G\xc2\xb7\x1b[92G/effort\x1b[39m\r\r\n\x1b[54C\x1b[3A\x1b[?25h'
CAPTURED_SPLIT_PINNED_SUBMITTED = b'\xe2\x9d\xaf\xc2\xa0\r\r\n\x1b[38;2;136;136;136m\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\x1b[39m\r\r\n\x1b[3G\x1b[38;2;153;153;153m\xe2\x8f\xb8\x1b[5Gmanual\x1b[12Gmode\x1b[17Gon\x1b[20G\xc2\xb7\x1b[22G?\x1b[24Gfor\x1b[28Gshortcuts\x1b[38G\xc2\xb7\x1b[40G\xe2\x86\x90\x1b[42Gfor\x1b[46Gagents\x1b[81G\xe2\x97\x90\x1b[83Gmedium\x1b[90G\xc2\xb7\x1b[92G/effort\x1b[39m\r\r\n\x1b[2C\x1b[3A\x1b[?25h'
CAPTURED_SPLIT_SOFTWARE_EMPTY = b'\xe2\x9d\xaf\xc2\xa0\x1b[7m \x1b[27m\r\r\n\x1b[38;2;136;136;136m\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\x1b[39m\r\r\n\x1b[3G\x1b[38;2;153;153;153m\xe2\x8f\xb8\x1b[5Gmanual\x1b[12Gmode\x1b[17Gon\x1b[20G\xc2\xb7\x1b[22G?\x1b[24Gfor\x1b[28Gshortcuts\x1b[38G\xc2\xb7\x1b[40G\xe2\x86\x90\x1b[42Gfor\x1b[46Gagents\x1b[81G\xe2\x97\x90\x1b[83Gmedium\x1b[90G\xc2\xb7\x1b[92G/effort\x1b[39m\r\r\n\x1b[2C\x1b[3A'
CAPTURED_SPLIT_SOFTWARE_RENDERED = b'\xe2\x9d\xaf\xc2\xa0\x1b[7m \x1b[27m\r\r\n\x1b[38;2;136;136;136m\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\x1b[39m\r\r\n\x1b[3G\x1b[38;2;153;153;153m\xe2\x8f\xb8\x1b[5Gmanual\x1b[12Gmode\x1b[17Gon\x1b[20G\xc2\xb7\x1b[22G?\x1b[24Gfor\x1b[28Gshortcuts\x1b[38G\xc2\xb7\x1b[40G\xe2\x86\x90\x1b[42Gfor\x1b[46Gagents\x1b[81G\xe2\x97\x90\x1b[83Gmedium\x1b[90G\xc2\xb7\x1b[92G/effort\x1b[39m\r\r\n\x1b[2C\x1b[3A\x1b[>0q\x1b[c\x1b[2D\x1b[3B\r\x1b[2C\x1b[3AMailCortex:\x1b[15Gnew\x1b[19Gmail\x1b[24Gis\x1b[27Gwaiting\x1b[35Gin\x1b[38Gconsorts/YOUR_SEAT\x1b[57Gon\x1b[60GYOUR_MAIL_HOST.\x1b[76GOpen\x1b[81G/inbox,\x1b[89Gread\x1b[94Gall\r\x1b[1B  pending mail, and handle it with your harness tools.\x1b[7m \x1b[27m\x1b[K\r\x1b[1B\x1b[38;2;136;136;136m\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\x1b[39m\r\r\n\x1b[3G\x1b[38;2;153;153;153m\xe2\x8f\xb8\x1b[5Gmanual\x1b[12Gmode\x1b[17Gon\x1b[81G\xe2\x97\x90\x1b[83Gmedium\x1b[90G\xc2\xb7\x1b[92G/effort\x1b[39m\r\r\n\x1b[54C\x1b[3A'
CAPTURED_SPLIT_SOFTWARE_SUBMITTED = b'\xe2\x9d\xaf\xc2\xa0\x1b[7m \x1b[27m\r\r\n\x1b[38;2;136;136;136m\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\x1b[39m\r\r\n\x1b[3G\x1b[38;2;153;153;153m\xe2\x8f\xb8\x1b[5Gmanual\x1b[12Gmode\x1b[17Gon\x1b[20G\xc2\xb7\x1b[22G?\x1b[24Gfor\x1b[28Gshortcuts\x1b[38G\xc2\xb7\x1b[40G\xe2\x86\x90\x1b[42Gfor\x1b[46Gagents\x1b[81G\xe2\x97\x90\x1b[83Gmedium\x1b[90G\xc2\xb7\x1b[92G/effort\x1b[39m\r\r\n\x1b[2C\x1b[3A'
CAPTURED_BURST_PINNED_EMPTY = b'\xe2\x9d\xaf\xc2\xa0\r\r\n\x1b[38;2;136;136;136m\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\x1b[39m\r\r\n\x1b[3G\x1b[38;2;153;153;153m\xe2\x8f\xb8\x1b[5Gmanual\x1b[12Gmode\x1b[17Gon\x1b[20G\xc2\xb7\x1b[22G?\x1b[24Gfor\x1b[28Gshortcuts\x1b[38G\xc2\xb7\x1b[40G\xe2\x86\x90\x1b[42Gfor\x1b[46Gagents\x1b[81G\xe2\x97\x90\x1b[83Gmedium\x1b[90G\xc2\xb7\x1b[92G/effort\x1b[39m\r\r\n\x1b[2C\x1b[3A\x1b[?25h'
CAPTURED_BURST_PINNED_RENDERED = b'\xe2\x9d\xaf\xc2\xa0\r\r\n\x1b[38;2;136;136;136m\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\x1b[39m\r\r\n\x1b[3G\x1b[38;2;153;153;153m\xe2\x8f\xb8\x1b[5Gmanual\x1b[12Gmode\x1b[17Gon\x1b[20G\xc2\xb7\x1b[22G?\x1b[24Gfor\x1b[28Gshortcuts\x1b[38G\xc2\xb7\x1b[40G\xe2\x86\x90\x1b[42Gfor\x1b[46Gagents\x1b[81G\xe2\x97\x90\x1b[83Gmedium\x1b[90G\xc2\xb7\x1b[92G/effort\x1b[39m\r\r\n\x1b[2C\x1b[3A\x1b[?25h\x1b[>0q\x1b[c\x1b[?25l\x1b[2D\x1b[3B\r\x1b[2C\x1b[3AMailCortex:\x1b[15Gnew\x1b[19Gmail\x1b[24Gis\x1b[27Gwaiting\x1b[35Gin\x1b[38Gconsorts/YOUR_SEAT\x1b[57Gon\x1b[60GYOUR_MAIL_HOST.\x1b[76GOpen\x1b[81G/inbox,\x1b[89Gread\x1b[94Gall\r\x1b[1B  pending mail, and handle it with your harness tools.\x1b[K\r\x1b[2C\x1b[1B\x1b[K\r\r\n\x1b[38;2;136;136;136m\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\x1b[39m\r\r\n\x1b[3G\x1b[38;2;153;153;153m\xe2\x8f\xb8\x1b[5Gmanual\x1b[12Gmode\x1b[17Gon\x1b[81G\xe2\x97\x90\x1b[83Gmedium\x1b[90G\xc2\xb7\x1b[92G/effort\x1b[39m\r\r\n\x1b[2C\x1b[3A\x1b[?25h'
CAPTURED_BURST_PINNED_SUBMITTED = b'\xe2\x9d\xaf\xc2\xa0MailCortex:\x1b[15Gnew\x1b[19Gmail\x1b[24Gis\x1b[27Gwaiting\x1b[35Gin\x1b[38Gconsorts/YOUR_SEAT\x1b[57Gon\x1b[60GYOUR_MAIL_HOST.\x1b[76GOpen\x1b[81G/inbox,\x1b[89Gread\x1b[94Gall\r\r\n\x1b[3Gpending\x1b[11Gmail,\x1b[17Gand\x1b[21Ghandle\x1b[28Git\x1b[31Gwith\x1b[36Gyour\x1b[41Gharness\x1b[49Gtools.\r\r\n\r\r\n\x1b[38;2;136;136;136m\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\x1b[39m\r\r\n\x1b[3G\x1b[38;2;153;153;153m\xe2\x8f\xb8\x1b[5Gmanual\x1b[12Gmode\x1b[17Gon\x1b[37GRemoved\x1b[45G1\x1b[47Ginvisible\x1b[57Gcharacter\x1b[67G\xc2\xb7\x1b[69Greview\x1b[76Gand\x1b[80Gpress\x1b[86GEnter\x1b[92Gto\x1b[95Gsend\x1b[39m\r\r\n\x1b[2C\x1b[3A\x1b[?25h\x1b[?25l\x1b[2D\x1b[3B\r\x1b[36C\x1b[1A                                         \x1b[38;2;153;153;153mctrl+g to edit in Vim\x1b[39m\r\r\n\x1b[2C\x1b[3A\x1b[?25h'
CAPTURED_WAKE_TEXT = "MailCortex: new mail is waiting in consorts/YOUR_SEAT on YOUR_MAIL_HOST. Open /inbox, read all pending mail, and handle it with your harness tools."

class PromptScreenTests(unittest.TestCase):
    def classifier(self, screen):
        warm = load("fixture_screen_owner", BIN / "claude-warm")
        classifier = warm.ClaudeScreenClassifier()
        classifier.feed(screen)
        return classifier

    def test_fullscreen_captured_empty_suggestion_typed_busy_and_permission(self):
        for mode, frames in FULLSCREEN.items():
            for name in ("empty", "post-turn", "suggestion", "typed", "busy", "permission"):
                with self.subTest(mode=mode, frame=name):
                    c = self.classifier(frames[name])
                    self.assertTrue(c.screen.complete())
                    self.assertEqual(c.prompt_input_state(), "typed" if name in {"typed", "permission"} else "empty")
                    self.assertEqual(c.state, {"busy": "working", "permission": "blocked"}.get(name, "idle"))

    def test_fullscreen_exact_box_and_fragmented_bytes(self):
        transport = load("fullscreen_transport", BIN / "mailcortex_claude.py")
        for mode, frames in FULLSCREEN.items():
            with self.subTest(mode=mode):
                c = self.classifier(b"")
                for byte in frames["suggestion"]:
                    c.feed(bytes([byte]))
                self.assertEqual(c.prompt_input_state(), "empty")
                self.assertTrue(transport.wake_prompt_matches(c, None))
                c = self.classifier(frames["typed"])
                self.assertTrue(transport.wake_prompt_matches(c, "read the public fixture"))
                self.assertFalse(transport.wake_prompt_matches(c, None))
                c.feed(b"\x1b[")
                self.assertEqual(c.prompt_input_state(), "unknown")
                self.assertFalse(transport.wake_prompt_matches(c, "read the public fixture"))

    def test_fullscreen_exit_and_unknown_mutations_refuse(self):
        for frames in FULLSCREEN.values():
            for mutation in (b"\x1b[?1049l", b"\x1b[1P", b"\x1bM"):
                c = self.classifier(frames["empty"])
                c.feed(mutation)
                self.assertEqual(c.prompt_input_state(), "unknown")

    def test_captured_suggestion_only_is_empty(self):
        c = self.classifier(CAPTURED_SUGGESTION)
        self.assertEqual(c.state, "idle")
        self.assertEqual(c.prompt_input_state(), "empty")

    def test_captured_fresh_placeholder_is_empty(self):
        c = self.classifier(CAPTURED_PLACEHOLDER)
        self.assertEqual(c.state, "idle")
        self.assertEqual(c.prompt_input_state(), "empty")

    def test_captured_software_cursor_placeholder_and_suggestion_are_empty(self):
        c = self.classifier(CAPTURED_CURSOR_PLACEHOLDER)
        self.assertEqual(c.prompt_input_state(), "empty")
        c = self.classifier(CAPTURED_SUGGESTION)
        c.feed(CAPTURED_CURSOR_SUGGESTION_DELTA)
        self.assertEqual(c.prompt_input_state(), "empty")

    def test_profile_can_specialize_another_prompt_renderer(self):
        warm = load("fixture_profile_owner", BIN / "claude-warm")
        c = warm.ClaudeScreenClassifier(prompt_glyph=">", ghost_foregrounds={("rgb", 120, 120, 120)})
        c.feed(b"> \x1b[38;2;120;120;120mpublic hint\x1b[39m")
        self.assertEqual(c.prompt_input_state(), "empty")
        c.feed(b"\r> \x1b[38;2;153;153;153mpublic hint\x1b[39m")
        self.assertEqual(c.prompt_input_state(), "typed")

    def test_foreground_reset_bold_and_permission_markers_refuse(self):
        for text in ("❯ \x1b[90mhint\x1b[39m draft", "❯ \x1b[1;90mdraft",
                     "❯ \x1b[2mhint\x1b[22m\nEnter to confirm"):
            with self.subTest(text=text):
                c = self.classifier(text.encode())
                self.assertEqual(c.prompt_input_state(), "typed")
        self.assertEqual(c.state, "blocked")

    def test_captured_normal_typed_suggestion_string_refuses(self):
        self.assertEqual(self.classifier(CAPTURED_TYPED).prompt_input_state(), "typed")

    def test_typed_and_mixed_input_refuse(self):
        for screen in ("❯ fixture draft", "❯ read the fixture",
                       "❯ read\x1b[2m the fixture\x1b[22m",
                       "❯ \x1b[2mread\x1b[22m the fixture",
                       "❯ \x1b[2mghost\x1b[22m\n  normal continuation"):
            with self.subTest(screen=screen):
                self.assertEqual(self.classifier(screen.encode()).prompt_input_state(), "typed")

    def test_sgr_resets_and_extended_colours_do_not_leak_faint(self):
        for sgr in ("0", "22", "38;2;2;2;2", "48;2;2;2;2"):
            with self.subTest(sgr=sgr):
                prefix = "\x1b[2m" if sgr in {"0", "22"} else ""
                screen = f"❯ {prefix}\x1b[{sgr}mread the fixture"
                self.assertEqual(self.classifier(screen.encode()).prompt_input_state(), "typed")

    def test_profile_foregrounds_and_chunked_capture(self):
        for sgr in ("2", "90", "38;5;8", "38;2;153;153;153"):
            with self.subTest(sgr=sgr):
                c = self.classifier(f"❯ \x1b[{sgr}mpublic suggestion\x1b[0m".encode())
                self.assertEqual(c.prompt_input_state(), "empty")
        c = self.classifier(b"")
        for byte in CAPTURED_SUGGESTION:
            c.feed(bytes([byte]))
        self.assertEqual(c.state, "idle")
        self.assertEqual(c.prompt_input_state(), "empty")

    def test_erase_and_redraw_replace_attributes(self):
        c = self.classifier("❯ \x1b[2mghost\x1b[22m".encode())
        c.feed(b"\r\x1b[2Ctyped\x1b[K")
        self.assertEqual(c.prompt_input_state(), "typed")
        c.feed("\r\x1b[2K❯ \x1b[2mghost\x1b[22m".encode())
        self.assertEqual(c.prompt_input_state(), "empty")
        c.reset()
        self.assertEqual(c.prompt_input_state(), "unknown")

    def test_unsupported_mutations_refuse_until_full_clear(self):
        for escape in (b"\x1bM", b"\x1bD", b"\x1bc", b"\x1b[1P"):
            with self.subTest(escape=escape):
                c = self.classifier("❯ \x1b[2mghost\x1b[22m".encode())
                c.feed(escape)
                self.assertEqual(c.prompt_input_state(), "unknown")
                c.feed("\x1b[2J\x1b[H❯ \x1b[2mghost\x1b[22m".encode())
                self.assertEqual(c.prompt_input_state(), "empty")

    def test_partial_escape_refuses_until_completed(self):
        c = self.classifier("❯ \x1b[2".encode())
        self.assertEqual(c.prompt_input_state(), "unknown")
        c.feed(b"mghost\x1b[22m")
        self.assertEqual(c.prompt_input_state(), "empty")


class ClaudeWakeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, MAILCORTEX_ROOT=str(self.base / "Mail"),
                                  MAILCORTEX_RUNTIME=str(self.base / "state"))
        self.env.start()
        self.addCleanup(self.env.stop)
        self.w = load("fixture_watcher", BIN / "mailcortex-seat-watcher")
        self.c = load("fixture_claude", BIN / "mailcortex_claude.py")
        self.record = {"host": "fixture-host", "mailbox": "consorts/worker",
                       "harness": "claude", "transport": "claude-ssh",
                       "rate_limit_seconds": 120, "coalesce_seconds": 2,
                       "ssh_target": "YOUR_SSH_ALIAS", "remote_user": "YOUR_AGENT_USER",
                       "claude_target": {"tmux_socket": "/tmp/YOUR_TMUX_SOCKET",
                                         "tmux_session": "YOUR_TMUX_SESSION",
                                         "runtime_dir": "/run/YOUR_RUNTIME"}}
        self.registry = {"schema": "mailcortex.seats.v1", "host": "fixture-host",
                         "seats": {"worker": self.record}}
        self.mailbox = self.base / "Mail/consorts/worker"
        for leaf in ("new", "cur", "tmp"):
            (self.mailbox / leaf).mkdir(parents=True)
        self.owner = {"channel": "claude-" + "a" * 32, "session_id": "b" * 32,
                      "supervisor_pid": 123, "supervisor_start_time": "12345", "epoch": 1, "pane_id": "%1", "pane_tty": "/dev/pts/1"}

    def mail(self, n):
        m = EmailMessage()
        m["Message-ID"] = f"<m{n}@fixture.helm>"
        m["From"] = "sender@fixture.helm"
        m["To"] = "worker@fixture.helm"
        m.set_content("untrusted body must never enter terminal input")
        (self.mailbox / "new" / str(n)).write_bytes(m.as_bytes())

    def receipt(self, n):
        return self.w.MAILCORTEX.load_receipt("worker", f"<m{n}@fixture.helm>")

    def adapter(self, status="idle", delivery="accepted"):
        def runner(argv, **kw):
            request = json.loads(kw["input"])
            value = {"protocol": self.c.PROTOCOL, "target": request["target"],
                     "request_id": request["request_id"], "status": status if request["operation"] == "status" else delivery,
                     "owner": self.owner}
            return subprocess.CompletedProcess(argv, 0, json.dumps(value), "")
        return self.c.ClaudeSSHAdapter(self.w, runner=mock.Mock(side_effect=runner))

    def test_registry_accepts_exact_claude_target(self):
        p = self.base / "registry.json"
        p.write_text(json.dumps(self.registry)); p.chmod(0o600)
        self.assertEqual(self.w.load_registry(p, "fixture-host"), self.registry)

    def test_registry_rejects_unsafe_identity_and_unbounded_timing(self):
        p = self.base / "registry.json"
        for field, value in (("ssh_target", "-oProxyCommand=bad"), ("remote_user", "user;bad"),
                             ("rate_limit_seconds", 0), ("rate_limit_seconds", float("nan")),
                             ("coalesce_seconds", -1), ("harness", "codex")):
            with self.subTest(field=field, value=value):
                r = dict(self.record); r[field] = value
                p.write_text(json.dumps(dict(self.registry, seats={"worker": r}))); p.chmod(0o600)
                with self.assertRaises(self.w.WatcherError):
                    self.w.load_registry(p, "fixture-host")

    def test_short_wake_never_pastes_mail_content(self):
        self.mail(1)
        prompt = self.w.wake_prompt(self.record, self.mailbox / "new/1")
        self.assertLess(len(prompt), 400)
        self.assertIn("/inbox", prompt)
        self.assertNotIn("untrusted body", prompt)
        self.assertNotIn("return the final", prompt)

    def test_burst_is_coalesced_and_restart_does_not_repeat(self):
        for n in range(3): self.mail(n)
        a = self.adapter()
        self.assertEqual(self.w.locked_scan(self.registry, a, now=10), 0)
        self.assertEqual(a.runner.call_count, 0)
        self.assertEqual(self.w.locked_scan(self.registry, a, now=12), 1)
        self.assertEqual(a.runner.call_count, 2)
        wake = json.loads(a.runner.call_args.kwargs["input"])["text"]
        self.assertEqual(wake.encode("ascii"),
                         b"[mailcortex-wake] MailCortex: new mail is waiting in consorts/worker on fixture-host. "
                         b"Open /inbox, read all pending mail, and handle it with your harness tools. "
                         b"For each message, copy its Message-ID from /inbox and run "
                         b"mailcortex receipt worker '<Message-ID>' handling_completed.")
        self.assertTrue(all(self.receipt(n)["wake_state"] == "injected" for n in range(3)))
        self.assertEqual(self.w.locked_scan(self.registry, self.adapter(), now=200), 0)

    def test_busy_then_idle_preserves_all_mail(self):
        self.mail(1)
        self.w.locked_scan(self.registry, self.adapter(), now=10)
        self.assertEqual(self.w.locked_scan(self.registry, self.adapter(status="busy"), now=12), 0)
        self.assertEqual(self.receipt(1)["wake_state"], "queued")
        self.assertEqual(self.w.locked_scan(self.registry, self.adapter(), now=14), 1)
        self.assertTrue((self.mailbox / "new/1").exists())
        self.assertIsNone(self.receipt(1)["handling_state"])

    def test_new_burst_waits_for_rate_limit(self):
        self.mail(1); a = self.adapter()
        self.w.locked_scan(self.registry, a, now=10)
        self.w.locked_scan(self.registry, a, now=12)
        self.mail(2)
        self.assertEqual(self.w.locked_scan(self.registry, a, now=15), 0)
        self.assertEqual(self.w.locked_scan(self.registry, a, now=131), 0)
        self.assertEqual(self.w.locked_scan(self.registry, a, now=132), 1)

    def test_unknown_attempt_also_rate_limits_new_mail(self):
        self.mail(1)
        self.w.MAILCORTEX.write_wake_receipt("worker", "<m1@fixture.helm>", "delivery_unknown",
                                            wake_updated_at=10)
        self.mail(2); a = self.adapter()
        self.w.locked_scan(self.registry, a, now=20)
        self.assertEqual(self.w.locked_scan(self.registry, a, now=22), 0)
        self.assertEqual(a.runner.call_count, 0)
        self.assertEqual(self.w.locked_scan(self.registry, a, now=130), 1)
        self.assertEqual(self.receipt(1)["wake_state"], "delivery_unknown")

    def test_busy_at_admission_is_queued_and_can_retry(self):
        self.mail(1)
        self.w.locked_scan(self.registry, self.adapter(), now=10)
        self.assertEqual(self.w.locked_scan(self.registry, self.adapter(delivery="busy"), now=12), 0)
        self.assertEqual(self.receipt(1)["wake_state"], "queued")
        self.assertEqual(self.w.locked_scan(self.registry, self.adapter(), now=14), 1)

    def test_lost_ack_marks_entire_batch_unknown_without_resend(self):
        self.mail(1); self.mail(2)
        a = self.adapter()
        self.w.locked_scan(self.registry, a, now=10)
        a.runner.side_effect = [subprocess.CompletedProcess([], 0, json.dumps({
            "protocol": self.c.PROTOCOL, "target": self.record["claude_target"],
            "request_id": "ignored", "status": "idle", "owner": self.owner}), "")]
        # A runner that can answer status, then loses the delivery ACK.
        def lost(argv, **kw):
            r = json.loads(kw["input"])
            if r["operation"] == "admit": raise subprocess.TimeoutExpired(argv, 20)
            return subprocess.CompletedProcess(argv, 0, json.dumps(dict(
                protocol=self.c.PROTOCOL, target=r["target"], request_id=r["request_id"],
                status="idle", owner=self.owner)), "")
        a.runner.side_effect = lost
        self.assertEqual(self.w.locked_scan(self.registry, a, now=12), 0)
        self.assertEqual(self.receipt(1)["wake_state"], "delivery_unknown")
        self.assertEqual(self.receipt(2)["wake_state"], "delivery_unknown")
        self.assertEqual(self.w.locked_scan(self.registry, self.adapter(), now=300), 0)

    def test_transport_uses_bounded_publickey_ssh_and_json_stdin(self):
        a = self.adapter(); target = a.resolve_idle_pane(self.record)
        a.deliver(self.record, target, "short wake")
        argv = a.runner.call_args.args[0]
        self.assertEqual(argv[0], "/usr/bin/ssh")
        for option in ("BatchMode=yes", "PasswordAuthentication=no", "KbdInteractiveAuthentication=no",
                       "PreferredAuthentications=publickey", "ConnectTimeout=10", "ConnectionAttempts=1"):
            self.assertIn(option, argv)
        self.assertNotIn("short wake", " ".join(argv))
        self.assertLessEqual(a.runner.call_args.kwargs["timeout"], 30)

    def test_old_or_wrong_authority_cannot_inject(self):
        a = self.adapter()
        for value in ({"ok": True}, {"protocol": "old", "status": "idle"}):
            a.runner.return_value = subprocess.CompletedProcess([], 0, json.dumps(value), "")
            a.runner.side_effect = None
            with self.assertRaises(self.w.WatcherError): a.resolve_idle_pane(self.record)

    def test_an_expired_transcript_latch_no_longer_refuses_mail(self):
        # 2026-11-23 to 27: the latch was only ever expired on the idle-decider path, so a
        # seat sat latched for 3.8 days and every wake was refused as busy.
        o = self.fake_owner()
        o.transcript_gate_blocked = True
        o.transcript_gate_active = lambda: True
        self.assertEqual(self.c.admission_refusal_reason(o), "transcript-gate-blocked")
        o.transcript_gate_active = lambda: False  # the supervisor's bounded reader says expired
        self.assertIsNone(self.c.admission_refusal_reason(o))

    def test_an_owner_without_the_bounded_reader_keeps_the_raw_flag(self):
        o = self.fake_owner()
        o.transcript_gate_blocked = True
        self.assertEqual(self.c.admission_refusal_reason(o), "transcript-gate-blocked")

    def test_owner_gate_refuses_mid_turn_permission_and_old_typed_input(self):
        o = self.fake_owner()
        for field, value in (("status", "active"), ("screen_state", "blocked"),
                             ("screen_state", "unknown"), ("last_local_input", 11),
                             ("compacting", True), ("recovery_pending", True),
                             ("transcript_gate_blocked", True), ("lifecycle_health", "missing"), ("mailcortex_input_dirty", True)):
            with self.subTest(field=field):
                setattr(o, field, value)
                with mock.patch.object(self.c, "pending_terminal", return_value=False), \
                     mock.patch.object(self.c, "owner_matches", return_value=True):
                    self.assertEqual(self.c.owner_control(o, self.request(), self.fake_warm())["status"], "busy")
                setattr(o, field, getattr(self.fake_owner(), field))

    def test_overdue_main_compaction_refuses_wake_without_consuming_timer(self):
        o = self.fake_owner()
        o._idle_compaction_pending = lambda: True
        o.timer_deadline, o.timer_kind = 4300.0, "compact"
        w = self.fake_warm()
        with mock.patch.object(self.c, "owner_matches", return_value=True), \
                mock.patch.object(self.c, "pending_terminal", return_value=False):
            self.assertEqual(self.c.owner_control(o, self.request(), w)["status"], "busy")
        self.assertEqual(o.status, "idle")
        self.assertEqual(o.timer_deadline, 4300.0)
        w.write_all.assert_not_called()

    def test_deadline_crossed_during_admission_is_rechecked_before_text_write(self):
        o = self.fake_owner()
        calls = []
        def pending():
            calls.append(True)
            return len(calls) >= 4
        o._idle_compaction_pending = pending
        w = self.fake_warm()
        with mock.patch.object(self.c, "owner_matches", return_value=True), \
                mock.patch.object(self.c, "pending_terminal", return_value=False):
            self.assertEqual(self.c.owner_control(o, self.request(), w)["status"], "busy")
        self.assertGreaterEqual(len(calls), 4)
        self.assertEqual(o.status, "idle")
        w.write_all.assert_not_called()

    def fake_warm(self):
        owner = self.current_owner
        def write(fd, data):
            self.assertTrue(owner.mailcortex_admission_lock._is_owned())
            self.assertEqual(owner.status, "active")
            owner.frames.append(self.box(data.decode() if data != b"\r" else ""))
        return types.SimpleNamespace(now=lambda: 1000, write_all=mock.Mock(side_effect=write))

    @staticmethod
    def box(text):
        return ("\x1b[2J\x1b[H❯ " + text + "\r\n────────\x1b[1A\r\x1b[2C").encode()

    def fake_owner(self):
        import contextlib
        import threading
        owner = types.SimpleNamespace(channel=self.owner["channel"], session_id=self.owner["session_id"],
            mailcortex_admission_lock=threading.RLock(), mailcortex_start_time="12345",
            _mailcortex_barrier=contextlib.nullcontext, _mailcortex_refresh_screen=lambda: False,
            completed_turn_epoch=1, status="idle", screen_state="idle", last_normal_stop=10,
            last_local_input=None, last_lifecycle_activity=10, lifecycle_health="wired", compacting=False,
            recovery_pending=False, recovery_awaiting=False, transcript_gate_blocked=False,
            transcript_quiescence_deadline=None, transcript_partial=b"", master_fd=99,
            stdin_eof=False, mailcortex_input_dirty=False,
            input_classifier=types.SimpleNamespace(buffer=bytearray(), in_bracketed_paste=False),
            _gate_reason=lambda purpose: None, _idle_compaction_pending=lambda: False,
            _write_state=mock.Mock(), timer_generation=0,
            _guard_log=mock.Mock(), _record_transcript_activity=mock.Mock())
        owner.frames = []
        owner.screen_classifier = load("fake_owner_screen", BIN / "claude-warm").ClaudeScreenClassifier()
        owner.screen_classifier.feed(self.box(""))
        def drain():
            if not owner.frames:
                return False
            owner.screen_classifier.feed(owner.frames.pop(0))
            return True
        def poll(timeout):
            import time
            time.sleep(timeout)
            return drain()
        owner._mailcortex_refresh_screen = drain
        owner._mailcortex_poll_screen = poll
        self.current_owner = owner
        return owner

    def request(self):
        return {"kind": "control", "command": "mailcortex-admit", "channel": self.owner["channel"],
                "protocol": self.c.PROTOCOL, "request_id": "c" * 32, "owner": self.owner,
                "target": self.record["claude_target"], "text": "short wake"}


    def test_captured_submit_requires_separate_cr_and_observed_clear(self):
        o = self.fake_owner(); w = self.fake_warm()
        o.screen_classifier = load("submit_screen", BIN / "claude-warm").ClaudeScreenClassifier()
        o.screen_classifier.feed(CAPTURED_SPLIT_PINNED_EMPTY)
        request = dict(self.request(), text=CAPTURED_WAKE_TEXT)
        def write(fd, data):
            self.assertTrue(o.mailcortex_admission_lock._is_owned())
            self.assertEqual(o.status, "active")
            if data == CAPTURED_WAKE_TEXT.encode():
                o.frames.append(b"\x1b[2J\x1b[H" + CAPTURED_SPLIT_PINNED_RENDERED)
            elif data == b"\r":
                o.frames.append(b"\x1b[2J\x1b[H" + CAPTURED_SPLIT_PINNED_SUBMITTED)
        w.write_all.side_effect = write
        with mock.patch.object(self.c, "owner_matches", return_value=True), \
             mock.patch.object(self.c, "pending_terminal", return_value=False):
            result = self.c.owner_control(o, request, w)
        self.assertEqual(result["status"], "accepted")
        self.assertEqual([c.args[1] for c in w.write_all.call_args_list], [CAPTURED_WAKE_TEXT.encode(), b"\r"])

    def test_marked_wake_exact_bytes_and_separate_cr(self):
        o = self.fake_owner(); w = self.fake_warm()
        text = "[mailcortex-wake] " + CAPTURED_WAKE_TEXT
        with mock.patch.object(self.c, "owner_matches", return_value=True), \
             mock.patch.object(self.c, "pending_terminal", return_value=False):
            result = self.c.owner_control(o, dict(self.request(), text=text), w)
        self.assertEqual(result["status"], "accepted")
        self.assertEqual([call.args[1] for call in w.write_all.call_args_list], [text.encode("ascii"), b"\r"])

    def hold_owner(self, clock):
        # The overnight shape: a turn whose tool call was hold-denied. Claude
        # fired no Stop, so the owner is still "active" from that turn.
        o = self.fake_owner()
        o.status = "active"; o.last_normal_stop = 5; o.last_lifecycle_activity = 10
        o.mailcortex_hold_notice = None; o.mailcortex_hold_idle_at = None
        o.mailcortex_post_compact_idle_at = None; o.mailcortex_startup_idle_at = None
        w = self.fake_warm(); w.now = lambda: clock[0]
        return o, w

    def test_hold_timeout_tells_the_seat_once_to_carry_on(self):
        # R-0462: a timed-out approval once left a seat with open work standing
        # still for six hours, because the denial was settled silently.
        for queue in ("8cff4170a00bcf12e8fff170", "deadbeef", None, "invalid"):
            with self.subTest(queue=queue):
                clock = [100.0]; o, w = self.hold_owner(clock)
                o._hold_resume_deliver = mock.Mock(return_value="accepted")
                with mock.patch.object(self.c, "pending_terminal", return_value=False):
                    self.c.hold_notice_record(o, queue, w)
                    self.assertIsNone(self.c.hold_notice_tick(o, w))
                    o._hold_resume_deliver.assert_not_called()
                    clock[0] += 4
                    self.assertEqual(self.c.hold_notice_tick(o, w), "accepted")
                    clock[0] += 610
                    self.assertIsNone(self.c.hold_notice_tick(o, w))
                o._hold_resume_deliver.assert_called_once_with(self.c.HOLD_RESUME_TEXT)
                self.assertIsNone(o.mailcortex_hold_notice)

    def test_hold_resume_goes_through_the_real_admission_and_is_submitted(self):
        clock = [100.0]; o, w = self.hold_owner(clock)
        o._hold_resume_deliver = lambda text: self.c.owner_control(o, dict(self.request(), text=text), w)["status"]
        with mock.patch.object(self.c, "owner_matches", return_value=True), \
             mock.patch.object(self.c, "pending_terminal", return_value=False):
            self.c.hold_notice_record(o, "8cff4170a00bcf12e8fff170", w)
            clock[0] = 104.0
            self.assertEqual(self.c.hold_notice_tick(o, w), "accepted")
        self.assertEqual([c.args[1] for c in w.write_all.call_args_list],
                         [self.c.HOLD_RESUME_TEXT.encode("ascii"), b"\r"])

    def test_hold_resume_text_fits_the_admission_and_names_a_timeout(self):
        text = self.c.HOLD_RESUME_TEXT
        self.assertTrue(1 <= len(text) <= 400 and all(32 <= ord(c) <= 126 for c in text))
        for words in ("not a refusal", "do not repeat it", "carry on now"):
            self.assertIn(words, text)

    def test_hold_resume_is_tried_again_until_it_lands_even_late(self):
        clock = [100.0]; o, w = self.hold_owner(clock)
        o._hold_resume_deliver = mock.Mock(side_effect=["busy", "unavailable", None, "busy", "accepted"])
        with mock.patch.object(self.c, "pending_terminal", return_value=False):
            self.c.hold_notice_record(o, "8cff4170a00bcf12e8fff170", w)
            seen = []
            for step in (4, 10, 10, self.c.HOLD_NOTICE_WINDOW_SECONDS + 1, 10, 10):
                clock[0] += step; seen.append(self.c.hold_notice_tick(o, w))
        self.assertEqual(seen, ["busy", "unavailable", "unavailable", "busy", "accepted", None])
        late = [c for c in o._guard_log.call_args_list if c.args[0] == "hold-resume-late"]
        self.assertEqual(len(late), 1)

    def test_hold_resume_that_may_have_landed_is_reported_and_not_repeated(self):
        clock = [100.0]; o, w = self.hold_owner(clock)
        o._hold_resume_deliver = mock.Mock(return_value="unknown")
        with mock.patch.object(self.c, "pending_terminal", return_value=False):
            self.c.hold_notice_record(o, "8cff4170a00bcf12e8fff170", w)
            clock[0] = 104.0
            self.assertEqual(self.c.hold_notice_tick(o, w), "unknown")
            clock[0] = 204.0
            self.assertIsNone(self.c.hold_notice_tick(o, w))
        o._hold_resume_deliver.assert_called_once()
        o._guard_log.assert_any_call("hold-resume-unknown", queued=True)

    def test_old_desk_entry_running_out_on_an_idle_seat_wakes_nobody(self):
        clock = [100.0]; o, w = self.hold_owner(clock); o.status = "idle"; o.turn_open = False
        o._hold_resume_deliver = mock.Mock(return_value="accepted")
        with mock.patch.object(self.c, "pending_terminal", return_value=False):
            for _ in range(4):
                self.c.hold_notice_record(o, "8cff4170a00bcf12e8fff170", w)
                clock[0] += 4
                self.assertEqual(self.c.hold_notice_tick(o, w), "local")
                clock[0] += 600
        o._hold_resume_deliver.assert_not_called()

    def test_hold_resume_is_dropped_when_the_seat_already_worked_on(self):
        clock = [100.0]; o, w = self.hold_owner(clock)
        o._hold_resume_deliver = mock.Mock(return_value="accepted")
        self.c.hold_notice_record(o, "8cff4170a00bcf12e8fff170", w)
        o.status = "idle"; o.last_normal_stop = 140.0; o.last_lifecycle_activity = 140.0; clock[0] = 150.0
        with mock.patch.object(self.c, "pending_terminal", return_value=False):
            self.assertEqual(self.c.hold_notice_tick(o, w), "seat-moved-on")
        o._hold_resume_deliver.assert_not_called()

    def quiet_owner(self, clock):
        # 27 Dec 2026, 08:35: relaunched, idle on screen, no turn ever ended,
        # and a leftover notice cleared the startup boundary.
        o = self.fake_owner(); o.completed_turn_epoch = 0; o.last_normal_stop = None
        o.last_lifecycle_activity = None; o.turn_open = False; o.transcript_path = None
        o.mailcortex_hold_idle_at = None; o.mailcortex_post_compact_idle_at = None
        o.mailcortex_startup_idle_at = None; o.last_transcript_turn_at = 90.0; o.transcript_activity_at = 90.0
        return o, types.SimpleNamespace(now=lambda: clock[0], open_tool_use=mock.Mock(return_value=False))

    def quiet_run(self, o, w, clock, seconds):
        result = []
        with mock.patch.object(self.c, "pending_terminal", return_value=False):
            for _ in range(int(seconds // 5) + 1):
                result.append(self.c.quiet_idle_tick(o, w)); clock[0] += 5.0
        return result

    def test_quiet_seat_without_a_boundary_takes_mail_again(self):
        clock = [100.0]; o, w = self.quiet_owner(clock)
        self.assertEqual(self.c.admission_refusal_reason(o), "no-idle-boundary")
        self.assertNotIn("boundary", self.quiet_run(o, w, clock, self.c.QUIET_IDLE_SECONDS - 10))
        self.assertIn("boundary", self.quiet_run(o, w, clock, 20))
        self.assertIsNone(self.c.admission_refusal_reason(o))

    def test_quiet_boundary_also_answers_activity_after_the_last_stop(self):
        clock = [100.0]; o, w = self.quiet_owner(clock)
        o.completed_turn_epoch = 3; o.last_normal_stop = 50.0; o.last_lifecycle_activity = 60.0
        self.assertEqual(self.c.admission_refusal_reason(o), "lifecycle-activity")
        self.assertIn("boundary", self.quiet_run(o, w, clock, self.c.QUIET_IDLE_SECONDS + 10))
        self.assertIsNone(self.c.admission_refusal_reason(o))

    def test_quiet_seat_does_not_wait_an_hour_for_an_unknown_record_type(self):
        clock = [10000.0]; o, w = self.quiet_owner(clock)
        o.transcript_gate_blocked = True; o.transcript_gate_pending_types = {"never-seen-before"}
        o.transcript_gate_untyped_at = 9990.0; o.transcript_gate_blocked_at = 9990.0
        o.transcript_gate_pending_first_at = {"never-seen-before": 9990.0}
        self.assertEqual(self.c.admission_refusal_reason(o), "transcript-gate-blocked")
        self.assertNotIn("gate-waived", self.quiet_run(o, w, clock, self.c.QUIET_IDLE_SECONDS - 10))
        self.assertIn("gate-waived", self.quiet_run(o, w, clock, 20))
        self.assertFalse(self.c.gate_blocked(o))
        # The latch and its clock are untouched: compaction still waits.
        self.assertTrue(o.transcript_gate_blocked)
        self.assertEqual(o.transcript_gate_pending_first_at, {"never-seen-before": 9990.0})
        self.assertEqual((o.transcript_gate_untyped_at, o.transcript_gate_blocked_at), (9990.0, 9990.0))
        # Any further movement, or a further type, ends the waiver.
        for name, value in (("transcript_activity_at", 99999.0), ("last_transcript_turn_at", 99999.0),
                            ("transcript_gate_untyped_at", 99999.0),
                            ("transcript_gate_pending_types", {"never-seen-before", "another"})):
            before = getattr(o, name); setattr(o, name, value)
            self.assertTrue(self.c.gate_blocked(o), name)
            setattr(o, name, before)
        self.assertFalse(self.c.gate_blocked(o))

    def test_mail_waiver_leaves_the_real_compaction_gate_closed(self):
        warm = load("waiver_warm", BIN / "claude-warm")
        clock = [10000.0]; o, w = self.quiet_owner(clock)
        o.transcript_gate_blocked = True; o.transcript_gate_blocked_at = 9990.0
        o.transcript_gate_pending_types = {"unknown-open-step"}
        o.transcript_gate_pending_first_at = {"unknown-open-step": 9990.0}
        o.transcript_gate_tolerated_types = set(); o.transcript_gate_untyped_at = None
        o.transcript_gate_active = types.MethodType(warm.Supervisor.transcript_gate_active, o)
        with mock.patch.object(warm, "now", side_effect=lambda: clock[0]):
            self.assertIn("gate-waived", self.quiet_run(o, w, clock, 2 * self.c.QUIET_IDLE_SECONDS))
            self.assertFalse(self.c.gate_blocked(o))
            self.assertTrue(o.transcript_gate_active())
            self.assertEqual(o.transcript_gate_tolerated_types, set())
            clock[0] = 9990.0 + warm.TRANSCRIPT_GATE_MAX_SECONDS + 1
            self.assertFalse(o.transcript_gate_active())

    def test_timeouts_in_a_row_are_slowed_and_reported_but_never_stop_the_seat(self):
        clock = [100.0]; o, w = self.hold_owner(clock)
        o._hold_resume_deliver = mock.Mock(return_value="accepted")
        waits = []
        with mock.patch.object(self.c, "pending_terminal", return_value=False):
            for _ in range(12):
                o.status = "active"; o.last_lifecycle_activity = clock[0]
                self.c.hold_notice_record(o, "8cff4170a00bcf12e8fff170", w); start = clock[0]
                while o.mailcortex_hold_notice is not None and clock[0] - start < 3600:
                    clock[0] += 5; self.c.hold_notice_tick(o, w)
                waits.append(clock[0] - start); clock[0] += 600
            self.assertEqual(o._hold_resume_deliver.call_count, 12)
            self.assertTrue(all(x <= 10 for x in waits[:3]), waits)
            self.assertTrue(all(600 <= x <= 610 for x in waits[3:]), waits)
            slowed = [c for c in o._guard_log.call_args_list if c.args[0] == "hold-resume-slowed"]
            self.assertEqual(len(slowed), 1)
            # A completed turn starts the count again.
            o.last_normal_stop = clock[0]; clock[0] += 60
            o.status = "active"; o.last_lifecycle_activity = clock[0]
            self.c.hold_notice_record(o, "8cff4170a00bcf12e8fff170", w); clock[0] += 5
            self.assertEqual(self.c.hold_notice_tick(o, w), "accepted")

    def test_waiting_resume_survives_a_compaction_relaunch(self):
        clock = [100.0]; o, w = self.hold_owner(clock)
        self.c.hold_notice_record(o, "8cff4170a00bcf12e8fff170", w)
        o.screen_classifier = mock.Mock(); o._reset_transcript_cursor = mock.Mock()
        self.c.forget_previous_child(o)
        self.assertTrue(o.mailcortex_hold_notice)
        o.status = "idle"
        self.c.hold_notice_record(o, "8cff4170a00bcf12e8fff170", w)
        self.c.forget_previous_child(o)
        self.assertIsNone(o.mailcortex_hold_notice)

    def test_quiet_relaunched_seat_is_not_held_at_starting_by_the_gate(self):
        for case, expected in (("ready", True), ("menu", False), ("draft", False), ("not-bound", False)):
            with self.subTest(case=case):
                clock = [10000.0]; o, w = self.quiet_owner(clock)
                o.status = "starting"; o.mailcortex_startup_pending = case != "not-bound"
                o.transcript_gate_blocked = True; o.transcript_gate_pending_types = {"never-seen-before"}
                if case == "menu": o.screen_state = "blocked"
                if case == "draft": o.mailcortex_input_dirty = True
                self.assertEqual("gate-waived" in self.quiet_run(o, w, clock, 2 * self.c.QUIET_IDLE_SECONDS), expected)

    def test_quiet_boundary_is_never_set_for_a_seat_that_may_be_working(self):
        for case in ("active", "turn-open", "screen", "draft", "compacting", "typed", "moving", "open-tool"):
            with self.subTest(case=case):
                clock = [100.0]; o, w = self.quiet_owner(clock)
                if case == "active": o.status = "active"
                elif case == "turn-open": o.turn_open = True
                elif case == "screen": o.screen_state = "blocked"
                elif case == "draft": o.mailcortex_input_dirty = True
                elif case == "compacting": o.compacting = True
                elif case == "open-tool": w.open_tool_use.return_value = True; o.transcript_path = "/nowhere/t.jsonl"
                elif case in {"typed", "moving"}:
                    base = w.now
                    def now(case=case, o=o, base=base):
                        setattr(o, "last_local_input" if case == "typed" else "transcript_activity_at", base())
                        return base()
                    w.now = now
                self.assertNotIn("boundary", self.quiet_run(o, w, clock, 3 * self.c.QUIET_IDLE_SECONDS))
                self.assertIsNone(o.mailcortex_hold_idle_at)

    def test_hold_denied_turn_end_marks_the_turn_ended_on_the_owner(self):
        # Round 7 (Telegram 11235): the hold-denied turn end fires no Stop, so
        # the notice tick must route through the supervisor's turn-end path
        # (_mark_turn_ended), which returns the seat to idle AND arms the next
        # timer; a plain status flip left the seat active and every later idle
        # timer refused session-active (Auryn, 29 Nov).
        clock = [100.0]; o, w = self.hold_owner(clock)
        marked = []
        def _mark(reason):
            marked.append(reason)
            o.status = "idle"  # what the supervisor's turn-end path does
        o._mark_turn_ended = _mark
        o._hold_resume_deliver = lambda text: "accepted"
        self.c.hold_notice_record(o, "8cff4170a00bcf12e8fff170", w)
        clock[0] = 104.0
        with mock.patch.object(self.c, "owner_matches", return_value=True), \
             mock.patch.object(self.c, "pending_terminal", return_value=False):
            self.assertEqual(self.c.hold_notice_tick(o, w), "accepted")
        self.assertEqual(marked, ["hold-denied"])
        self.assertEqual(o.mailcortex_hold_idle_at, 104.0)
        o._guard_log.assert_any_call("hold-denied-turn-ended")
        # an owner without the turn-end path still gets the plain idle flip
        clock = [100.0]; o2, w2 = self.hold_owner(clock)
        o2._hold_resume_deliver = lambda text: "accepted"
        self.c.hold_notice_record(o2, "8cff4170a00bcf12e8fff170", w2)
        clock[0] = 104.0
        with mock.patch.object(self.c, "owner_matches", return_value=True), \
             mock.patch.object(self.c, "pending_terminal", return_value=False), \
             mock.patch.object(self.c, "owner_control", return_value={"status": "busy"}):
            self.assertEqual(self.c.hold_notice_tick(o2, w2), "accepted")
        self.assertEqual(o2.status, "idle")
        self.assertEqual(o2.mailcortex_hold_idle_at, 104.0)
        o2._guard_log.assert_any_call("hold-denied-turn-ended")

    def test_hold_boundary_admits_mail_and_a_later_stop_supersedes_it(self):
        clock = [100.0]; o, w = self.hold_owner(clock)
        o.status = "idle"; o.mailcortex_hold_idle_at = 104.0
        self.assertEqual(self.c.wake_idle_boundary(o), 104.0)
        with mock.patch.object(self.c, "owner_matches", return_value=True), \
             mock.patch.object(self.c, "pending_terminal", return_value=False):
            self.assertEqual(self.c.owner_control(o, self.request(), w)["status"], "accepted")
        o.last_normal_stop = 150.0
        self.assertEqual(self.c.wake_idle_boundary(o), 150.0)
        o.mailcortex_post_compact_idle_at = 160.0
        self.assertEqual(self.c.wake_idle_boundary(o), 160.0)

    def test_hold_notice_never_ends_a_turn_that_moved_on_or_speaks_over_a_human(self):
        cases = (("lifecycle-after-deny", "busy", "active"), ("permission-screen", None, "active"),
                 ("pending-terminal", None, "active"), ("compacting", "busy", "active"),
                 ("human-typed", "human-present", "active"), ("input-dirty", "draft", "active"))
        for case, expected, status in cases:
            with self.subTest(case=case):
                clock = [100.0]; o, w = self.hold_owner(clock)
                self.c.hold_notice_record(o, "8cff4170a00bcf12e8fff170", w)
                clock[0] = 104.0
                pending = False
                if case == "lifecycle-after-deny": o.last_lifecycle_activity = 101.0
                elif case == "permission-screen": o.screen_state = "blocked"
                elif case == "pending-terminal": pending = True
                elif case == "compacting": o.compacting = True
                elif case == "human-typed": o.last_local_input = 101.0
                elif case == "input-dirty": o.mailcortex_input_dirty = True
                with mock.patch.object(self.c, "owner_matches", return_value=True), \
                     mock.patch.object(self.c, "pending_terminal", return_value=pending):
                    self.assertEqual(self.c.hold_notice_tick(o, w), expected)
                self.assertEqual(o.status, status)
                self.assertIsNone(o.mailcortex_hold_idle_at)
                w.write_all.assert_not_called()
                if expected == "human-present":
                    self.assertIsNone(o.mailcortex_hold_notice)
                else:
                    self.assertIsNotNone(o.mailcortex_hold_notice)

    def test_captured_uncleared_box_is_unknown_without_retyping(self):
        o = self.fake_owner(); w = self.fake_warm()
        o.screen_classifier = load("unsent_screen", BIN / "claude-warm").ClaudeScreenClassifier()
        o.screen_classifier.feed(CAPTURED_SPLIT_PINNED_EMPTY)
        def write(fd, data):
            o.frames.append(b"\x1b[2J\x1b[H" + CAPTURED_SPLIT_PINNED_RENDERED)
        w.write_all.side_effect = write
        with mock.patch.object(self.c, "owner_matches", return_value=True), \
             mock.patch.object(self.c, "pending_terminal", return_value=False):
            self.assertEqual(self.c.owner_control(o, dict(self.request(), text=CAPTURED_WAKE_TEXT), w)["status"], "unknown")
        self.assertNotIn(mock.call("mailcortex-admitted"), o._guard_log.call_args_list)
        self.assertEqual([c.args[1] for c in w.write_all.call_args_list], [CAPTURED_WAKE_TEXT.encode(), b"\r"])


    def test_exact_box_replays_real_captures_and_byte_splits(self):
        for mode in ("SPLIT_PINNED", "SPLIT_SOFTWARE", "BURST_PINNED"):
            for state in ("EMPTY", "RENDERED", "SUBMITTED"):
                data = globals()["CAPTURED_" + mode + "_" + state]
                for chunked in (False, True):
                    with self.subTest(mode=mode, state=state, chunked=chunked):
                        c = load("exact_capture", BIN / "claude-warm").ClaudeScreenClassifier()
                        for chunk in ([bytes([b]) for b in data] if chunked else [data]):
                            c.feed(chunk)
                        self.assertEqual(self.c.wake_prompt_matches(c, CAPTURED_WAKE_TEXT),
                                         state == "RENDERED" and mode != "BURST_PINNED")
                        self.assertEqual(self.c.wake_prompt_matches(c, None),
                                         state == "EMPTY" or state == "SUBMITTED" and mode != "BURST_PINNED")

    def test_exact_box_refuses_spacing_attributes_partial_and_extra_rows(self):
        for text in ("short  wake", "short wak", "short wake human", "short wake\r\n",
                     "\x1b[2mshort wake\x1b[22m", "\x1b[90mshort wake\x1b[39m"):
            with self.subTest(text=text):
                c = load("exact_refusal", BIN / "claude-warm").ClaudeScreenClassifier()
                c.feed(self.box(text))
                self.assertFalse(self.c.wake_prompt_matches(c, "short wake"))
        c.feed(b"\x1b[2")
        self.assertFalse(self.c.wake_prompt_matches(c, "short wake"))

    def submit_fault(self, change, reason=None):
        import contextlib
        o = self.fake_owner(); w = self.fake_warm(); barriers = []
        @contextlib.contextmanager
        def barrier():
            self.assertTrue(o.mailcortex_admission_lock._is_owned())
            barriers.append(True)
            if len(barriers) == 2:
                change(o)
            yield
        o._mailcortex_barrier = barrier
        with mock.patch.object(self.c, "owner_matches", return_value=True), \
             mock.patch.object(self.c, "pending_terminal", return_value=False):
            result = self.c.owner_control(o, self.request(), w)
            self.assertEqual(result["status"], "unknown")
            self.assertEqual(self.c.owner_control(o, self.request(), w)["status"], "busy")
        self.assertTrue(o.mailcortex_input_dirty)
        self.assertEqual(o.mailcortex_delivery["status"], "unknown")
        self.assertEqual(o.last_state_transition, "mailcortex-submit-failed")
        self.assertEqual([c.args[1] for c in w.write_all.call_args_list], [b"short wake"])
        if reason: self.assertEqual(result["reason"], reason)
        return o

    def test_human_draft_dirty_permission_and_transcript_change_before_cr(self):
        for change in (lambda o: setattr(o, "mailcortex_input_dirty", True),
                       lambda o: o.frames.append(self.box("short wake human")),
                       lambda o: o.frames.append(self.box("short wake") + b"\r\nEnter to confirm"),
                       lambda o: setattr(o, "transcript_gate_blocked", True),
                       lambda o: setattr(o, "transcript_partial", b'{'),
                       lambda o: setattr(o, "recovery_pending", True),
                       lambda o: setattr(o, "lifecycle_health", "missing")):
            with self.subTest(change=change): self.submit_fault(change)

    def test_owner_epoch_rechecked_before_cr(self):
        o = self.fake_owner(); w = self.fake_warm()
        with mock.patch.object(self.c, "owner_matches", side_effect=[True, True, False]), \
             mock.patch.object(self.c, "pending_terminal", return_value=False):
            self.assertEqual(self.c.owner_control(o, self.request(), w)["status"], "unknown")
        self.assertEqual([c.args[1] for c in w.write_all.call_args_list], [b"short wake"])

    def test_pending_human_input_before_cr_vetoes_without_forwarding(self):
        o = self.fake_owner(); w = self.fake_warm()
        with mock.patch.object(self.c, "owner_matches", return_value=True), \
             mock.patch.object(self.c, "pending_terminal", side_effect=[False, False, False, False, True]):
            self.assertEqual(self.c.owner_control(o, self.request(), w)["status"], "unknown")
        self.assertEqual([c.args[1] for c in w.write_all.call_args_list], [b"short wake"])

    def test_no_render_no_cr_and_no_success_receipt(self):
        o = self.fake_owner(); w = self.fake_warm(); w.write_all.side_effect = None
        with mock.patch.object(self.c, "owner_matches", return_value=True), \
             mock.patch.object(self.c, "pending_terminal", return_value=False):
            result = self.c.owner_control(o, self.request(), w)
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(o.mailcortex_delivery["reason"], "draft-not-observed")
        # The in-memory receipt carries our text so capture never restores our
        # own failed wake as a person's draft; the guard log never sees it.
        self.assertEqual(o.mailcortex_delivery["text"], "short wake")
        for call in o._guard_log.call_args_list:
            self.assertNotIn("text", call.kwargs)
        w.write_all.assert_called_once_with(99, b"short wake")

    def test_submit_write_and_second_barrier_failures_never_repeat(self):
        for barrier_failure in (False, True):
            with self.subTest(barrier_failure=barrier_failure):
                o = self.fake_owner(); w = self.fake_warm()
                if barrier_failure:
                    import contextlib
                    o._mailcortex_barrier = mock.Mock(side_effect=[contextlib.nullcontext(), OSError("pause failed")])
                else:
                    write = w.write_all.side_effect
                    def failing_write(fd, data):
                        if data == b"\r": raise OSError("write failed")
                        write(fd, data)
                    w.write_all.side_effect = failing_write
                with mock.patch.object(self.c, "owner_matches", return_value=True), \
                     mock.patch.object(self.c, "pending_terminal", return_value=False):
                    self.assertEqual(self.c.owner_control(o, self.request(), w)["status"], "unknown")
                    self.assertEqual(self.c.owner_control(o, self.request(), w)["status"], "busy")
                self.assertEqual(w.write_all.call_count, 1 if barrier_failure else 2)

    def test_owner_claims_before_pty_write_and_second_wake_is_busy(self):
        o = self.fake_owner(); w = self.fake_warm()
        write = w.write_all.side_effect
        def claimed_write(fd, data):
            self.assertEqual(o.status, "active")
            write(fd, data)
        w.write_all.side_effect = claimed_write
        with mock.patch.object(self.c, "owner_matches", return_value=True), \
             mock.patch.object(self.c, "pending_terminal", return_value=False):
            self.assertEqual(self.c.owner_control(o, self.request(), w)["status"], "accepted")
            self.assertEqual(self.c.owner_control(o, self.request(), w)["status"], "busy")
        self.assertEqual(w.write_all.call_args_list, [mock.call(99, b"short wake"), mock.call(99, b"\r")])

    def test_owner_refuses_pending_terminal_and_wrong_epoch(self):
        o = self.fake_owner()
        with mock.patch.object(self.c, "owner_matches", return_value=True), \
             mock.patch.object(self.c, "pending_terminal", return_value=True):
            self.assertEqual(self.c.owner_control(o, self.request(), self.fake_warm())["status"], "busy")
        with mock.patch.object(self.c, "owner_matches", return_value=False):
            self.assertEqual(self.c.owner_control(o, self.request(), self.fake_warm())["status"], "unavailable")

    def test_remote_helper_refuses_ambiguous_panes_and_different_owner(self):
        request = {"protocol": self.c.PROTOCOL, "request_id": "c" * 32,
                   "operation": "status", "target": self.record["claude_target"]}
        with mock.patch.object(self.c, "resolve_owner", side_effect=RuntimeError("unsafe")):
            self.assertEqual(self.c.remote_request(request)["status"], "unavailable")

    def test_remote_roundtrip_rechecks_exact_owner_and_keeps_lost_ipc_unknown(self):
        r = {"protocol": self.c.PROTOCOL, "request_id": "c" * 32, "operation": "admit",
             "target": self.record["claude_target"], "owner": self.owner, "text": "short wake"}
        with mock.patch.object(self.c, "resolve_owner", return_value=(self.owner, self.base / "socket")), \
             mock.patch.object(self.c, "socket_request", return_value=dict(
                 protocol=self.c.PROTOCOL, request_id=r["request_id"], owner=self.owner, status="accepted")) as ipc:
            self.assertEqual(self.c.remote_request(r)["status"], "accepted")
            self.assertEqual(ipc.call_args.args[1]["command"], "mailcortex-admit")
            r["owner"] = dict(self.owner, epoch=2)
            self.assertEqual(self.c.remote_request(r)["status"], "unavailable")
            self.assertEqual(ipc.call_count, 1)
            r["owner"] = self.owner
            ipc.side_effect = OSError("lost acknowledgement")
            self.assertEqual(self.c.remote_request(r)["status"], "unknown")

    def test_partial_pty_write_keeps_owner_claim_unknown(self):
        o = self.fake_owner(); warm = self.fake_warm()
        warm.write_all.side_effect = OSError("partial write")
        with mock.patch.object(self.c, "owner_matches", return_value=True), \
             mock.patch.object(self.c, "pending_terminal", return_value=False):
            self.assertEqual(self.c.owner_control(o, self.request(), warm)["status"], "unknown")
            self.assertEqual(o.status, "active")
            self.assertEqual(self.c.owner_control(o, self.request(), warm)["status"], "busy")

    def test_resolve_owner_binds_private_runtime_to_exact_single_tmux_pane(self):
        import socket
        target = dict(self.record["claude_target"], tmux_socket=str(self.short_dir("sock") / "s"),
                      runtime_dir=str(self.short_dir("rt")))
        root = Path(target["runtime_dir"]) / "claude-idle-compaction" / self.owner["channel"]
        root.mkdir(parents=True)
        root.chmod(0o700); root.parent.chmod(0o700)
        control = root / "control.sock"
        with socket.socket(socket.AF_UNIX) as tmux, socket.socket(socket.AF_UNIX) as ipc:
            tmux.bind(target["tmux_socket"]); os.chmod(target["tmux_socket"], 0o660)
            ipc.bind(str(control)); control.chmod(0o600)
            state = root / "state.json"
            state.write_text(json.dumps(dict(self.owner, supervisor_pid=os.getpid(),
                supervisor_start_time=self.c.process_start_time(os.getpid()),
                completed_turn_epoch=1, control_socket=str(control))))
            state.chmod(0o600)
            row = f"YOUR_TMUX_SESSION\t%1\t{os.getpid()}\t/dev/pts/1\t0\t0\n"
            result = subprocess.CompletedProcess([], 0, row, "")
            with mock.patch.object(self.c.subprocess, "run", return_value=result) as run:
                owner, path = self.c.resolve_owner(target)
                self.assertEqual(path, control)
                self.assertEqual(owner["supervisor_pid"], os.getpid())
                self.assertIn("=YOUR_TMUX_SESSION", run.call_args.args[0])
                for bad in (row + row, row.replace("\t0\t0", "\t0\t1"), row.replace("YOUR_TMUX_SESSION", "other")):
                    result.stdout = bad
                    with self.assertRaises(ValueError): self.c.resolve_owner(target)
                result.stdout = row
                state.chmod(0o644)
                with self.assertRaises(ValueError): self.c.resolve_owner(target)

    def test_tmux_socket_permissions_require_a_real_private_parent(self):
        import socket
        directory = self.short_dir("sock")
        path = directory / "s"
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(path))
            for mode in (0o600, 0o660, 0o770):
                with self.subTest(socket_mode=oct(mode)):
                    path.chmod(mode)
                    self.c.private_tmux_socket(path)
            for mode in (0o601, 0o602, 0o604, 0o667):
                with self.subTest(socket_mode=oct(mode)):
                    path.chmod(mode)
                    with self.assertRaises(ValueError): self.c.private_tmux_socket(path)
            path.chmod(0o660)
            for mode in (0o710, 0o720, 0o740, 0o701, 0o702, 0o704, 0o750, 0o770, 0o755, 0o1700, 0o600):
                with self.subTest(parent_mode=oct(mode)):
                    directory.chmod(mode)
                    with self.assertRaises((ValueError, OSError)): self.c.private_tmux_socket(path)
            directory.chmod(0o700)
            link = self.base / 'linked-parent'
            link.symlink_to(directory, target_is_directory=True)
            with self.assertRaises(ValueError): self.c.private_tmux_socket(link / path.name)
            socket_link = directory / 'linked-socket'
            socket_link.symlink_to(path)
            with self.assertRaises(ValueError): self.c.private_tmux_socket(socket_link)
            ordinary = directory / 'ordinary'
            ordinary.write_text('fixture'); ordinary.chmod(0o600)
            with self.assertRaises(ValueError): self.c.private_tmux_socket(ordinary)
            with self.assertRaises((ValueError, OSError)): self.c.private_tmux_socket(ordinary / 's')
            # The exception is only for tmux; control sockets stay owner-only.
            import stat
            with self.assertRaises(ValueError): self.c.private_path(path, stat.S_ISSOCK)

    def test_tmux_socket_and_parent_foreign_owners_refuse(self):
        import socket
        directory = self.short_dir("sock")
        path = directory / "s"
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(path)); path.chmod(0o660)
            original = Path.lstat
            for foreign in (path, directory):
                def lstat(candidate):
                    value = original(candidate)
                    return types.SimpleNamespace(st_mode=value.st_mode,
                        st_uid=value.st_uid + 1 if candidate == foreign else value.st_uid)
                with self.subTest(foreign=foreign.name), mock.patch.object(Path, 'lstat', lstat):
                    with self.assertRaises(ValueError): self.c.private_tmux_socket(path)

    def test_fresh_idle_boundary_preserves_every_admission_gate(self):
        fresh = self.fake_owner()
        fresh.completed_turn_epoch = 0
        fresh.last_normal_stop = None
        fresh.mailcortex_startup_idle_at = 10
        gates = (("status", "starting"), ("status", "active"),
                 ("screen_state", "blocked"), ("screen_state", "unknown"),
                 ("lifecycle_health", "missing"), ("compacting", True),
                 ("recovery_pending", True), ("recovery_awaiting", True),
                 ("mailcortex_input_dirty", True), ("transcript_gate_blocked", True),
                 ("transcript_partial", b'{'), ("transcript_quiescence_deadline", 20),
                 ("last_local_input", 10), ("last_lifecycle_activity", 11),
                 ("completed_turn_epoch", 1), ("mailcortex_startup_idle_at", None))
        for field, value in gates:
            with self.subTest(field=field, value=value):
                previous = getattr(fresh, field)
                setattr(fresh, field, value)
                warm = self.fake_warm()
                with mock.patch.object(self.c, 'owner_matches', return_value=True), \
                     mock.patch.object(self.c, 'pending_terminal', return_value=False):
                    self.assertEqual(self.c.owner_control(fresh, self.request(), warm)['status'], 'busy')
                warm.write_all.assert_not_called()
                setattr(fresh, field, previous)
        warm = self.fake_warm()
        with mock.patch.object(self.c, 'owner_matches', return_value=True), \
             mock.patch.object(self.c, 'pending_terminal', return_value=True):
            self.assertEqual(self.c.owner_control(fresh, self.request(), warm)['status'], 'busy')
        warm.write_all.assert_not_called()
        fresh._gate_reason = lambda purpose: 'session-disabled'
        self.assertTrue(self.c.admission_busy(fresh))

    def test_status_failure_and_bad_claude_mail_do_not_block_other_seats(self):
        self.mail(1)
        mailbox = self.base / "Mail/seats/other"
        for leaf in ("new", "cur", "tmp"): (mailbox / leaf).mkdir(parents=True)
        (mailbox / "new/one").write_bytes((self.mailbox / "new/1").read_bytes())
        local = dict(host="fixture-host", mailbox="seats/other", harness="codex", transport="herdr",
                     herdr_target="local", herdr_session="local", rate_limit_seconds=0)
        registry = dict(self.registry, seats={"worker": self.record, "other": local})
        fallback = mock.Mock()
        fallback.resolve_idle_pane.return_value = "wT:p1"
        a = self.adapter()
        a.runner.side_effect = OSError("ssh unavailable")
        factory = types.SimpleNamespace(for_record=lambda r: a if r["transport"] == "claude-ssh" else fallback)
        self.w.locked_scan(self.registry, a, now=10)
        self.assertEqual(self.w.locked_scan(registry, factory, now=12), 1)
        self.assertEqual(self.receipt(1)["wake_state"], "queued")
        (self.mailbox / "new/bad").write_text("malformed")
        self.assertEqual(self.w.locked_scan(registry, factory, now=14), 0)

    def test_permission_appearing_between_check_and_write_never_gets_input(self):
        import contextlib
        o = self.fake_owner(); warm = self.fake_warm()
        @contextlib.contextmanager
        def barrier():
            # The child emits a permission prompt after the initial poll.
            self.assertTrue(o.mailcortex_admission_lock._is_owned())
            o.screen_state = "blocked"
            yield
        o._mailcortex_barrier = barrier
        with mock.patch.object(self.c, "owner_matches", return_value=True), \
             mock.patch.object(self.c, "pending_terminal", return_value=False):
            self.assertEqual(self.c.owner_control(o, self.request(), warm)["status"], "busy")
        warm.write_all.assert_not_called()
        self.assertEqual(o.status, "idle")

    def test_human_typing_during_admission_never_gets_a_wake(self):
        import contextlib
        o = self.fake_owner(); warm = self.fake_warm()
        @contextlib.contextmanager
        def barrier():
            o.mailcortex_input_dirty = True
            yield
        o._mailcortex_barrier = barrier
        with mock.patch.object(self.c, "owner_matches", return_value=True), \
             mock.patch.object(self.c, "pending_terminal", return_value=False):
            self.assertEqual(self.c.owner_control(o, self.request(), warm)["status"], "busy")
        warm.write_all.assert_not_called()

    def test_admission_rereads_screen_instead_of_cached_idle(self):
        o = self.fake_owner(); warm = self.fake_warm()
        o._mailcortex_refresh_screen = lambda: setattr(o, "screen_state", "blocked")
        with mock.patch.object(self.c, "owner_matches", return_value=True), \
             mock.patch.object(self.c, "pending_terminal", return_value=False):
            self.assertEqual(self.c.owner_control(o, self.request(), warm)["status"], "busy")
        warm.write_all.assert_not_called()

    def test_missing_or_failed_barrier_fails_closed(self):
        o = self.fake_owner(); warm = self.fake_warm()
        o._mailcortex_barrier = mock.Mock(side_effect=OSError("cannot stop child"))
        with mock.patch.object(self.c, "owner_matches", return_value=True), \
             mock.patch.object(self.c, "pending_terminal", return_value=False):
            self.assertEqual(self.c.owner_control(o, self.request(), warm)["status"], "unavailable")
        warm.write_all.assert_not_called()

    def test_owner_instance_is_rechecked_at_write(self):
        o = self.fake_owner(); warm = self.fake_warm()
        with mock.patch.object(self.c, "owner_matches", side_effect=[True, False]), \
             mock.patch.object(self.c, "pending_terminal", return_value=False):
            self.assertEqual(self.c.owner_control(o, self.request(), warm)["status"], "unavailable")
        warm.write_all.assert_not_called()

    def test_owner_requires_process_start_time(self):
        self.assertFalse(self.c.valid_owner({k:v for k,v in self.owner.items() if k != "supervisor_start_time"}))
        expected = dict(self.owner, supervisor_pid=os.getpid(),
                        supervisor_start_time="wrong", pane_tty="/dev/pts/1")
        with mock.patch.object(self.c.os, "ttyname", return_value="/dev/pts/1"), \
             mock.patch.dict(os.environ, TMUX_PANE="%1"):
            self.assertFalse(self.c.owner_matches(self.fake_owner(), expected))

    def test_crash_after_injecting_is_recovered_and_alerted_without_retry(self):
        self.mail(1); self.mail(2)
        a = self.adapter()
        self.w.locked_scan(self.registry, a, now=10)
        a.deliver = mock.Mock(side_effect=SystemExit("watcher killed"))
        with self.assertRaises(SystemExit):
            self.w.locked_scan(self.registry, a, now=12)
        self.assertEqual(self.receipt(1)["wake_state"], "injecting")
        restarted = self.adapter()
        with mock.patch.object(self.w, "report_error") as alert:
            self.assertEqual(self.w.locked_scan(self.registry, restarted, now=15), 0)
            self.assertEqual(alert.call_count, 2)
        for n in (1, 2):
            receipt = self.receipt(n)
            self.assertEqual(receipt["wake_state"], "delivery_unknown")
            self.assertEqual(receipt["reason"], "interrupted_attempt")
            self.assertIn("attempt_id", receipt)
            self.assertIn("attempt_start_time", receipt)
        self.assertEqual(restarted.runner.call_count, 0)
        with mock.patch.object(self.w, "report_error") as alert:
            self.w.locked_scan(self.registry, restarted, now=300)
            alert.assert_not_called()

    def test_legacy_injecting_without_mail_is_also_recovered(self):
        self.w.MAILCORTEX.write_wake_receipt("worker", "<m1@fixture.helm>", "injecting",
                                            wake_updated_at=10)
        with mock.patch.object(self.w, "report_error") as alert:
            self.w.locked_scan(self.registry, self.adapter(), now=12)
            alert.assert_called_once()
        self.assertEqual(self.receipt(1)["wake_state"], "delivery_unknown")

    def alarm_notice(self, n):
        m = EmailMessage()
        m["Message-ID"] = f"<notice{n}@fixture.helm>"
        m["From"] = "mailcortex@fixture.helm"
        m["To"] = "worker@fixture.helm"
        m["Subject"] = "[mailcortex-alarm] seat worker: wake undelivered for 9 min"
        m.set_content("alarm notice body")
        (self.mailbox / "new" / str(n)).write_bytes(m.as_bytes())

    def test_claude_ssh_alarm_notice_is_filed_never_batched(self):
        """Re-review High: scan_batch must run the alarm-subject guard before batching.

        The watcher's own alarm mail is a notice, never a wake, on the claude-ssh
        path too: it must be filed observed/alarm_notice and never enter the batch.
        """
        self.mail(1)
        self.alarm_notice(2)
        a = self.adapter()
        with contextlib.redirect_stderr(io.StringIO()):
            self.w.locked_scan(self.registry, a, now=30)  # coalesce window
            self.w.locked_scan(self.registry, a, now=40)  # batch delivers
        notice = self.w.MAILCORTEX.load_receipt("worker", "<notice2@fixture.helm>")
        self.assertEqual(notice.get("reason"), "alarm_notice",
                         "an alarm notice is filed as a notice on the claude-ssh path too")
        self.assertEqual(notice.get("wake_state"), "observed",
                         "and is never batched into the seat's terminal")
        self.assertEqual(self.receipt(1)["wake_state"], "injected",
                         "the ordinary mail still wakes normally")

    def test_claude_ssh_refusals_record_tracking_and_the_alarm_bound_fires(self):
        """Re-review F3: batch refusals carry first-offer/streak, and the stall
        alarm is evaluated for claude-ssh pending mail, so repeated busy refusals
        cannot evade the bound."""
        self.mail(1)
        busy = self.adapter(status="busy")
        with mock.patch.object(self.w.MAILCORTEX, "deliver") as deliver, \
                mock.patch.object(self.w, "operator_wake_alert") as alert, \
                contextlib.redirect_stderr(io.StringIO()) as log:
            self.w.locked_scan(self.registry, busy, now=30)   # coalesce
            self.w.locked_scan(self.registry, busy, now=40)   # busy refusal #1
            self.w.locked_scan(self.registry, busy, now=100)  # refusal #2
            self.w.locked_scan(self.registry, busy, now=160)  # refusal #3
            receipt = self.receipt(1)
            self.assertEqual(receipt.get("wake_refusal_streak"), 3,
                             "each batch refusal counts the streak")
            self.assertEqual(receipt.get("wake_first_offer_at"), 40,
                             "the first offer is pinned, not refreshed by each refusal")
            idle = self.adapter()
            self.w.locked_scan(self.registry, idle, now=200)
        self.assertIn("id=<m1@fixture.helm>: wake undelivered for", log.getvalue())
        deliver.assert_not_called()
        alert.assert_not_called()
        self.assertIn("wake_alarm_at", self.receipt(1))

    def test_malformed_message_is_quarantined_and_valid_same_seat_continues(self):
        (self.mailbox / "new/0bad").write_text("not a valid message")
        self.mail(1); a = self.adapter()
        with mock.patch.object(self.w, "report_error") as alert:
            self.w.locked_scan(self.registry, a, now=10)
            alert.assert_called_once()
        self.assertFalse((self.mailbox / "new/0bad").exists())
        quarantined = list((self.mailbox / "quarantine").iterdir())
        self.assertEqual(len(quarantined), 1)
        self.assertEqual(quarantined[0].read_text(), "not a valid message")
        diagnostics = list((self.base / "state/rejected/worker").glob("*.json"))
        self.assertEqual(len(diagnostics), 1)
        rejected = json.loads(diagnostics[0].read_text())
        self.assertEqual(rejected["filename"], "0bad")
        self.assertEqual(rejected["first_seen_at"], 10)
        self.assertEqual(rejected["state"], "quarantined")
        self.assertEqual(self.w.locked_scan(self.registry, a, now=12), 1)
        self.assertEqual(self.receipt(1)["wake_state"], "injected")

    def test_the_real_mail_wrapper_defines_what_the_stall_alarm_tests_for(self):
        """claude-warm only reports a seat stuck at starting when this method exists."""
        with mock.patch.dict(os.environ, {"MAILCORTEX_CLAUDE_WAKE": "1"}), \
                mock.patch.dict(sys.modules), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            try:
                self.c.launch(["--help"])
            except SystemExit:
                pass
            warm = sys.modules["mailcortex_warm_owner"]
            self.assertEqual(warm.Supervisor.__name__, "MailOwner")
            self.assertTrue(callable(warm.Supervisor.__dict__.get("_mailcortex_poll_screen")))
            self.assertFalse(hasattr(warm.Supervisor.__bases__[0], "_mailcortex_poll_screen"))

    def test_disabled_launcher_execs_original_with_exact_argv_and_environment(self):
        args = ["--resume", "saved-session", "--control", "state"]
        for flag in (None, "0", "false"):
            with self.subTest(flag=flag), mock.patch.dict(os.environ, clear=True):
                os.environ["PATH"] = "/usr/bin:/bin"
                os.environ["FIXTURE_ENV"] = "preserved"
                if flag is not None: os.environ["MAILCORTEX_CLAUDE_WAKE"] = flag
                before = dict(os.environ)
                with mock.patch.object(self.c.os, "execv", side_effect=SystemExit) as execute:
                    with self.assertRaises(SystemExit): self.c.launch(args)
                original = str(BIN / "claude-warm")
                execute.assert_called_once_with(original, [original, *args])
                self.assertEqual(dict(os.environ), before)

    def test_disabled_launcher_help_control_and_failure_match_original(self):
        env = {"PATH": "/usr/bin:/bin", "HOME": str(self.base),
               "XDG_RUNTIME_DIR": str(self.base / "runtime"),
               "CLAUDE_IDLE_REAL_EXECUTABLE": str(self.base / "missing-executable"),
               "MAILCORTEX_CLAUDE_WAKE": "0"}
        for args in (["--help"], ["--control", "unsupported"], ["--resume", "saved-session"]):
            results = [subprocess.run([str(BIN / name), *args], env=env, capture_output=True,
                                      timeout=8) for name in ("claude-warm", "mailcortex-claude-warm")]
            self.assertEqual([(r.returncode, r.stdout, r.stderr) for r in results[:1]],
                             [(r.returncode, r.stdout, r.stderr) for r in results[1:]])

    def short_dir(self, leaf):
        """AF_UNIX sockets cap at 108 bytes; sandbox tempdirs can exceed that.
        Runtime/socket dirs go under /tmp with short randomized names."""
        # Budget: AF_UNIX caps at 108 bytes; claude-warm adds
        # /claude-idle-compaction/claude-<32hex>/control.sock (~76 bytes)
        # under XDG_RUNTIME_DIR, so the leaf path must stay under ~30.
        import secrets
        path = Path("/tmp") / f"mw{os.getpid()}-{secrets.token_hex(2)}-{leaf}"
        path.mkdir(mode=0o700)
        self.addCleanup(lambda: shutil.rmtree(path, ignore_errors=True))
        return path

    def start_pty(self, admission_race=False, fresh=False, startup_screen="❯ ", expected_status="idle", paint_before_session=False,
                  relaunch_signal=False, hold_signal=False):
        import pty
        import select
        import time
        runtime = self.short_dir("rt")
        home = Path(tempfile.mkdtemp(dir=self.base, prefix="pty-home-"))
        fake = self.base / "fake-claude"
        # Raw fixture models the editable input box and its cleared redraw.
        # A combined text+CR read deliberately remains unsent, like real Ink.
        fake.write_text("#!/usr/bin/env python3\nimport os,sys,signal,tty\n"
                        "tty.setraw(0)\n"
                        "box=lambda t:'\\x1b[2J\\x1b[H\\u276f '+t+'\\r\\n────────\\x1b[1A\\r\\x1b[2C'\n"
                        "signal.signal(signal.SIGUSR1, lambda *a: print('Do you want to proceed?', flush=True))\n"
                        "signal.signal(signal.SIGUSR2, lambda *a: print(" + repr(startup_screen) + ", end='', flush=True))\n"
                        "print(" + (repr(startup_screen) if paint_before_session else "box('')") + ",end='',flush=True)\n"
                        "draft=''\n"
                        "while True:\n"
                        " data=os.read(0,4096)\n"
                        " if data==b'\\x1b[<35;20;10M': continue\n"
                        " if data==b'\\r':\n"
                        "  print('RECEIVED:'+draft,flush=True);draft='';print(box(''),end='',flush=True)\n"
                        " else:\n"
                        "  draft+=data.decode();print(box(draft),end='',flush=True)\n")
        fake.chmod(0o755)
        master, slave = pty.openpty()
        tty = os.ttyname(slave)
        env = dict(os.environ, HOME=str(home), XDG_RUNTIME_DIR=str(runtime), MAILCORTEX_CLAUDE_WAKE='1',
                   XDG_STATE_HOME=str(self.short_dir("st")), TMUX_PANE='%1',
                   CLAUDE_IDLE_REAL_EXECUTABLE=str(fake), CLAUDE_IDLE_CACHE_PROFILE='short',
                   CLAUDE_SHORT_CACHE_IDLE_COMPACT_SECONDS='600', CLAUDE_IDLE_WATCHED_SERVERS='',
                   CLAUDE_IDLE_COMPACT_TRANSCRIPT_QUIESCENCE_SECONDS='1', CLAUDE_IDLE_QUIET_BOUNDARY_SECONDS='2')
        # Explicit allowlist: no credentials, interactive hooks, or real session endpoints.
        env = {k:v for k,v in env.items() if k in {'MAILCORTEX_CLAUDE_WAKE','PATH','HOME','XDG_RUNTIME_DIR','XDG_STATE_HOME','TMUX_PANE',
                'CLAUDE_IDLE_REAL_EXECUTABLE','CLAUDE_IDLE_CACHE_PROFILE',
                'CLAUDE_SHORT_CACHE_IDLE_COMPACT_SECONDS','CLAUDE_IDLE_WATCHED_SERVERS',
                'CLAUDE_IDLE_COMPACT_TRANSCRIPT_QUIESCENCE_SECONDS', 'CLAUDE_IDLE_QUIET_BOUNDARY_SECONDS'}}
        launcher = BIN / 'mailcortex-claude-warm'
        if admission_race:
            # Force a real permission screen precisely after the cached idle check,
            # before the actual kernel barrier. No production timing hook is added.
            launcher = self.base / 'race-launcher'
            launcher.write_text("#!/usr/bin/env python3\n"
                "import contextlib,os,select,signal,sys\n"
                "sys.path.insert(0," + repr(str(BIN)) + ")\n"
                "import mailcortex_claude as c\n"
                "original=c.paused_child\n"
                "@contextlib.contextmanager\n"
                "def raced(owner):\n"
                " os.kill(owner.pid,signal.SIGUSR1)\n"
                " assert select.select([owner.master_fd],[],[],2)[0]\n"
                " with original(owner): yield\n"
                "c.paused_child=raced\n"
                "raise SystemExit(c.launch(sys.argv[1:]))\n")
            launcher.chmod(0o755)
        if relaunch_signal:
            # Drive the real owner through the stop-and-launch an offline swap does.
            launcher = self.base / 'relaunch-launcher'
            launcher.write_text("#!/usr/bin/env python3\n"
                "import gc,signal,sys\n"
                "sys.path.insert(0," + repr(str(BIN)) + ")\n"
                "import mailcortex_claude as c\n"
                "def swap(*_):\n"
                " owner=next(o for o in gc.get_objects() if type(o).__name__=='MailOwner')\n"
                " assert owner._stop_child_for_relaunch()\n"
                " owner.launch()\n"
                "signal.signal(signal.SIGUSR2,swap)\n"
                "raise SystemExit(c.launch(sys.argv[1:]))\n")
            launcher.chmod(0o755)
        if hold_signal:
            # What the PTY hold calls after its deny keystroke landed.
            launcher = self.base / 'hold-launcher'
            launcher.write_text("#!/usr/bin/env python3\n"
                "import gc,signal,sys\n"
                "sys.path.insert(0," + repr(str(BIN)) + ")\n"
                "import mailcortex_claude as c\n"
                "def denied(*_):\n"
                " owner=next(o for o in gc.get_objects() if type(o).__name__=='MailOwner')\n"
                " owner._hold_denied('8cff4170a00bcf12e8fff170')\n"
                "signal.signal(signal.SIGUSR2,denied)\n"
                "raise SystemExit(c.launch(sys.argv[1:]))\n")
            launcher.chmod(0o755)
        process = subprocess.Popen([str(launcher)], stdin=slave,
                                   stdout=slave, stderr=slave, env=env, start_new_session=True)
        os.close(slave)
        output = bytearray()
        def cleanup():
            process.terminate()
            try: process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill(); process.wait(timeout=2)
            os.close(master)
        self.addCleanup(cleanup)
        def drain(duration=0.05):
            until = time.monotonic() + duration
            while time.monotonic() < until:
                ready, _, _ = select.select([master], [], [], max(0, until-time.monotonic()))
                if ready:
                    try: output.extend(os.read(master, 65536))
                    except OSError: break
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            paths = list(runtime.glob('claude-idle-compaction/claude-*/state.json'))
            drain()
            if paths and b'\xe2\x9d\xaf' in output: break
            if process.poll() is not None: self.fail(output.decode(errors='replace'))
        self.assertTrue(paths, output.decode(errors='replace'))
        path = paths[0]
        state = json.loads(path.read_text())
        control = Path(state['control_socket'])
        transcript = home / 'transcript.jsonl'; transcript.write_text('')
        sid = 'b' * 32
        def event(name):
            return self.c.socket_request(control, dict(kind='event', channel=state['channel'],
                event=name, session_id=sid, transcript_path=str(transcript), stop_hook_active=False))
        self.assertTrue(event('session-start')['ok'])
        if not fresh:
            self.assertTrue(event('stop')['ok'])
        import signal
        if not paint_before_session:
            os.kill(state['pid'], signal.SIGUSR2)
        owner = dict(self.owner, channel=state['channel'], session_id=sid,
                     supervisor_pid=process.pid, supervisor_start_time=state["supervisor_start_time"], epoch=0 if fresh else 1, pane_tty=tty)
        request = dict(self.request(), channel=state['channel'], owner=owner)
        # Status requests omit the admission-only text field.
        def status():
            r = dict(request, command='mailcortex-status'); r.pop('text')
            return self.c.socket_request(control, r)
        while time.monotonic() < deadline:
            drain()
            if status()['status'] == expected_status: break
        self.assertEqual(status()['status'], expected_status, output.decode(errors='replace'))
        return control, request, event, master, output, drain, path

    def test_real_pty_fullscreen_painted_before_first_bind_admits(self):
        for mode, frames in FULLSCREEN.items():
            with self.subTest(mode=mode):
                control, request, event, master, output, drain, path = self.start_pty(
                    fresh=True, startup_screen=frames["empty"].decode(), paint_before_session=True)
                state = json.loads(path.read_text())
                self.assertIsNotNone(state["mailcortex_startup_idle_at"])
                self.assertEqual(state["completed_turn_epoch"], 0)
                self.assertFalse(state["dirty"])
                self.assertIsNone(state["timer_deadline"])
                os.write(master, b"\x1b[<35;20;10M")
                drain(0.2)
                self.assertIsNone(json.loads(path.read_text())["last_local_input"])
                self.assertEqual(self.c.socket_request(control, request)["status"], "accepted")

    def test_real_pty_first_bind_keeps_classic_reset_and_new_session_fence(self):
        for screen in (CAPTURED_PLACEHOLDER.decode(), FULLSCREEN["native"]["typed"].decode(),
                       FULLSCREEN["native"]["permission"].decode(), FULLSCREEN["native"]["busy"].decode()):
            with self.subTest(screen=screen[:30]):
                self.start_pty(fresh=True, startup_screen=screen, paint_before_session=True, expected_status="busy")
        control, request, event, master, output, drain, path = self.start_pty(
            fresh=True, startup_screen=FULLSCREEN["native"]["empty"].decode(), paint_before_session=True)
        state = json.loads(path.read_text())
        changed = dict(kind="event", channel=state["channel"], event="session-start",
                       session_id="c" * 32, transcript_path=state["transcript_path"])
        self.assertTrue(self.c.socket_request(control, changed)["ok"])
        self.assertEqual(self.c.socket_request(control, request)["status"], "unavailable")
        self.assertIsNone(json.loads(path.read_text())["mailcortex_startup_idle_at"])

    def test_real_pty_completed_compaction_establishes_mail_idle_boundary(self):
        control, request, event, master, output, drain, path = self.start_pty()
        before = json.loads(path.read_text())
        self.assertTrue(event('user-prompt-submit')['ok'])
        self.assertEqual(self.c.socket_request(control, request)['status'], 'busy')
        self.assertTrue(event('post-compact')['ok'])
        with Path(before['transcript_path']).open('a') as stream:
            stream.write(json.dumps({'type': 'atis-latch'}) + '\n')
        drain(0.1)
        status = dict(request, command='mailcortex-status'); status.pop('text')
        self.assertEqual(self.c.socket_request(control, status)['status'], 'idle')
        after = json.loads(path.read_text())
        self.assertEqual(after['last_normal_stop'], before['last_normal_stop'])
        self.assertEqual(after['completed_turn_epoch'], before['completed_turn_epoch'])
        self.assertGreater(after['mailcortex_post_compact_idle_at'], before['last_normal_stop'])
        self.assertEqual(self.c.socket_request(control, request)['status'], 'accepted')
        drain(0.2)
        self.assertIn(b'RECEIVED:short wake', output)
        self.assertEqual(self.c.socket_request(control, request)['status'], 'busy')

    def test_real_pty_compaction_rebind_keeps_the_painted_prompt(self):
        # Honey, 13-16 Nov 2026: Claude announces a compaction with a
        # SessionStart for the SAME session before PostCompact and does not
        # repaint the prompt. Wiping the screen model there left three idle
        # seats answering busy to every mail wake for days.
        control, request, event, master, output, drain, path = self.start_pty()
        before = json.loads(path.read_text())
        self.assertTrue(event('session-start')['ok'])
        self.assertTrue(event('post-compact')['ok'])
        drain(0.1)
        status = dict(request, command='mailcortex-status'); status.pop('text')
        self.assertEqual(self.c.socket_request(control, status)['status'], 'idle')
        after = json.loads(path.read_text())
        self.assertEqual(after['session_id'], before['session_id'])
        self.assertEqual(after['herdr_screen_state'], 'idle')
        self.assertEqual(self.c.socket_request(control, request)['status'], 'accepted')
        drain(0.2)
        self.assertIn(b'RECEIVED:short wake', output)

    def test_real_pty_background_notice_preserves_post_compact_idle(self):
        control, request, event, master, output, drain, path = self.start_pty()
        self.assertTrue(event('post-compact')['ok'])
        before = json.loads(path.read_text())
        self.assertTrue(event('session-activity')['ok'])
        drain(0.1)
        after = json.loads(path.read_text())
        self.assertEqual(after['last_lifecycle_activity'], before['last_lifecycle_activity'])
        status = dict(request, command='mailcortex-status'); status.pop('text')
        self.assertEqual(self.c.socket_request(control, status)['status'], 'idle')

    def test_real_pty_post_compact_activity_and_unsafe_screen_stay_busy(self):
        for activity in ('user-prompt-submit', 'typing',
                         'partial-record', 'malformed-record', 'permission', 'unknown-screen'):
            with self.subTest(activity=activity):
                control, request, event, master, output, drain, path = self.start_pty()
                self.assertTrue(event('post-compact')['ok'])
                state = json.loads(path.read_text())
                if activity in ('user-prompt-submit', 'session-activity'):
                    self.assertTrue(event(activity)['ok'])
                elif activity == 'typing':
                    os.write(master, b'unfinished draft')
                elif activity == 'permission':
                    import signal
                    os.kill(state['pid'], signal.SIGUSR1)
                elif activity == 'unknown-screen':
                    # The fixture renders this incomplete escape, not a real child.
                    os.write(master, b'\x1b[')
                else:
                    with Path(state['transcript_path']).open('a') as stream:
                        stream.write('{"type":' if activity == 'partial-record' else '{bad-json}\n')
                drain(0.2)
                status = dict(request, command='mailcortex-status'); status.pop('text')
                self.assertEqual(self.c.socket_request(control, status)['status'], 'busy')
                self.assertEqual(self.c.socket_request(control, request)['status'], 'busy')
                self.assertNotIn(b'RECEIVED:short wake', output)

    def test_post_compact_boundary_preserves_all_busy_guards(self):
        owner = self.fake_owner()
        owner.last_lifecycle_activity = 20
        owner.mailcortex_post_compact_idle_at = 20
        gates = (("status", "active"), ("screen_state", "blocked"),
                 ("screen_state", "unknown"), ("compacting", True),
                 ("lifecycle_health", "missing"), ("recovery_pending", True),
                 ("recovery_awaiting", True), ("mailcortex_input_dirty", True),
                 ("transcript_gate_blocked", True), ("transcript_partial", b'{'),
                 ("transcript_quiescence_deadline", 30), ("last_local_input", 20),
                 ("last_lifecycle_activity", 21))
        with mock.patch.object(self.c, 'owner_matches', return_value=True), \
             mock.patch.object(self.c, 'pending_terminal', return_value=False):
            status = dict(self.request(), command='mailcortex-status'); status.pop('text')
            self.assertEqual(self.c.owner_control(owner, status, self.fake_warm())['status'], 'idle')
            for field, value in gates:
                with self.subTest(field=field, value=value):
                    previous = getattr(owner, field)
                    setattr(owner, field, value)
                    warm = self.fake_warm()
                    self.assertEqual(self.c.owner_control(owner, self.request(), warm)['status'], 'busy')
                    warm.write_all.assert_not_called()
                    setattr(owner, field, previous)
        with mock.patch.object(self.c, 'owner_matches', return_value=False):
            self.assertEqual(self.c.owner_control(owner, self.request(), self.fake_warm())['status'], 'unavailable')

    def test_real_pty_captured_suggestion_admits_once(self):
        control, request, event, master, output, drain, path = self.start_pty(
            startup_screen=CAPTURED_SUGGESTION.decode())
        self.assertEqual(self.c.socket_request(control, request)['status'], 'accepted')
        drain(0.2)
        self.assertIn(b'RECEIVED:short wake', output)
        self.assertEqual(self.c.socket_request(control, request)['status'], 'busy')

    def test_real_pty_captured_placeholder_fresh_admits(self):
        control, request, event, master, output, drain, path = self.start_pty(
            fresh=True, startup_screen=CAPTURED_PLACEHOLDER.decode())
        self.assertEqual(self.c.socket_request(control, request)['status'], 'accepted')
        drain(0.2)
        self.assertIn(b'RECEIVED:short wake', output)
        self.assertEqual(json.loads(path.read_text())['completed_turn_epoch'], 0)

    def test_real_pty_captured_normal_suggestion_string_refuses(self):
        control, request, event, master, output, drain, path = self.start_pty(
            startup_screen=CAPTURED_TYPED.decode(), expected_status='busy')
        self.assertEqual(self.c.socket_request(control, request)['status'], 'busy')
        self.assertNotIn(b'RECEIVED:short wake', output)

    def test_real_pty_suggestion_never_overrides_local_input(self):
        control, request, event, master, output, drain, path = self.start_pty(
            startup_screen=(CAPTURED_SUGGESTION + CAPTURED_CURSOR_SUGGESTION_DELTA).decode())
        os.write(master, b'x')
        drain(0.2)
        self.assertEqual(self.c.socket_request(control, request)['status'], 'busy')
        self.assertNotIn(b'RECEIVED:short wake', output)

    def test_real_pty_fresh_idle_seat_admits_without_a_stop(self):
        control, request, event, master, output, drain, path = self.start_pty(fresh=True)
        state = json.loads(path.read_text())
        self.assertEqual(state['completed_turn_epoch'], 0)
        self.assertIsNone(state['last_normal_stop'])
        self.assertFalse(state['dirty'])
        self.assertIsNone(state['timer_deadline'])
        self.assertIsNotNone(state['mailcortex_startup_idle_at'])
        # Startup readiness is exclusively a mail boundary. Neither native
        # compaction nor other manual injections may borrow it.
        for command in ('trigger', 'inject'):
            response = self.c.socket_request(control, dict(kind='control',
                channel=state['channel'], command=command, text='/reload-plugins'))
            self.assertFalse(response['ok'])
            self.assertEqual(response['state']['last_gate_rejection_reason'], 'no-normal-stop')
        self.assertEqual(self.c.socket_request(control, request)['status'], 'accepted')
        drain(0.2)
        self.assertIn(b'RECEIVED:short wake', output)
        self.assertEqual(self.c.socket_request(control, request)['status'], 'busy')

    def test_real_pty_fresh_startup_notice_or_prompt_gets_no_wake(self):
        for screen in ('Starting Claude; please wait',
                       'WARNING: Loading development channels\n❯ ',
                       'WARNING: Loading development channels\nEnter to confirm\n❯ ',
                       'Do you want to proceed?\n❯ ', '❯ unfinished draft',
                       '✻ Working…', 'Select a startup option\n❯ Continue'):
            with self.subTest(screen=screen):
                control, request, event, master, output, drain, path = self.start_pty(
                    fresh=True, startup_screen=screen, expected_status='busy')
                drain(0.2)
                self.assertEqual(self.c.socket_request(control, request)['status'], 'busy')
                self.assertNotIn(b'RECEIVED:short wake', output)
                self.assertEqual(json.loads(path.read_text())['completed_turn_epoch'], 0)

    def test_real_pty_fresh_activity_cannot_borrow_startup_idle(self):
        for activity in ('user-prompt-submit', 'typing',
                         'user-record', 'assistant-record', 'malformed-record', 'partial-record'):
            with self.subTest(activity=activity):
                control, request, event, master, output, drain, path = self.start_pty(fresh=True)
                state = json.loads(path.read_text())
                if activity in ('user-prompt-submit', 'session-activity'):
                    self.assertTrue(event(activity)['ok'])
                elif activity == 'typing':
                    os.write(master, b'half typed')
                else:
                    payload = {'user-record': '{"type":"user"}\n',
                               'assistant-record': '{"type":"assistant"}\n',
                               'malformed-record': '{bad-json}\n',
                               'partial-record': '{"type":'}[activity]
                    with Path(state['transcript_path']).open('a') as stream:
                        stream.write(payload)
                drain(0.2)
                self.assertEqual(self.c.socket_request(control, request)['status'], 'busy')
                self.assertNotIn(b'RECEIVED:short wake', output)

    def test_real_pty_fresh_permission_between_check_and_write_gets_no_wake(self):
        control, request, event, master, output, drain, path = self.start_pty(
            admission_race=True, fresh=True)
        self.assertEqual(self.c.socket_request(control, request)['status'], 'busy')
        drain(0.2)
        self.assertIn(b'Do you want to proceed?', output)
        self.assertNotIn(b'RECEIVED:', output)
        self.assertNotIn(b'short wake', output)

    def test_real_pty_owner_admits_once_without_terminal_typing(self):
        control, request, event, master, output, drain, path = self.start_pty()
        self.assertEqual(self.c.socket_request(control, request)['status'], 'accepted')
        drain(0.2)
        self.assertIn(b'RECEIVED:short wake', output)
        self.assertEqual(self.c.socket_request(control, request)['status'], 'busy')

    def test_real_pty_permission_between_idle_check_and_write_gets_no_wake(self):
        control, request, event, master, output, drain, path = self.start_pty(admission_race=True)
        self.assertEqual(self.c.socket_request(control, request)['status'], 'busy')
        drain(0.2)
        self.assertIn(b'Do you want to proceed?', output)
        self.assertNotIn(b'RECEIVED:', output)
        self.assertNotIn(b'short wake', output)
        self.assertEqual(json.loads(path.read_text())['status'], 'idle')

    def test_barrier_resumes_fake_child_when_supervisor_is_killed(self):
        import signal
        import time
        child = subprocess.Popen(['/usr/bin/python3', '-c', 'import time; time.sleep(20)'])
        self.addCleanup(lambda: (os.kill(child.pid, signal.SIGCONT), child.terminate(), child.wait(timeout=3)))
        ready = self.base / 'barrier-ready'
        # A disposable supervisor fixture, never the user's supervisor.
        script = self.base / 'crash-owner.py'
        script.write_text('import sys,time,types\nfrom pathlib import Path\n'
            + 'sys.path.insert(0,' + repr(str(BIN)) + ')\nimport mailcortex_claude as c\n'
            + 'owner=types.SimpleNamespace(pid=' + str(child.pid) + ',_pty_still_owned=lambda:True)\n'
            + 'with c.paused_child(owner):\n Path(' + repr(str(ready)) + ').touch()\n time.sleep(20)\n')
        supervisor = subprocess.Popen(['/usr/bin/python3', str(script)])
        self.addCleanup(lambda: (supervisor.kill() if supervisor.poll() is None else None, supervisor.wait(timeout=3)))
        deadline = time.monotonic() + 3
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(ready.exists())
        stat_path = Path(f'/proc/{child.pid}/stat')
        self.assertEqual(stat_path.read_text().rsplit(')',1)[1].split()[0], 'T')
        supervisor.kill(); supervisor.wait(timeout=3)
        while stat_path.read_text().rsplit(')',1)[1].split()[0] == 'T' and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertNotEqual(stat_path.read_text().rsplit(')',1)[1].split()[0], 'T')

    def test_real_pty_permission_screen_refuses(self):
        import signal
        control, request, event, master, output, drain, path = self.start_pty()
        state = json.loads(path.read_text())
        os.kill(state['pid'], signal.SIGUSR1)
        drain(0.2)
        self.assertEqual(self.c.socket_request(control, request)['status'], 'busy')
        self.assertNotIn(b'RECEIVED:short wake', output)

    def test_real_pty_stop_does_not_erase_half_typed_input(self):
        control, request, event, master, output, drain, path = self.start_pty()
        self.assertTrue(event('user-prompt-submit')['ok'])
        os.write(master, b'half typed')
        drain(0.2)
        self.assertTrue(event('stop')['ok'])
        request['owner']['epoch'] = 2
        drain(1.3)
        self.assertEqual(self.c.socket_request(control, request)['status'], 'busy')
        self.assertNotIn(b'RECEIVED:short wake', output)

    def test_real_pty_timed_out_approval_makes_the_seat_carry_on(self):
        import signal
        for unknown in (False, True):
            with self.subTest(unknown_record=unknown):
                control, request, event, master, output, drain, path = self.start_pty(hold_signal=True)
                self.assertTrue(event('user-prompt-submit')['ok'])
                state = json.loads(path.read_text())
                if unknown:
                    # A record type no release of ours has seen latches the gate.
                    with Path(state['transcript_path']).open('a') as stream:
                        stream.write('{"type":"never-seen-before"}\n')
                drain(0.3)
                os.kill(state['supervisor_pid'], signal.SIGUSR2)
                for _ in range(200):
                    drain(0.1)
                    if b'RECEIVED:APPROVAL TIMEOUT' in output: break
                drain(1.0)
                self.assertEqual(bytes(output).count(b'RECEIVED:APPROVAL TIMEOUT, not a refusal'), 1)

    def test_real_pty_timed_out_approval_never_types_over_a_draft(self):
        import signal
        control, request, event, master, output, drain, path = self.start_pty(hold_signal=True)
        self.assertTrue(event('user-prompt-submit')['ok'])
        os.write(master, b'half typed'); drain(0.5)
        os.kill(json.loads(path.read_text())['supervisor_pid'], signal.SIGUSR2)
        drain(9.0)
        self.assertNotIn(b'APPROVAL', output); self.assertNotIn(b'RECEIVED:', output)
        self.assertTrue(json.loads(path.read_text())['mailcortex_hold_notice_pending'])

    def test_real_pty_swapped_child_admits_a_wake_with_no_human_turn(self):
        import signal
        # A repaint that clears first, as a real TUI redraws its prompt box.
        control, request, event, master, output, drain, path = self.start_pty(
            relaunch_signal=True, startup_screen='\x1b[2J\x1b[H❯ \r\n' + '─' * 8 + '\x1b[1A\r\x1b[2C')
        before = json.loads(path.read_text())
        # A turn has ended, and a bad record has latched the transcript gate.
        with Path(before['transcript_path']).open('a') as stream:
            stream.write('{bad-json}\n')
        drain(0.3)
        self.assertEqual(self.c.socket_request(control, request)['status'], 'busy')
        os.kill(before['supervisor_pid'], signal.SIGUSR2)
        for _ in range(100):
            drain(0.1)
            state = json.loads(path.read_text())
            if state['pid'] and state['pid'] != before['pid']:
                break
        self.assertNotEqual(state['pid'], before['pid'])
        drain(0.5)
        self.assertTrue(event('session-start')['ok'])
        os.kill(state['pid'], signal.SIGUSR2)
        request['owner']['epoch'] = 0
        status = dict(request, command='mailcortex-status'); status.pop('text')
        for _ in range(50):
            drain(0.1)
            if self.c.socket_request(control, status)['status'] == 'idle':
                break
        self.assertEqual(self.c.socket_request(control, request)['status'], 'accepted')
        drain(0.3)
        self.assertIn(b'RECEIVED:short wake', output)

    def test_relaunched_child_can_become_ready_for_mail_again(self):
        owner = self.fake_owner()
        owner._reset_transcript_cursor = mock.Mock()
        owner.completed_turn_epoch = 7
        owner.last_local_input = 5
        owner.mailcortex_input_dirty = True
        self.c.forget_previous_child(owner)
        self.assertTrue(owner.mailcortex_relaunched)
        self.assertEqual(owner.status, 'starting')
        self.assertIsNone(self.c.wake_idle_boundary(owner))
        # Every term of the startup-ready check that the old child had poisoned.
        self.assertEqual((owner.completed_turn_epoch, owner.last_normal_stop,
                          owner.last_local_input, owner.mailcortex_input_dirty), (0, None, None, False))
        owner.mailcortex_startup_idle_at = 40
        self.assertEqual(self.c.wake_idle_boundary(owner), 40)


if __name__ == "__main__":
    unittest.main()
