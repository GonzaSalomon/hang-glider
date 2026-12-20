# hang-glider

A lightweight, **100% local** Windows System Tray wake-word and hotkey helper built to work with the ChatGPT desktop app's **Skydive** feature on Windows 10/11.

Say a wake word locally to activate Skydive (`Ctrl + Shift + Space`), and stop Skydive cleanly (`Esc` twice, 150 ms apart) via a **stop keyword**, **automatic silence detection**, or **both**—so an idle live microphone never burns through your usage limits.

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
5. Make sure the ChatGPT desktop app is open with Skydive enabled (default Windows shortcut: `Ctrl + Shift + Space`, configurable in ChatGPT under *Settings → Integrations → Skydive*).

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
  ┌──────────────┐   wake_word detected        ┌──────────────────────┐
  │     IDLE     │ ──────────────────────────► │  LISTENING_COMMAND   │
  │ (Green icon) │  + Ctrl+Shift+Space         │     (Blue icon)      │
  │              │  + Start tone (winsound)    │                      │
  │   cooldown   │ ◄────────────────────────── │ • stop_word match    │
  │   enforced   │  + Esc x2 (150 ms apart)    │ • OR auto_silence    │
  └──────────────┘  + Stop tone (winsound)     └──────────────────────┘
```

1. **`IDLE` (Green tray icon):**
   - Listens exclusively for the active `wake_word` using Vosk with restricted grammar `["<wake_word>", "[unk]"]`.
   - Enforces `cooldown_seconds` (default `3.0` s) after returning from `LISTENING_COMMAND` to prevent immediate re-triggers.
   - Upon detection, sends `Ctrl + Shift + Space`, plays a brief start tone, resets recognizers, and transitions to `LISTENING_COMMAND`.

2. **`LISTENING_COMMAND` (Blue tray icon):**
   - **Keyword stop** (`stop_mode`: `"keyword"` or `"both"`): Runs a dedicated stop-word Vosk recognizer (`["<stop_word>", "[unk]"]`). Saying the active `stop_word` immediately sends double `Esc`, plays a stop tone, and returns to `IDLE`.
   - **Auto-silence stop** (`stop_mode`: `"auto_silence"` or `"both"`):
     - Ignores a 300 ms tone-guard window so speaker bleed from the start beep cannot fake speech onset.
     - Waits up to `initial_grace_seconds` (default `4.0` s) for speech onset (with 150 ms debounce against transient clicks). If no speech occurs during the grace period, automatically stops to guard against accidental triggers.
     - Once speech is detected and followed by continuous silence for `silence_timeout_seconds`, sends double `Esc`, plays the stop tone, and returns to `IDLE`.

3. **`PAUSED` (Gray tray icon):**
   - Suspends listening and closes the microphone stream completely until resumed.

*(An Amber icon briefly appears while downloading the Vosk model on first launch or reconnecting after a microphone disconnect.)*

---

## Choosing the Right Stop Mode (`keyword` vs. `auto_silence` vs. `both`)

In ChatGPT Skydive on Windows, pressing **`Esc` twice within 1 second immediately halts the active Skydive task or voice session**. Keep this in mind when choosing your mode:

- **`"keyword"` *(default — recommended for active Skydive tasks)***: Lets Skydive work silently on your screen for as long as needed without interruption. When your task is complete, say your stop word (e.g., `"stop sky"` or `"stop listening"`) to end the session hands-free.
- **`"auto_silence"` / `"both"`**: Ideal if you want automatic shutoff after finishing a short spoken request, **or** if you raise `silence_timeout_seconds` (supported up to `120.0` s, e.g., `15.0`–`30.0` s) as an idle safety timeout. Be aware that a very short timeout (like `2.5` s) may trigger double `Esc` while Skydive is still executing a multi-step task, especially if you use headphones.

> **Windows Text-Box Caveat:** Per ChatGPT Skydive's Windows shortcut behavior, double `Esc` stops Skydive when focus is **outside** the Skydive text input box (if your cursor is inside the text field, `Esc` may clear your draft text first). You can customize both `activate_shortcut` and `stop_shortcut` in `config.json`.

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
  - `"keyword"` *(default)* — `Keyword Only`
  - `"auto_silence"` — `Auto Silence`
  - `"both"` — `Both`

---

## System Tray Menu

Right-click the **Hang Glider** tray icon:

- **Status** — Live indicator (`Listening (Idle)`, `Command Active`, `Paused`, `Downloading Model...`, `Reconnecting Mic...`).
- **Pause Listening / Resume Listening** — Suspends or resumes microphone capture (double-clicking the tray icon also toggles).
- **Wake Word** — Radio submenu with all 6 allowed wake words (hot-reloads Vosk grammar live).
- **Stop Word** — Radio submenu with all 4 allowed stop words (hot-reloads live).
- **Stop Mode** — Radio submenu (`Keyword Only`, `Auto Silence`, `Both`).
- **Open Config** — Opens `config.json` in your default editor; saved edits are automatically validated and hot-reloaded within ~1.5 seconds without restarting.
- **Start with Windows** — Toggles `hang-glider.lnk` in `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup`.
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
  "stop_mode": "keyword",
  "activate_shortcut": ["ctrl", "shift", "space"],
  "stop_shortcut": {
    "key": "esc",
    "presses": 2,
    "interval_ms": 150
  },
  "initial_grace_seconds": 4.0,
  "silence_timeout_seconds": 2.5,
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
| `stop_mode` | `"keyword"` | `"keyword"`, `"auto_silence"`, `"both"` | How Skydive is stopped; invalid values warn and fall back to `"keyword"`. |
| `activate_shortcut` | `["ctrl", "shift", "space"]` | Key list or `"ctrl+shift+space"` | Global shortcut sent on wake-word detection. |
| `stop_shortcut` | `{"key": "esc", "presses": 2, "interval_ms": 150}` | `presses`: `1`–`5`, `interval_ms`: `10`–`5000` | Global key sequence sent to stop Skydive. |
| `initial_grace_seconds` | `4.0` | `0.5`–`60.0` | Grace window before auto-stopping an accidental wake with no speech. |
| `silence_timeout_seconds` | `2.5` | `0.3`–`120.0` | Continuous post-speech silence required before auto-stopping (`auto_silence`/`both`). |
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
- **Shortcut does not reach an elevated window:** Windows UIPI blocks standard processes from injecting keystrokes into Administrator windows. Run both ChatGPT and `hang-glider` as a standard user.
- **Diagnostics:** Check `app.log` next to `hang-glider.exe` (or in the repository root) for config validation warnings, microphone selection, state transitions, and reconnect logs.

---

## License

Released under the [MIT License](LICENSE).
