"""Global hotkeys through RegisterHotKey - no keyboard hook at all.

Three keys matter:

* the dictation hotkey - registered for the lifetime of the app, so the app
  underneath never sees it and no autocomplete pops up mid-dictation;
* Enter - stops the recording, registered ONLY while recording. If it reached
  the app it would submit the still-empty input a second before the text gets
  pasted into it;
* Esc - cancels, registered ONLY while recording, for the same reason: it
  would otherwise close whatever dialog is in front.

Outside a recording, Enter and Esc pass through untouched.

## Why not a keyboard hook

Up to 0.2.0 this was a blocking low-level keyboard hook (the `keyboard`
package, `suppress=True`). With such a hook Windows waits for our Python
callback before EVERY keystroke in the system. After the laptop wakes from
sleep the process memory is paged out, the callback takes longer than
`LowLevelHooksTimeout` (1000 ms at most), and Windows silently removes the
hook - while the keyboard lags system-wide for the user who just came back.
Observed on a real machine: nearly every "hotkey stopped working" happened
1-5 minutes after a wake from Modern Standby.

RegisterHotKey works the other way round: Windows recognises the combination
itself and posts WM_HOTKEY to our thread. Nobody's keystrokes wait for us,
there is nothing to time out, and sleep or a locked screen cannot break it.
A registered combination never reaches the focused app, so suppression comes
for free.

Windows ties a hotkey to the thread that registered it, so every
RegisterHotKey/UnregisterHotKey call lives on one thread. Other threads ask it
to take or release Enter/Esc by posting a message to its queue.
"""

from __future__ import annotations

import ctypes
import logging
import threading
from collections.abc import Callable
from ctypes import wintypes

from .strings import (
    ERROR_HOTKEY,
    HOTKEY_REASON_BUSY,
    HOTKEY_REASON_FORMAT,
    HOTKEY_REASON_NO_THREAD,
    HOTKEY_REASON_UNKNOWN_KEY,
)

logger = logging.getLogger(__name__)

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

WM_QUIT = 0x0012
WM_HOTKEY = 0x0312
WM_USER = 0x0400
WM_APP = 0x8000
WM_ARM = WM_APP + 1
WM_DISARM = WM_APP + 2
PM_NOREMOVE = 0x0000

VK_RETURN = 0x0D
VK_ESCAPE = 0x1B

START_TIMEOUT_SECONDS = 5.0
STOP_TIMEOUT_SECONDS = 2.0

TOGGLE = 'toggle'
CANCEL = 'cancel'

MAIN_ID = 1
# Enter with Ctrl or Shift too: Ctrl+Enter sends the message in many chats,
# and it must not reach the app during a recording either.
RECORDING_KEYS: tuple[tuple[int, int, int, str], ...] = (
    (10, 0, VK_RETURN, TOGGLE),
    (11, MOD_CONTROL, VK_RETURN, TOGGLE),
    (12, MOD_SHIFT, VK_RETURN, TOGGLE),
    (13, 0, VK_ESCAPE, CANCEL),
)

MODIFIER_NAMES = {
    'ctrl': MOD_CONTROL, 'control': MOD_CONTROL,
    'alt': MOD_ALT,
    'shift': MOD_SHIFT,
    'win': MOD_WIN, 'windows': MOD_WIN, 'super': MOD_WIN, 'cmd': MOD_WIN,
}

KEY_NAMES = {
    'space': 0x20, 'enter': VK_RETURN, 'return': VK_RETURN, 'esc': VK_ESCAPE, 'escape': VK_ESCAPE,
    'tab': 0x09, 'backspace': 0x08, 'insert': 0x2D, 'delete': 0x2E, 'del': 0x2E,
    'home': 0x24, 'end': 0x23, 'pageup': 0x21, 'page up': 0x21, 'pagedown': 0x22, 'page down': 0x22,
    'up': 0x26, 'down': 0x28, 'left': 0x25, 'right': 0x27,
    'pause': 0x13, 'printscreen': 0x2C, 'print screen': 0x2C,
    'capslock': 0x14, 'caps lock': 0x14, 'scrolllock': 0x91, 'scroll lock': 0x91,
    '`': 0xC0, '-': 0xBD, '=': 0xBB, '[': 0xDB, ']': 0xDD, ';': 0xBA, "'": 0xDE,
    ',': 0xBC, '.': 0xBE, '/': 0xBF, '\\': 0xDC,
}


class HotkeyError(Exception):
    """Raised when the hotkey combination cannot be parsed or registered."""


def _key_code(name: str) -> int | None:
    if name in KEY_NAMES:
        return KEY_NAMES[name]
    if len(name) == 1 and name.isascii() and name.isalnum():
        return ord(name.upper())
    if name.startswith('f') and name[1:].isdigit() and 1 <= int(name[1:]) <= 24:
        return 0x70 + int(name[1:]) - 1
    return None


def parse_combo(combo: str) -> tuple[int, int]:
    """'ctrl+space' -> (MOD_CONTROL, VK_SPACE). Exactly one non-modifier key."""
    parts = [part.strip().lower() for part in combo.split('+')]
    if not combo.strip() or any(not part for part in parts):
        raise HotkeyError(ERROR_HOTKEY.format(hotkey=combo, reason=HOTKEY_REASON_FORMAT))
    modifiers = 0
    keys: list[int] = []
    for part in parts:
        if part in MODIFIER_NAMES:
            modifiers |= MODIFIER_NAMES[part]
            continue
        code = _key_code(part)
        if code is None:
            reason = HOTKEY_REASON_UNKNOWN_KEY.format(key=part)
            raise HotkeyError(ERROR_HOTKEY.format(hotkey=combo, reason=reason))
        keys.append(code)
    if len(keys) != 1:
        raise HotkeyError(ERROR_HOTKEY.format(hotkey=combo, reason=HOTKEY_REASON_FORMAT))
    return modifiers, keys[0]


def _win32():
    user32 = ctypes.WinDLL('user32', use_last_error=True)
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
    user32.RegisterHotKey.restype = wintypes.BOOL
    user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.UnregisterHotKey.restype = wintypes.BOOL
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    user32.GetMessageW.restype = wintypes.BOOL
    user32.PeekMessageW.argtypes = [
        ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT,
    ]
    user32.PeekMessageW.restype = wintypes.BOOL
    user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostThreadMessageW.restype = wintypes.BOOL
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    return user32, kernel32


class HotkeyListener:
    """Owns the hotkeys for as long as it runs."""

    def __init__(
        self,
        combo: str,
        on_toggle: Callable[[], None],
        on_cancel: Callable[[], None],
    ) -> None:
        self._combo = combo
        self._modifiers, self._vk = parse_combo(combo)
        self._actions: dict[str, Callable[[], None]] = {TOGGLE: on_toggle, CANCEL: on_cancel}
        self._ids = {MAIN_ID: TOGGLE, **{hid: action for hid, _, _, action in RECORDING_KEYS}}
        self._armed: list[int] = []
        self._thread: threading.Thread | None = None
        self._thread_id = 0
        self._ready = threading.Event()
        self._error: str | None = None
        self._user32 = None

    # -- lifecycle -------------------------------------------------------

    def start(self) -> None:
        self._user32, _ = _win32()
        self._thread = threading.Thread(target=self._run, daemon=True, name='hotkey')
        self._thread.start()
        if not self._ready.wait(START_TIMEOUT_SECONDS):
            raise HotkeyError(ERROR_HOTKEY.format(hotkey=self._combo, reason=HOTKEY_REASON_NO_THREAD))
        if self._error:
            raise HotkeyError(self._error)
        logger.info('hotkey: %s registered (RegisterHotKey), enter/esc only while recording', self._combo)

    def stop(self) -> None:
        self._post(WM_QUIT)
        if self._thread is not None:
            self._thread.join(STOP_TIMEOUT_SECONDS)
        self._thread_id = 0  # a second stop() must not post to a dead thread

    def set_recording(self, recording: bool) -> None:
        """Take Enter/Esc while recording, give them back after. Any thread."""
        self._post(WM_ARM if recording else WM_DISARM)

    # -- the hotkey thread -----------------------------------------------

    def action_for(self, message: int, wparam: int) -> str | None:
        """What a message from the queue means: TOGGLE, CANCEL or None."""
        if message != WM_HOTKEY:
            return None
        hotkey_id = int(wparam)
        if hotkey_id != MAIN_ID and hotkey_id not in self._armed:
            return None
        return self._ids.get(hotkey_id)

    def _post(self, message: int) -> None:
        if not self._thread_id or self._user32 is None:
            return
        if not self._user32.PostThreadMessageW(self._thread_id, message, 0, 0):
            logger.error('hotkey: could not post message %#x (error %d)', message, ctypes.get_last_error())

    def _run(self) -> None:
        user32, kernel32 = _win32()
        msg = wintypes.MSG()
        # Create the thread's message queue before anyone posts to it.
        user32.PeekMessageW(ctypes.byref(msg), None, WM_USER, WM_USER, PM_NOREMOVE)
        if not user32.RegisterHotKey(None, MAIN_ID, self._modifiers | MOD_NOREPEAT, self._vk):
            reason = HOTKEY_REASON_BUSY.format(code=ctypes.get_last_error())
            self._error = ERROR_HOTKEY.format(hotkey=self._combo, reason=reason)
            self._ready.set()
            return
        self._thread_id = kernel32.GetCurrentThreadId()
        self._ready.set()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                self._handle(user32, msg.message, msg.wParam)
        finally:
            self._disarm(user32)
            user32.UnregisterHotKey(None, MAIN_ID)
            logger.info('hotkey: unregistered')

    def _handle(self, user32, message: int, wparam: int) -> None:
        if message == WM_ARM:
            self._arm(user32)
            return
        if message == WM_DISARM:
            self._disarm(user32)
            return
        action = self.action_for(message, wparam)
        if action is None:
            return
        try:
            self._actions[action]()
        except Exception:  # noqa: BLE001 - the hotkey thread must outlive a bad callback
            logger.exception('hotkey: %s callback failed', action)

    def _arm(self, user32) -> None:
        for hotkey_id, modifiers, vk, _ in RECORDING_KEYS:
            if hotkey_id in self._armed:
                continue
            if user32.RegisterHotKey(None, hotkey_id, modifiers | MOD_NOREPEAT, vk):
                self._armed.append(hotkey_id)
            else:
                logger.warning('hotkey: could not take key %#x+%#x (error %d)', modifiers, vk, ctypes.get_last_error())

    def _disarm(self, user32) -> None:
        for hotkey_id in self._armed:
            user32.UnregisterHotKey(None, hotkey_id)
        self._armed = []
