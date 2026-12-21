# Changelog

All notable changes to `hang-glider` will be documented in this file.

## [1.0.1] - 2026-12-20

### Added
- Automatic checker for Skydive's `"Paused · ... [ Continue ]"` notice pill (`auto_continue_trial_pill`, default `true`): if a new `Skydive task` notice pill appears after `Ctrl + D`, `hang-glider` verifies the target point belongs to `Skydive.exe` (`WindowFromPoint`), clicks **Continue**, restores the mouse cursor, and waits briefly before starting the silence timer. Configurable via `config.json` and the **Open Config** Settings GUI.

### Changed
- Embedded `--uac-admin` in `build.bat` so `hang-glider.exe` always requests official Windows Administrator elevation (UAC) on startup, ensuring Windows UIPI allows `Ctrl + D`, **Continue** clicks, and clean `WM_CLOSE` to reach elevated `Skydive.exe` automatically.

## [1.0.0] - 2026-12-20

### Added
- 100% local Windows System Tray wake-word and stop-word controller powered by Vosk (`vosk-model-small-en-us-0.15`) with restricted single-phrase grammars, phonetic decoys, finalized-result gating, and confidence filtering.
- Strict closed allowlists for `ALLOWED_WAKE_WORDS`, `ALLOWED_STOP_WORDS`, `ALLOWED_STOP_MODES`, and `ALLOWED_LAUNCH_MODES` with automatic warning logs and default fallbacks.
- Two-state machine (`IDLE` / `LISTENING_COMMAND`, plus `PAUSED`) with direct `Skydive.exe` MSIX launch (`shell:AppsFolder\OpenAI.Codex_2p2nqsd0c76g0!Skydive`), foreground-verified voice toggle (`Ctrl + D` default with `1000` ms delay), and clean `WM_CLOSE` (plus `Skydive.exe`-only fallback) so `ChatGPT.exe` is never touched.
- Three stop modes (`both` default, `keyword`, and `auto_silence`) with in-memory RMS voice activity detection, start-tone guard, speech-onset debounce, `7.0` s default grace/silence timeout (configurable up to `300.0` s), and post-stop cooldown.
- **Voice Shortcut** tray radio submenu (`Ctrl + D`, `Ctrl + Shift + Space`, `None (Open Only)`).
- Native `tkinter`/`ttk` **Hang Glider Settings** GUI on **Open Config** (with strict validation, live hot-reload, device picker, and an **Edit JSON...** button for raw `config.json` editing).
- Automatic Windows UIPI/integrity-level detection with tray notification and official UAC **Restart as Administrator** option (`ShellExecuteW` `runas`) so shortcuts reach elevated `Skydive.exe`.
- Automatic first-run Vosk model downloader with background Windows tray notifications and CLI progress bar.
- Live hot-reload of `config.json` edits and System Tray menus without restarting.
- Graceful microphone disconnect recovery with PortAudio reinitialization and rotating `app.log`.
- Windows Startup folder toggle (`Start with Windows`) and elevation-aware single-instance mutex guard.
- Interactive `test_mic.py` RMS calibration and live keyword testing script.
- 34 pure-stdlib unit tests (`tests/test_hang_glider.py`) for headless CI.
- PyInstaller `--onefile --noconsole` build script (`build.bat`) with optional `--install` flag, custom delta-wing icon, and GitHub Actions CI/Release workflows.
