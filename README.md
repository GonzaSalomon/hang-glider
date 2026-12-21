# hang-glider

A lightweight, **100% local** Windows System Tray wake-word and hotkey helper built to work with the ChatGPT desktop app's **Skydive** feature on Windows 10/11.

Say a wake word locally to open **Skydive** directly (`Skydive.exe`) and toggle voice mode (`Ctrl + D` or `Ctrl + Shift + Space`), and close `Skydive.exe` cleanly (`WM_CLOSE` with a `Skydive.exe`-only fallback) via a **stop keyword**, **automatic silence detection** (default `7.0` s), or **both**—so an idle Skydive window never burns through your usage limits.

> **Disclaimer:** `hang-glider` is an independent, unofficial open-source project and is **not affiliated with, endorsed by, or sponsored by OpenAI**. It never connects to OpenAI APIs or servers, never reads or modifies the ChatGPT application, and only sends standard user-facing Windows keyboard shortcuts. Inspired by [`casperamy/hey-skydive`](https://github.com/casperamy/hey-skydive) (macOS) and built from scratch for Windows.

---

## Privacy First

- **Zero audio storage:** Microphone audio is captured strictly in RAM (`int16` PCM frames) and discarded immediately after frame evaluation. Nothing is ever saved to disk.
- **Zero cloud speech APIs:** Voice detection runs 100% locally via [Vosk](https://alphacephei.com/vosk/) (`vosk-model-small-en-us-0.15`) using a restricted single-phrase grammar (`["<active_word>", "[unk]"]`) for low CPU usage and minimal false positives.
- **One-time model download only:** Network access is only used on first launch if `models/vosk-model-small-en-us-0.15` (~40 MB) is not yet present locally.

---

## Quick Start (Windows)

### Option 1: Download Pre-Built Executable (Recommended — No Python Needed)

1. Download the latest `hang-glider-vX.Y.Z-windows-x64.zip` from [GitHub Releases](https://github.com/GonzaSalomon/hang-glider/releases).
2. *(Optional)* Verify integrity against `SHA256SUMS.txt`:
   ```powershell
   Get-FileHash .\hang-glider-v1.0.0-windows-x64.zip -Algorithm SHA256
   ```
3. Extract the zip to a permanent folder (e.g., `C:\Tools\hang-glider\`) and double-click `hang-glider.exe`.
4. On first run, `hang-glider.exe` automatically downloads the ~40 MB local Vosk English model into `models/` and shows a Windows tray notification when ready.
5. Make sure the ChatGPT desktop app is installed with Skydive enabled. Because Windows runs `Skydive.exe` with elevated integrity (`High Integrity / UIAccess`), `hang-glider.exe` embeds a `--uac-admin` manifest and automatically requests Windows Administrator elevation (UAC) on startup so `Ctrl + D`, automatic **`Continue`** pill confirmation, and clean `WM_CLOSE` reach `Skydive.exe` out of the box.

> **Windows SmartScreen Note:** Because `hang-glider.exe` is an open-source PyInstaller build without a paid EV code-signing certificate, Windows Defender SmartScreen may display *"Windows protected your PC"* on first launch. You can verify the `SHA256SUMS.txt` checksum, inspect the source code, or build locally from source with `build.bat --install`.

### Option 2: Build & Install from Source (Developer Flow)

Requires **Windows 10/11** and **Python 3.10+** (64-bit).

```powershell
git clone https://github.com/GonzaSalomon/hang-glider.git
cd hang-glider
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt

# Optional: calibrate your microphone & test wake/stop words first
python test_mic.py

# Build hang-glider.exe, install to %LOCALAPPDATA%\Programs\hang-glider, and add a Start Menu shortcut
.\build.bat --install
```

*(Run `.\build.bat` without `--install` if you only want a portable `dist\hang-glider.exe`, or run `python -m src.main` to develop directly from source.)*

---

## Architecture & State Machine

`hang-glider` runs a clean two-state machine (`IDLE` and `LISTENING_COMMAND`) plus a `PAUSED` operational state:

```text
  ┌──────────────┐   wake_word detected         ┌──────────────────────┐
  │     IDLE     │ ───────────────────────────► │  LISTENING_COMMAND   │
  │ (Green icon) │  + Open Skydive.exe          │     (Blue icon)      │
  │              │  + Focus & Ctrl+D (voice)    │                      │
  │   cooldown   │ ◄─────────────────────────── │ • stop_word match    │
  │   enforced   │  + Close Skydive.exe         │ • OR 7 s silence     │
  └──────────────┘  + Stop tone (winsound)      │ • OR manual close    │
                                                └──────────────────────┘
```

1. **`IDLE` (Green tray icon):**
   - Listens exclusively for the active `wake_word` using Vosk with a restricted grammar containing phonetic decoys and `[unk]`.
   - Enforces `cooldown_seconds` (default `3.0` s) after returning from `LISTENING_COMMAND` to prevent immediate re-triggers.
   - **Direct Launch (default `launch_mode: "executable"`):** Opens Skydive directly via Windows' official MSIX entry (`shell:AppsFolder\OpenAI.Codex_2p2nqsd0c76g0!Skydive`) without pressing `Ctrl + Shift + Space`—avoiding keyboard-layout toggling and shortcut conflicts with other apps. (Skips launching if `Skydive.exe` is already running.)
   - Focuses `Skydive.exe`, verifies the foreground window belongs to `Skydive.exe` (or `ChatGPT.exe`), and only then sends `voice_toggle_shortcut` (`Ctrl + D`) to start voice listening. Plays a brief start tone and transitions to `LISTENING_COMMAND`.

2. **`LISTENING_COMMAND` (Blue tray icon):**
   - **Auto-sync on manual close:** If you manually close `Skydive.exe`, `hang-glider` detects it exited and returns to green `IDLE` automatically without sending stray shortcuts.
   - **Keyword close** (`stop_mode`: `"keyword"` or `"both"`): Saying the active `stop_word` immediately closes `Skydive.exe` completely (`WM_CLOSE` first, then strict `Skydive.exe`-only process termination fallback—never touching `ChatGPT.exe`), plays a stop tone, and returns to `IDLE`.
   - **Auto-silence close** (`stop_mode`: `"auto_silence"` or `"both"`):
     - Ignores a 300 ms tone-guard window so speaker bleed from the start beep cannot fake speech onset.
     - Waits up to `initial_grace_seconds` (default **`7.0` s**, configurable up to `300.0` s) for speech onset; if no speech occurs, closes `Skydive.exe` automatically.
     - Once speech is detected and followed by continuous silence for `silence_timeout_seconds` (default **`7.0` s**, configurable up to `300.0` s), closes `Skydive.exe` completely, plays the stop tone, and returns to `IDLE`.

3. **`PAUSED` (Gray tray icon):**
   - Suspends listening and closes the microphone stream completely until resumed.

*(An Amber icon briefly appears while downloading the Vosk model on first launch or reconnecting after a microphone disconnect.)*

---

## Choosing the Right Stop Mode (`both` vs. `keyword` vs. `auto_silence`)

Because leaving Skydive open continues to consume usage even when idle, `hang-glider` **closes `Skydive.exe` completely** (graceful `WM_CLOSE` first, falling back to `Ctrl + Shift + Space`) instead of only muting voice:

- **`"both"` *(default)***: Automatically closes `Skydive.exe` after **`7.0` s** of silence (or grace period without speech), OR earlier whenever you say your stop word (e.g., `"stop sky"` or `"stop listening"`).
- **`"keyword"`**: Keeps `Skydive.exe` open until you explicitly say your stop word—useful if you want Skydive to work silently on a long task without closing after 7 seconds.
- **`"auto_silence"`**: Closes `Skydive.exe` solely via the configurable silence timeout (`0.3`–`300.0` s).

> **Windows Note:** You can raise or lower `silence_timeout_seconds`, `initial_grace_seconds`, and other options in the native **Hang Glider Settings** window (right-click the tray icon → **Open Config**). Changes apply immediately without restarting; manual edits to `config.json` (via the **Edit JSON...** button) also hot-reload within ~1.5 s.

---

## Allowed Words & Stop Modes (Closed Lists)

Arbitrary custom words are strictly blocked to guarantee fast, accurate local grammar matching. If `config.json` contains a value outside these closed lists, `hang-glider` logs a `WARNING` to `app.log` and automatically falls back to the default value.

- **Allowed Wake Words (`ALLOWED_WAKE_WORDS`):**
  1. `"skydive"` *(default)*
  2. `"hey sky"`
  3. `"hey skydive"`
  4. `"computer"`
  5. `"assistant"`
  6. `"jarvis"`

- **Allowed Stop Words (`ALLOWED_STOP_WORDS`):**
  1. `"stop sky"` *(default)*
  2. `"stop skydive"`
  3. `"stop listening"`
  4. `"cancel"`

- **Allowed Stop Modes (`stop_mode`):**
  - `"both"` *(default)* — `Both`
  - `"keyword"` — `Keyword Only`
  - `"auto_silence"` — `Auto Silence`

---

## System Tray Menu

Right-click the **Hang Glider** tray icon:

- **Status** — Live indicator (`Listening (Idle)`, `Command Active`, `Paused`, `Downloading Model...`, `Reconnecting Mic...`).
- **Pause Listening / Resume Listening** — Suspends or resumes microphone capture (double-clicking the tray icon also toggles).
- **Wake Word** — Radio submenu with all 6 allowed wake words (hot-reloads Vosk grammar live).
- **Stop Word** — Radio submenu with all 4 allowed stop words (hot-reloads live).
- **Stop Mode** — Radio submenu (`Keyword Only`, `Auto Silence`, `Both`).
- **Voice Shortcut** — Radio submenu to choose `Ctrl + D` *(default)*, `Ctrl + Shift + Space`, or `None (Open Only)` when switching Skydive to voice mode.
- **Open Config** — Opens the native **Hang Glider Settings** GUI (with an **Edit JSON...** button to edit raw `config.json` directly). Saved changes apply immediately without restarting.
- **Start with Windows** — Toggles `hang-glider.lnk` in `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup`.
- **Restart as Administrator** — Relaunches `hang-glider` elevated via the official Windows UAC prompt so Windows UIPI allows voice shortcuts (`Ctrl + D`) and clean `WM_CLOSE` to reach elevated `Skydive.exe`. Shows `Running as Administrator` when already elevated.
- **Exit** — Cleanly closes the audio stream and exits.

---

## Microphone Calibration (`test_mic.py`)

If you use `"auto_silence"` or `"both"`, calibrate `silence_rms_threshold` to match your microphone and room noise:

```powershell
python test_mic.py
```

Useful flags:
- `python test_mic.py --list` — List all Windows input microphones and their device indices.
- `python test_mic.py --rms-only` — Measure real-time RMS without loading Vosk.
- `python test_mic.py --device 1` — Test a specific microphone device index directly.

Stay quiet for ~5 seconds, speak normally for ~5 seconds, then press `Ctrl+C` to view a suggested `silence_rms_threshold`.

---

## Configuration Reference (`config.json`)

```json
{
  "wake_word": "skydive",
  "stop_word": "stop sky",
  "stop_mode": "both",
  "launch_mode": "executable",
  "skydive_launch_target": "shell:AppsFolder\\OpenAI.Codex_2p2nqsd0c76g0!Skydive",
  "activate_shortcut": ["ctrl", "shift", "space"],
  "voice_toggle_shortcut": ["ctrl", "d"],
  "voice_toggle_delay_ms": 1000,
  "auto_continue_trial_pill": true,
  "target_process_name": "ChatGPT.exe",
  "skydive_process_name": "Skydive.exe",
  "require_target_process": true,
  "close_via_window": true,
  "force_close_on_timeout": true,
  "stop_shortcut": null,
  "initial_grace_seconds": 7.0,
  "silence_timeout_seconds": 7.0,
  "silence_rms_threshold": 350.0,
  "cooldown_seconds": 3.0,
  "max_listen_seconds": 0.0,
  "audio_device": null,
  "sample_rate": 16000,
  "sound_feedback": true
}
```

| Field | Default | Allowed Range / Values | Description |
| --- | --- | --- | --- |
| `wake_word` | `"skydive"` | `ALLOWED_WAKE_WORDS` | Active wake phrase; invalid values warn and fall back to `"skydive"`. |
| `stop_word` | `"stop sky"` | `ALLOWED_STOP_WORDS` | Active stop phrase; invalid values warn and fall back to `"stop sky"`. |
| `stop_mode` | `"both"` | `"keyword"`, `"auto_silence"`, `"both"` | How Skydive is closed; invalid values warn and fall back to `"both"`. |
| `launch_mode` | `"executable"` | `"executable"`, `"shortcut"` | `"executable"` launches Skydive directly via `skydive_launch_target` (zero `Ctrl+Shift+Space` conflicts); `"shortcut"` uses `activate_shortcut`. |
| `skydive_launch_target` | `"shell:AppsFolder\\OpenAI.Codex_2p2nqsd0c76g0!Skydive"` | AppsFolder URI, exe path, or `"auto"` | Official Windows Skydive entry launched in `"executable"` mode. |
| `activate_shortcut` | `["ctrl", "shift", "space"]` | Key list or `"ctrl+shift+space"` | Used only when `launch_mode` is `"shortcut"`. |
| `voice_toggle_shortcut` | `["ctrl", "d"]` | Key list, `"ctrl+d"`, or `null` | Shortcut sent after focusing `Skydive.exe` (or `ChatGPT.exe`) to enter voice mode. Set to `null` or `[]` to disable. |
| `voice_toggle_delay_ms` | `1000` | `0`–`5000` | Delay in ms after Skydive window appears (on cold launch) before focusing and sending `voice_toggle_shortcut`. |
| `auto_continue_trial_pill` | `true` | `true` / `false` | If Skydive's `"Paused · ... [ Continue ]"` notice pill appears after `Ctrl + D`, automatically clicks `Continue` (strictly verified via `WindowFromPoint` inside `Skydive.exe`, restoring the cursor). |
| `target_process_name` | `"ChatGPT.exe"` | Executable name or `null` | Host Windows process allowed for focus/shortcut fallback guards. |
| `skydive_process_name` | `"Skydive.exe"` | Executable name or `null` | Dedicated Skydive process used for window detection, focus, `WM_CLOSE`, process-only fallback close, and external-close auto-sync. |
| `require_target_process` | `true` | `true` / `false` | In `"shortcut"` mode, skips sending shortcuts if `target_process_name` is not running. |
| `close_via_window` | `true` | `true` / `false` | Sends graceful `WM_CLOSE` to `Skydive.exe` first when stopping. |
| `force_close_on_timeout` | `true` | `true` / `false` | If `WM_CLOSE` does not exit `Skydive.exe` in 1.0 s, terminates **only** `Skydive.exe` (never `ChatGPT.exe`) with zero keyboard events. |
| `stop_shortcut` | `null` | Key chord list/string, `null`, or legacy object | Optional keyboard close fallback (disabled by default in `"executable"` mode). |
| `initial_grace_seconds` | `7.0` | `0.5`–`300.0` | Grace window before auto-closing an accidental wake with no speech. |
| `silence_timeout_seconds` | `7.0` | `0.3`–`300.0` | Continuous post-speech silence required before auto-closing `Skydive.exe` (`auto_silence`/`both`). |
| `silence_rms_threshold` | `350.0` | `10.0`–`32767.0` | 16-bit PCM RMS threshold separating speech from room noise. |
| `cooldown_seconds` | `3.0` | `0.0`–`30.0` | Post-stop cooldown before accepting another wake word. |
| `max_listen_seconds` | `0.0` | `0.0`–`600.0` | Optional hard safety cap in `LISTENING_COMMAND` (`0.0` disables). |
| `audio_device` | `null` | `null`, index `int`, or name substring | `null` uses the Windows default input microphone. |
| `sample_rate` | `16000` | `8000`–`48000` | Input audio sample rate in Hz (`16000` recommended for Vosk). |
| `sound_feedback` | `true` | `true` / `false` | Enables brief `winsound` start/stop confirmation tones. |

---

## Repository Structure & Automated Releases

```text
hang-glider/
├── .github/workflows/
│   ├── ci.yml               # Runs unittest matrix (Python 3.10–3.12) + build check on Windows
│   └── release.yml          # Builds hang-glider.exe, zip, and SHA256SUMS.txt on v* tags
├── src/
│   ├── main.py              # Entry point, single-instance mutex, hot-reload & lifecycle
│   ├── constants.py         # Closed allowlists and default timings
│   ├── paths.py             # Portable path resolution (dev vs. frozen .exe)
│   ├── logging_setup.py     # Rotating app.log configuration
│   ├── config.py            # Strict allowlist validation, atomic writes, file watcher
│   ├── model_downloader.py  # First-run Vosk model auto-downloader (tray + CLI)
│   ├── recognizer.py        # Thread-safe Vosk restricted-grammar wrapper
│   ├── vad.py               # Stdlib in-memory RMS & silence detector
│   ├── audio_engine.py      # sounddevice capture, reconnect loop, and state machine
│   ├── actions.py           # pynput shortcuts & winsound tones
│   ├── win_guard.py         # Win32 process, UIPI/elevation, & foreground-window safety guards
│   ├── settings_ui.py       # Native tkinter/ttk Settings GUI (lazy-imported)
│   ├── startup.py           # Windows Startup folder (.lnk) toggle
│   └── tray.py              # pystray System Tray menu & dynamic Pillow icons
├── tests/                   # Automated unittest suite
├── test_mic.py              # Interactive mic calibration & live keyword tester
├── config.json              # Default runtime configuration
├── requirements.txt         # Runtime and PyInstaller dependencies
├── build.bat                # Build standalone .exe (or `build.bat --install`)
├── CHANGELOG.md
├── LICENSE                  # MIT License
└── README.md
```

### Development Tests & Publishing a Release

```powershell
# Run unit tests locally
python -m unittest discover -s tests -v

# Pre-download the Vosk model manually (optional)
python -m src.model_downloader

# Tag and push to trigger an automatic GitHub Release with hang-glider.exe + SHA256SUMS.txt
git tag v1.0.0
git push origin v1.0.0
```

---

## Troubleshooting

- **Microphone unplugged or Bluetooth headset switched:** `hang-glider` catches stream disconnects/stalls, logs a warning to `app.log`, switches the tray icon to amber while reinitializing PortAudio every 2 seconds, and resumes automatically when an input device is available.
- **Shortcut does not reach Skydive (`Windows UIPI is blocking ...` in `app.log`):** On Windows 11, `Skydive.exe` runs with elevated integrity (`High Integrity / UIAccess`), so Windows UIPI silently drops `SendInput` from standard (Medium-IL) apps. Right-click the **Hang Glider** tray icon → **Restart as Administrator** (or click **Restart as Admin** inside **Open Config**) and accept the Windows UAC prompt.
- **Skydive opens in typing mode showing `"Paused · ... left [ Continue ]"`:** That prompt comes from OpenAI's Skydive free-trial pause notice. Click **Continue** once so Skydive resumes voice activation.
- **Diagnostics:** Check `app.log` next to `hang-glider.exe` (or in the repository root) for config validation warnings, microphone selection, state transitions, and reconnect logs.

---

## License

Released under the [MIT License](LICENSE).
