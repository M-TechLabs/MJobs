"""Fake key-press tests for owner JIT entry. Nothing here contacts GitHub or a runner."""
from __future__ import annotations

import io
from pathlib import Path

import pytest

from tools.local_runner import owner_secret_entry as entry
from tools.local_runner import pilot_supervisor as supervisor

VALUE = 'QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo=ABCDEF'
MARKER = 'SYNTHETIC_OWNER_ENTRY_MARKER_do_not_leak'


def keys(text: str, terminator: bytes = b'\r'):
    """Yield each character as one key press, then the terminator."""
    presses = [text[i:i + 1].encode('ascii') for i in range(len(text))]
    presses.append(terminator)
    iterator = iter(presses)

    def getch():
        return next(iterator)
    return getch


def test_reads_typed_value_into_redacted_secret():
    secret = entry.read_hidden(keys(VALUE))
    assert isinstance(secret, supervisor.Secret)
    assert secret.reveal() == VALUE
    assert VALUE not in repr(secret)
    assert repr(secret) == 'Secret(<redacted>)'


def test_line_feed_also_finishes_entry():
    assert entry.read_hidden(keys(VALUE, b'\n')).reveal() == VALUE


def test_backspace_edits_before_finishing():
    getch = keys(VALUE + 'X' + '\x08')
    assert entry.read_hidden(getch).reveal() == VALUE


def test_escape_and_ctrl_c_cancel_without_echo_of_input(capsys):
    with pytest.raises(entry.EntryRefused) as excinfo:
        entry.read_hidden(keys(MARKER, b'\x1b'))
    assert MARKER not in str(excinfo.value)
    with pytest.raises(entry.EntryRefused):
        entry.read_hidden(keys(MARKER, b'\x03'))
    assert capsys.readouterr() == ('', '')


@pytest.mark.parametrize('text', ['has space', 'bad!char', 'x', 'a' * 5])
def test_shape_refusal_is_generic_and_never_echoes_input(text):
    marked = text + MARKER
    with pytest.raises(entry.EntryRefused) as excinfo:
        entry.read_hidden(keys(marked))
    assert MARKER not in str(excinfo.value)
    assert MARKER not in repr(excinfo.value.args)


def test_function_key_prefix_is_refused():
    presses = iter([b'\xe0', b'H', b'\r'])
    with pytest.raises(entry.EntryRefused):
        entry.read_hidden(lambda: next(presses))


def test_oversize_entry_refused_at_limit():
    with pytest.raises(entry.EntryRefused):
        entry.read_hidden(keys('A' * 40), limit=16)


def test_non_single_byte_key_is_refused():
    with pytest.raises(entry.EntryRefused):
        entry.read_hidden(lambda: 'A')


def test_prompt_prints_slot_only_never_the_value():
    output = io.StringIO()
    secret = entry.prompt_for_slot(1, getch=keys(VALUE), output=output)
    assert secret.reveal() == VALUE
    text = output.getvalue()
    assert 'slot 1' in text
    assert VALUE not in text


@pytest.mark.parametrize('slot', [-1, 2, True, '0', None])
def test_prompt_refuses_unknown_slot(slot):
    with pytest.raises(entry.EntryRefused):
        entry.prompt_for_slot(slot, getch=keys(VALUE), output=io.StringIO())


def test_module_accepts_no_argv_env_file_or_pipe_input():
    source = (Path(entry.__file__)).read_text(encoding='utf-8')
    for forbidden in ('sys.argv', 'os.environ', 'getenv', 'open(', 'argparse',
                      'print(value', 'logging'):
        assert forbidden not in source, forbidden
    assert 'def read_hidden(' in source
    assert 'def prompt_for_slot(' in source
