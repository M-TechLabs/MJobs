"""Owner entry of the one-time JIT registration value from the console.

The value is typed at the owner's own terminal with echo disabled. It is never
read from argv, environment variables, a file, a pipe or a log, and no function
here accepts it as an argument. The result is a pilot_supervisor.Secret whose
repr is redacted. Errors are fixed strings that never include typed input.

Limitation: Python strings cannot be zeroed. The read buffer is a bytearray that
is cleared after conversion, but the Secret value itself lives until the
interpreter exits. Callers must pass it straight to the listener's stdin and drop it.
"""
from __future__ import annotations

import re
import sys
from typing import Callable, TextIO

from tools.local_runner import pilot_supervisor as supervisor

MAX_JIT_ENTRY_BYTES = 65536
_VALUE = re.compile(r"[A-Za-z0-9+/=]{16,%d}" % MAX_JIT_ENTRY_BYTES)
_ENTER = (b"\r", b"\n")
_CANCEL = b"\x1b"
_INTERRUPT = b"\x03"
_BACKSPACE = (b"\x08", b"\x7f")


class EntryRefused(Exception):
    """Fixed message only; never carries typed characters."""


def _windows_getch() -> bytes:  # pragma: no cover - requires a Windows console
    import msvcrt
    return msvcrt.getch()


def _posix_getch() -> bytes:  # pragma: no cover - requires a POSIX terminal
    import termios
    import tty
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        return sys.stdin.buffer.read(1)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)


def _default_getch() -> Callable[[], bytes]:
    return _windows_getch if sys.platform == "win32" else _posix_getch


def read_hidden(getch: Callable[[], bytes] | None = None, *,
                limit: int = MAX_JIT_ENTRY_BYTES) -> supervisor.Secret:
    """Read one line of key presses without echo; return it as a redacted Secret.

    getch returns one key press as bytes. Enter (CR or LF) ends the value, Esc
    cancels, Backspace edits, Ctrl-C refuses. Only a single line that matches the
    JIT shape is accepted; anything else is refused without echoing it.
    """
    read_key = getch or _default_getch()
    buffer = bytearray()
    try:
        while True:
            key = read_key()
            if not isinstance(key, (bytes, bytearray)) or len(key) != 1:
                raise EntryRefused("entry key refused")
            if key in _ENTER:
                break
            if key == _CANCEL or key == _INTERRUPT:
                raise EntryRefused("entry cancelled")
            if key in _BACKSPACE:
                if buffer:
                    buffer.pop()
                continue
            if key in (b"\x00", b"\xe0") or len(buffer) >= limit:
                raise EntryRefused("entry refused")  # Function keys and oversize input.
            buffer += key
        value = buffer.decode("ascii")
        if not _VALUE.fullmatch(value):
            raise EntryRefused("entry shape refused")
        return supervisor.Secret(value)
    except (UnicodeDecodeError, OSError, ValueError):
        raise EntryRefused("entry refused") from None
    finally:
        for index in range(len(buffer)):
            buffer[index] = 0
        buffer.clear()


def prompt_for_slot(slot: int, *, getch: Callable[[], bytes] | None = None,
                    output: TextIO | None = None) -> supervisor.Secret:
    """Prompt once for one listener. Only the slot number is printed, never input."""
    if not isinstance(slot, int) or isinstance(slot, bool) or slot not in (0, 1):
        raise EntryRefused("slot refused")
    stream = output or sys.stderr
    stream.write(f"Enter the one-time JIT value for slot {slot} (input hidden, Enter to finish): ")
    stream.flush()
    secret = read_hidden(getch)
    stream.write("\n")
    stream.flush()
    return secret
