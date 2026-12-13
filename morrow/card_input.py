"""Windows console input while a study card is waiting for a command."""

import asyncio
from contextlib import contextmanager
import ctypes as c
from ctypes import wintypes as w
import os
import re
import sys


class Key(c.Structure):
    _fields_ = [("down", w.BOOL), ("repeat", w.WORD), ("vk", w.WORD),
                ("scan", w.WORD), ("char", w.WCHAR), ("modifiers", w.DWORD)]


class Mouse(c.Structure):
    _fields_ = [("x", w.SHORT), ("y", w.SHORT), ("buttons", w.DWORD),
                ("modifiers", w.DWORD), ("flags", w.DWORD)]


class Event(c.Union):
    _fields_ = [("key", Key), ("mouse", Mouse)]


class Record(c.Structure):
    _fields_ = [("kind", w.WORD), ("event", Event)]


def command(record):
    if record.kind == 1:  # KEY_EVENT
        key = record.event.key
        if key.down:
            if key.char == "\x03":
                raise KeyboardInterrupt
            if key.char != "\x00":
                return key.char
            return {38: "up", 40: "down", 33: "page_up", 34: "page_down"}.get(key.vk)
    if record.kind == 2:  # MOUSE_EVENT
        mouse = record.event.mouse
        if mouse.flags == 4:  # signed wheel delta in high word
            return "up" if c.c_short(mouse.buttons >> 16).value > 0 else "down"
        if mouse.flags in (0, 2):  # press or second press of a double click
            return {1: "mouse_left", 2: "mouse_right", 4: "u"}.get(mouse.buttons)
    return None


class CardInput:
    """Keep capture through redraws so the terminal also receives button-up."""

    def __init__(self, enabled):
        self.enabled = enabled
        self.api = None
        self.vt_mouse = bool(os.environ.get("WT_SESSION") or os.environ.get("TERM_PROGRAM"))

    def start(self):
        if self.api is not None or not self.enabled or sys.platform != "win32":
            return
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            return
        import msvcrt
        api = c.WinDLL("kernel32", use_last_error=True)
        handle = w.HANDLE(msvcrt.get_osfhandle(sys.stdin.fileno()))
        mode = w.DWORD()
        if not api.GetConsoleMode(handle, c.byref(mode)):
            return
        # Mouse and extended flags on, QuickEdit and VT input off.
        if not api.SetConsoleMode(handle, (mode.value | 0x90) & ~0x240):
            return
        self.api, self.handle, self.mode = api, handle, mode.value
        if self.vt_mouse:
            sys.stdout.write("\x1b[?1000h\x1b[?1006h")
            sys.stdout.flush()

    def close(self):
        if self.api is None:
            return
        self.api.SetConsoleMode(self.handle, self.mode)
        self.api = None
        if self.vt_mouse:
            sys.stdout.write("\x1b[?1006l\x1b[?1000l")
            sys.stdout.flush()

    @contextmanager
    def paused(self):
        self.close()
        try:
            yield
        finally:
            self.start()

    async def read(self):
        if self.api is None:
            return None
        record, count = Record(), w.DWORD()
        sequence = ""
        loop = asyncio.get_running_loop()
        deadline = 0.0
        while True:
            if not self.api.GetNumberOfConsoleInputEvents(self.handle, c.byref(count)):
                self.close()
                return None
            if not count.value:
                if sequence and loop.time() >= deadline:
                    if sequence == "\x1b":
                        return sequence
                    sequence = ""
                await asyncio.sleep(.015)
                continue
            if not self.api.ReadConsoleInputW(self.handle, c.byref(record), 1, c.byref(count)):
                self.close()
                return None
            if count.value:
                key = command(record)
                if not key:
                    continue
                # Some terminal hosts forward SGR mouse packets as key records.
                # Consume the release packet too, so neither ESC nor its digits
                # can trigger boss mode or a judgment.
                if self.vt_mouse and key == "\x1b":
                    sequence = key
                    deadline = loop.time() + .05
                    continue
                if not sequence:
                    return key
                sequence += key
                if sequence in ("\x1b[", "\x1b[<"):
                    continue
                if sequence.startswith("\x1b[<") and key in "0123456789;" and len(sequence) < 40:
                    continue
                match = re.fullmatch(r"\x1b\[<(\d+);\d+;\d+M", sequence)
                sequence = ""
                if match:
                    action = {0: "mouse_left", 1: "u", 2: "mouse_right", 64: "up", 65: "down"}.get(int(match[1]))
                    if action:
                        return action
