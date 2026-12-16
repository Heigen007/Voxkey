# Notes for coding agents

Read this before changing anything. It is the short version of the decisions
that are easy to undo by accident.

## What this is

A Windows tray app: a global hotkey records the microphone, a hosted
speech-to-text API transcribes it, and the text is pasted into whatever input
had focus. Python 3.10+, packaged into one executable with PyInstaller.

## Setup

```powershell
py -3 -m venv .venv
.venv\Scripts\python.exe -m pip install -e ".[dev]"
.venv\Scripts\python.exe -m pytest -q
```

Run without packaging: `.venv\Scripts\pythonw.exe -m voxkey`
Build: `powershell -ExecutionPolicy Bypass -File build.ps1`

## Never do these

- **Never commit an API key, and never put one in a file.** The user enters it
  in the settings window; it is stored encrypted under `%APPDATA%\Voxkey`. If
  you need a key for a manual test, use the `VOXKEY_API_KEY` environment
  variable. Do not ask the user to paste a key into the chat.
- **Never commit a built binary.** Releases are produced by CI from a tag so
  the artifact can be traced to a commit. A hand-uploaded executable destroys
  the only guarantee this project offers.
- **Never take Enter or Esc outside a recording.** `app.py` calls
  `set_recording(True)` when a recording starts and `set_recording(False)` on
  every way out of it (stop, too short, error, cancel). Miss one and you have
  a program that eats Enter system-wide.
- **Never bring back a low-level keyboard hook** (the `keyboard` package,
  `SetWindowsHookEx(WH_KEYBOARD_LL)`), not even to read a key state. With one,
  Windows waits for our Python code before every keystroke in the system;
  after a wake from sleep the callback overruns `LowLevelHooksTimeout`,
  Windows silently drops the hook, and the user's keyboard lags meanwhile.
  `hotkey.py` uses `RegisterHotKey`; `inserter.py` uses `GetAsyncKeyState` and
  `keybd_event`.
- **Never paste without confirming focus.** `inserter.insert_text` returns
  `CLIPBOARD_ONLY` when the original window cannot be brought back. Do not
  "improve" it into pasting anyway.
- **Never put user-visible text outside `strings.py`.** Translations depend on
  it being one file.

## Things that look wrong but are deliberate

- **`overlay.py` scales every coordinate by hand.** The process is made
  DPI-aware on purpose; without the manual scaling Windows bitmap-stretches
  the bar and the text blurs on any display above 100%.
- **`WS_EX_NOACTIVATE` on the overlay.** This is the single most important
  line in the project. The bar must never take focus.
- **`whisper-1` is the OpenAI default, not `gpt-4o-transcribe`.** The latter
  is a language model and can end a transcript early at a long pause,
  silently losing the rest of a dictation.
- **`cleanup()` swallows every exception and returns the original text.**
  Losing a dictation to a clean-up failure is far worse than filler words.
- **PowerShell scripts are ASCII-only.** Windows PowerShell 5.1 reads a `.ps1`
  without a BOM as ANSI, and non-ASCII characters break the parser, not just
  the output.
- **`_tick` reschedules itself from a `finally`, and `report_callback_exception`
  is wired to the logger.** This is the most important reliability line in
  `app.py`. Tk stops calling `after()` the moment a callback raises, which
  kills the event loop permanently — hotkeys keep firing, the tray icon stays,
  key presses pile up in a queue nobody reads. It looks exactly like "the
  hotkey stopped working" and leaves no trace, because Tk reports callback
  errors to a stderr a windowed build does not have. Never move the
  reschedule out of `finally`.
- **All `RegisterHotKey` calls happen on one thread, and Enter/Esc are
  switched by posting it a message.** Windows ties a hotkey to the thread that
  registered it: a hotkey registered from the Tk thread would never reach the
  hotkey thread's message loop, and unregistering from another thread fails.

## Layout

| File | Responsibility |
|---|---|
| `app.py` | State machine (idle → recording → transcribing), event queue, threads |
| `hotkey.py` | Global hotkeys via `RegisterHotKey`; Enter/Esc only while recording |
| `recorder.py` | Microphone → 16 kHz mono WAV in memory, plus capture diagnostics |
| `transcriber.py` | The only network calls in the project |
| `providers.py` | Provider registry; add a service by adding a row |
| `inserter.py` | Focus restoration, clipboard, Ctrl+V |
| `overlay.py` | The recording bar: DPI, drawing, never taking focus |
| `settings_window.py` | First-run setup and settings, including the self-test |
| `config.py` | Settings in `%APPDATA%\Voxkey\config.json` |
| `keystore.py` | DPAPI encryption for the API key |
| `tray.py` | Tray icon and menu |
| `strings.py` | Every user-visible string |

Threads: the main thread owns all UI (Tk); the hotkey loop and the tray run on
their own; each dictation gets a worker for the network call and the paste.
They communicate through one queue, and only the main thread touches the UI.

## Adding a provider

Add a `ProviderInfo` row to `PROVIDERS` in `providers.py`. If the service
speaks the OpenAI audio API, that is the entire change — `transcriber.py`
needs nothing. Add a case to `tests/test_providers.py`.
