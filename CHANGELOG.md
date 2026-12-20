# Changelog

All notable changes to `hang-glider` will be documented in this file.

## [1.0.0] - 2026-12-19

### Added
- 100% local Windows System Tray wake-word and stop-word controller powered by Vosk (`vosk-model-small-en-us-0.15`) with restricted single-phrase grammars.
- Strict closed allowlists for `ALLOWED_WAKE_WORDS`, `ALLOWED_STOP_WORDS`, and `ALLOWED_STOP_MODES` with automatic warning logs and default fallbacks.
- Two-state machine (`IDLE` / `LISTENING_COMMAND`, plus `PAUSED`) with configurable activation shortcut (`Ctrl+Shift+Space`), stop shortcut (double `Esc`, 150 ms interval), and post-stop cooldown.
- Three stop modes (`keyword` default, `auto_silence`, and `both`) with in-memory RMS voice activity detection, start-tone guard, speech-onset debounce, grace-period auto-stop, and configurable silence timeout up to 120 seconds.
- Automatic first-run Vosk model downloader with background Windows tray notifications and CLI progress bar.
- Live hot-reload of `config.json` edits and System Tray radio submenus without restarting.
- Graceful microphone disconnect recovery with PortAudio reinitialization and rotating `app.log`.
- Windows Startup folder toggle (`Start with Windows`) and single-instance mutex guard.
- Interactive `test_mic.py` RMS calibration and live keyword testing script.
- PyInstaller `--onefile --noconsole` build script (`build.bat`) with optional `--install` flag and GitHub Actions CI/Release workflows.
