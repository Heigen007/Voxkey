"""Hotkeys through RegisterHotKey.

A bug here is expensive: get it wrong and Enter is swallowed system-wide, or
it reaches the app and submits an empty form a second before the transcript
gets pasted into it.

The Windows tests register real hotkeys on an unlikely combo
(Ctrl+Alt+Shift+F24). Enter and Esc are never pressed: if taking them failed,
they would land in whatever window has focus. Instead the tests check that
another thread cannot register them while the listener holds them.
"""

import ctypes
import sys
import threading
import time
from ctypes import wintypes

import pytest

from voxkey import hotkey
from voxkey.hotkey import (
    MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN, VK_ESCAPE, VK_RETURN, WM_HOTKEY,
    HotkeyError, HotkeyListener, parse_combo,
)

TEST_COMBO = 'ctrl+alt+shift+f24'
VK_F24 = 0x87
TEST_KEYS = (0x11, 0x12, 0x10, VK_F24)

windows_only = pytest.mark.skipif(sys.platform != 'win32', reason='RegisterHotKey is Win32')


# -- parsing ------------------------------------------------------------------

def test_the_default_combo_parses():
    assert parse_combo('ctrl+alt+space') == (MOD_CONTROL | MOD_ALT, 0x20)


@pytest.mark.parametrize('combo, expected', [
    (' Control + Alt + K ', (MOD_CONTROL | MOD_ALT, ord('K'))),
    ('win+shift+f9', (MOD_WIN | MOD_SHIFT, 0x78)),
    ('ctrl+`', (MOD_CONTROL, 0xC0)),
    ('alt+page up', (MOD_ALT, 0x21)),
    ('f24', (0, VK_F24)),
])
def test_names_case_and_spaces(combo, expected):
    assert parse_combo(combo) == expected


@pytest.mark.parametrize('combo', ['', 'ctrl', 'ctrl+', 'ctrl+a+b', 'ctrl+ы', 'ctrl+f25', 'ctrl+nosuchkey'])
def test_bad_combos_raise_a_readable_error(combo):
    with pytest.raises(HotkeyError, match='Could not register the hotkey'):
        parse_combo(combo)


# -- which message means what -------------------------------------------------

@pytest.fixture()
def idle_listener():
    return HotkeyListener('ctrl+alt+space', on_toggle=lambda: None, on_cancel=lambda: None)


def test_the_hotkey_toggles(idle_listener):
    assert idle_listener.action_for(WM_HOTKEY, hotkey.MAIN_ID) == 'toggle'


def test_enter_and_esc_mean_nothing_outside_a_recording(idle_listener):
    for hotkey_id, _, _, _ in hotkey.RECORDING_KEYS:
        assert idle_listener.action_for(WM_HOTKEY, hotkey_id) is None


def test_enter_stops_and_esc_cancels_while_recording(idle_listener):
    idle_listener._armed = [hotkey_id for hotkey_id, _, _, _ in hotkey.RECORDING_KEYS]
    actions = {
        (modifiers, vk): idle_listener.action_for(WM_HOTKEY, hotkey_id)
        for hotkey_id, modifiers, vk, _ in hotkey.RECORDING_KEYS
    }
    assert actions[(0, VK_RETURN)] == 'toggle'
    assert actions[(MOD_CONTROL, VK_RETURN)] == 'toggle'
    assert actions[(0, VK_ESCAPE)] == 'cancel'


def test_other_messages_are_ignored(idle_listener):
    assert idle_listener.action_for(0x0100, hotkey.MAIN_ID) is None
    assert idle_listener.action_for(WM_HOTKEY, 999) is None


# -- real Windows -------------------------------------------------------------

def _press(*vks):
    user32 = ctypes.windll.user32
    for vk in vks:
        user32.keybd_event(vk, 0, 0, 0)
    for vk in reversed(vks):
        user32.keybd_event(vk, 0, 2, 0)


def _can_take(modifiers, vk):
    """Try to register the key from a fresh thread; release it if that worked."""
    result = {}

    def attempt():
        user32 = ctypes.WinDLL('user32', use_last_error=True)
        user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
        taken = bool(user32.RegisterHotKey(None, 77, modifiers, vk))
        if taken:
            user32.UnregisterHotKey(None, 77)
        result['ok'] = taken

    thread = threading.Thread(target=attempt)
    thread.start()
    thread.join(2)
    return result['ok']


def _wait_for(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _has_input_desktop():
    """Synthetic key presses need an interactive desktop; a service session has none."""
    handle = ctypes.windll.user32.OpenInputDesktop(0, False, 0x0100)  # DESKTOP_SWITCHDESKTOP
    if handle:
        ctypes.windll.user32.CloseDesktop(handle)
    return bool(handle)


@pytest.fixture()
def listener():
    calls = []
    instance = HotkeyListener(
        TEST_COMBO,
        on_toggle=lambda: calls.append('toggle'),
        on_cancel=lambda: calls.append('cancel'),
    )
    instance.calls = calls  # type: ignore[attr-defined]
    instance.start()
    yield instance
    instance.stop()


@windows_only
def test_enter_and_esc_are_taken_only_while_recording(listener):
    assert _can_take(0, VK_RETURN), 'Enter must stay free outside a recording'
    listener.set_recording(True)
    assert _wait_for(lambda: not _can_take(0, VK_RETURN)), 'Enter was not taken for the recording'
    assert not _can_take(0, VK_ESCAPE)
    assert not _can_take(MOD_CONTROL, VK_RETURN)
    listener.set_recording(False)
    assert _wait_for(lambda: _can_take(0, VK_RETURN)), 'Enter was not given back after the recording'
    assert _can_take(0, VK_ESCAPE)


@windows_only
def test_a_combo_in_use_fails_loudly(listener):
    second = HotkeyListener(TEST_COMBO, on_toggle=lambda: None, on_cancel=lambda: None)
    with pytest.raises(HotkeyError, match='another program already uses it'):
        second.start()


@windows_only
def test_stop_releases_the_combo_and_can_be_repeated(listener, caplog):
    listener.stop()
    assert _wait_for(lambda: _can_take(MOD_CONTROL | MOD_ALT | MOD_SHIFT, VK_F24))
    listener.stop()
    assert not [r for r in caplog.records if r.levelname == 'ERROR']


@windows_only
@pytest.mark.skipif(sys.platform == 'win32' and not _has_input_desktop(), reason='no interactive desktop')
def test_pressing_the_combo_toggles(listener):
    _press(*TEST_KEYS)
    assert _wait_for(lambda: listener.calls == ['toggle']), 'the key press was not delivered'
    _press(*TEST_KEYS)
    assert _wait_for(lambda: listener.calls == ['toggle', 'toggle'])


@windows_only
@pytest.mark.skipif(sys.platform == 'win32' and not _has_input_desktop(), reason='no interactive desktop')
def test_a_failing_callback_does_not_kill_the_hotkey_thread(listener):
    def boom():
        raise RuntimeError('boom')

    good = listener._actions['toggle']
    listener._actions['toggle'] = boom
    _press(*TEST_KEYS)
    time.sleep(0.3)
    listener._actions['toggle'] = good
    _press(*TEST_KEYS)
    assert _wait_for(lambda: listener.calls == ['toggle']), 'the hotkey thread died after a callback error'
