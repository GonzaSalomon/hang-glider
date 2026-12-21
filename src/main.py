"""Application entry point for hang-glider."""

from __future__ import annotations

import ctypes
import logging
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

# Allow running directly as `python src/main.py` in addition to `python -m src.main`
if __package__ in (None, ""):
    _repo_root = str(Path(__file__).resolve().parent.parent)
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)

from src.actions import ActionDispatcher
from src.audio_engine import AudioEngine, EngineState
from src.config import AppConfig, ConfigManager
from src.constants import APP_DISPLAY_NAME, SINGLE_INSTANCE_MUTEX, VOSK_MODEL_NAME
from src.logging_setup import setup_logging
from src.model_downloader import (
    DownloadCancelledError,
    ModelDownloadError,
    ensure_model,
    is_model_ready,
)
from src.paths import get_vosk_model_dir
from src.recognizer import KeywordRecognizer
from src.settings_ui import SettingsWindowController
from src.tray import TrayController, open_config_file
from src.win_guard import is_process_elevated, relaunch_as_admin

logger = logging.getLogger("hang_glider.main")


class SingleInstanceLock:
    """Windows named mutex preventing multiple concurrent hang-glider tray instances."""

    def __init__(self, name: str = SINGLE_INSTANCE_MUTEX) -> None:
        self._name = name
        self._handle: Any = None

    def acquire(self, retry_timeout: float = 0.0) -> bool:
        if sys.platform != "win32":
            return True
        import ctypes.wintypes as wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        deadline = time.monotonic() + max(0.0, retry_timeout)
        while True:
            ctypes.set_last_error(0)
            handle = kernel32.CreateMutexW(None, False, self._name)
            err = ctypes.get_last_error()
            already_running = (handle and err == 183) or (not handle and err == 5)
            if not already_running:
                if handle:
                    self._handle = handle
                return True
            if handle:
                kernel32.CloseHandle(handle)
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.15)

    def release(self) -> None:
        if self._handle and sys.platform == "win32":
            try:
                ctypes.windll.kernel32.CloseHandle(self._handle)  # type: ignore[attr-defined]
            except Exception:
                pass
            self._handle = None


class HangGliderApp:
    """Coordinates configuration, first-run model download, audio engine, and tray UI."""

    def __init__(self) -> None:
        self._shutdown_event = threading.Event()
        self._engine_lock = threading.Lock()
        self._engine: AudioEngine | None = None
        self._config_manager = ConfigManager()
        self._settings_ui = SettingsWindowController(
            config_manager=self._config_manager,
            on_open_raw_json=lambda: open_config_file(self._config_manager.path),
            on_saved=self._refresh_tray,
            on_restart_as_admin=self._handle_restart_as_admin,
        )
        self._tray = TrayController(
            config_manager=self._config_manager,
            on_toggle_pause=self._handle_toggle_pause,
            on_exit=self.shutdown,
            on_restart_as_admin=self._handle_restart_as_admin,
            on_open_settings=self._settings_ui.open,
        )

    def _refresh_tray(self) -> None:
        self._tray.refresh()

    def _handle_restart_as_admin(self) -> None:
        if relaunch_as_admin("--restarting"):
            logger.info("Elevated instance launched; exiting current instance.")
            self.stop()
        else:
            logger.info("Administrator restart cancelled or failed.")

    def _handle_uipi_blocked(self, proc_name: str) -> None:
        self._tray.notify(
            f"{proc_name} runs elevated. Right-click Hang Glider -> 'Restart as Administrator' so the microphone shortcut works.",
            title=APP_DISPLAY_NAME,
        )

    def _handle_toggle_pause(self) -> None:
        with self._engine_lock:
            engine = self._engine
        if engine is not None:
            engine.toggle_pause()

    def _on_config_changed(self, new_config: AppConfig) -> None:
        with self._engine_lock:
            engine = self._engine
        if engine is not None:
            engine.apply_config(new_config)
        self._tray.refresh()

    def _bootstrap_worker(self, tray_icon: Any) -> None:
        """Runs in a background thread after the System Tray icon becomes visible."""
        tray_icon.visible = True
        cfg = self._config_manager.get()
        model_dir = get_vosk_model_dir()
        downloaded_now = False

        if not is_model_ready(model_dir):
            downloaded_now = True
            self._tray.set_state(
                EngineState.LOADING, detail="Downloading speech model..."
            )
            self._tray.notify(
                f"Downloading {VOSK_MODEL_NAME} (~40 MB) for 100% local voice recognition...",
                title=APP_DISPLAY_NAME,
            )

            last_pct = -1

            def _on_progress(downloaded: int, total: int | None) -> None:
                nonlocal last_pct
                if total and total > 0:
                    pct = int((downloaded / total) * 100)
                    if pct >= last_pct + 5 or pct == 100:
                        last_pct = pct
                        self._tray.set_state(
                            EngineState.LOADING,
                            detail=f"Downloading model ({pct}%)...",
                        )

            try:
                ensure_model(
                    model_dir=model_dir,
                    progress_callback=_on_progress,
                    stop_event=self._shutdown_event,
                )
            except DownloadCancelledError:
                return
            except ModelDownloadError as exc:
                logger.error("Initial model download failed: %s", exc)
                self._tray.set_state(EngineState.PAUSED, detail="Model download failed")
                self._tray.notify(
                    "Could not download the Vosk speech model. Check your internet connection and restart hang-glider.",
                    title=APP_DISPLAY_NAME,
                )
                return

        if self._shutdown_event.is_set():
            return

        self._tray.set_state(EngineState.LOADING, detail="Loading speech model...")
        try:
            recognizer = KeywordRecognizer(
                model_dir=model_dir,
                sample_rate=cfg.sample_rate,
                wake_word=cfg.wake_word,
                stop_word=cfg.stop_word,
            )
        except Exception as exc:
            logger.exception("Failed to initialize Vosk recognizer")
            self._tray.set_state(EngineState.PAUSED, detail="Model load error")
            self._tray.notify(
                f"Failed to load Vosk model ({exc}). See app.log for details.",
                title=APP_DISPLAY_NAME,
            )
            return

        if self._shutdown_event.is_set():
            return

        engine = AudioEngine(
            config=cfg,
            recognizer=recognizer,
            actions=ActionDispatcher(),
            on_state_change=self._tray.set_state,
            on_uipi_blocked=self._handle_uipi_blocked,
        )
        with self._engine_lock:
            self._engine = engine

        self._config_manager.add_listener(self._on_config_changed)
        self._config_manager.start_watching(self._shutdown_event)
        engine.start()

        if downloaded_now:
            self._tray.notify(
                f"Ready! Say '{cfg.wake_word}' to activate Skydive.",
                title=APP_DISPLAY_NAME,
            )

    def run(self) -> None:
        logger.info("Starting %s (elevated=%s)...", APP_DISPLAY_NAME, is_process_elevated())
        self._tray.run(setup=self._bootstrap_worker)

    def stop(self) -> None:
        self.shutdown()
        self._tray.stop()

    def shutdown(self) -> None:
        if self._shutdown_event.is_set():
            return
        self._shutdown_event.set()
        self._settings_ui.close()
        with self._engine_lock:
            engine = self._engine
        if engine is not None:
            engine.stop()
        logger.info("%s shut down cleanly.", APP_DISPLAY_NAME)


def main() -> int:
    setup_logging(console=not bool(getattr(sys, "frozen", False)))

    restarting = "--restarting" in sys.argv[1:]
    instance_lock = SingleInstanceLock()
    if not instance_lock.acquire(retry_timeout=5.0 if restarting else 0.0):
        logger.warning("%s is already running. Exiting duplicate instance.", APP_DISPLAY_NAME)
        return 0

    app = HangGliderApp()

    def _signal_handler(signum: int, frame: Any) -> None:
        logger.info("Received signal %d; shutting down.", signum)
        app.stop()

    try:
        signal.signal(signal.SIGINT, _signal_handler)
        signal.signal(signal.SIGTERM, _signal_handler)
    except (ValueError, OSError):
        pass

    try:
        app.run()
    except Exception:
        logger.exception("Unhandled fatal error in %s", APP_DISPLAY_NAME)
        return 1
    finally:
        app.shutdown()
        instance_lock.release()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
