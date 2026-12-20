"""Windows System Tray interface using pystray and dynamic Pillow icons."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
from typing import Any, Callable

from PIL import Image, ImageDraw
import pystray

from src.audio_engine import EngineState
from src.config import AppConfig, ConfigManager
from src.constants import (
    ALLOWED_STOP_MODES,
    ALLOWED_STOP_WORDS,
    ALLOWED_WAKE_WORDS,
    APP_DISPLAY_NAME,
    APP_NAME,
    STOP_MODE_LABELS,
)
from src.startup import is_startup_enabled, set_startup_enabled

logger = logging.getLogger(__name__)

# Color palette reflecting live state in the Windows System Tray
STATE_COLORS: dict[EngineState, tuple[str, str]] = {
    EngineState.IDLE: ("#22C55E", "#15803D"),               # Green: listening for wake word
    EngineState.LISTENING_COMMAND: ("#3B82F6", "#1D4ED8"),  # Blue: command active
    EngineState.PAUSED: ("#9CA3AF", "#4B5563"),             # Gray: paused
    EngineState.LOADING: ("#F59E0B", "#B45309"),            # Amber: loading/downloading model
    EngineState.RECONNECTING: ("#F59E0B", "#B45309"),       # Amber: reconnecting mic
}


def create_tray_icon_image(state: EngineState, size: int = 64) -> Image.Image:
    """Generate a crisp anti-aliased hang-glider status badge icon for the tray."""
    scale = 4
    canvas_size = size * scale
    fill_color, border_color = STATE_COLORS.get(
        state, STATE_COLORS[EngineState.PAUSED]
    )

    img = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    margin = 12
    draw.ellipse(
        (margin, margin, canvas_size - margin, canvas_size - margin),
        fill=fill_color,
        outline=border_color,
        width=12,
    )

    # Minimalist white delta-wing silhouette centered inside the badge
    cx = canvas_size // 2
    wing_points = [
        (cx, int(canvas_size * 0.27)),                 # Nose
        (int(canvas_size * 0.77), int(canvas_size * 0.65)),  # Right wingtip
        (cx, int(canvas_size * 0.54)),                 # Inner notch
        (int(canvas_size * 0.23), int(canvas_size * 0.65)),  # Left wingtip
    ]
    draw.polygon(wing_points, fill="#FFFFFF")

    resampling = getattr(Image, "Resampling", Image).LANCZOS
    return img.resize((size, size), resample=resampling)


class TrayController:
    """Manages the System Tray icon, state colors, tooltips, notifications, and menu."""

    def __init__(
        self,
        config_manager: ConfigManager,
        on_toggle_pause: Callable[[], None],
        on_exit: Callable[[], None],
    ) -> None:
        self._config_manager = config_manager
        self._on_toggle_pause = on_toggle_pause
        self._on_exit = on_exit

        self._lock = threading.RLock()
        self._state: EngineState = EngineState.LOADING
        self._detail: str | None = "Starting..."
        self._icons: dict[EngineState, Image.Image] = {
            st: create_tray_icon_image(st) for st in EngineState
        }
        self._icon: pystray.Icon = pystray.Icon(
            name=APP_NAME,
            icon=self._icons[EngineState.LOADING],
            title=self._build_tooltip(),
            menu=self._build_menu(),
        )

    def _status_label(self) -> str:
        with self._lock:
            state = self._state
            detail = self._detail
        if state == EngineState.IDLE:
            return "Status: Listening (Idle)"
        if state == EngineState.LISTENING_COMMAND:
            return "Status: Command Active"
        if state == EngineState.PAUSED:
            return f"Status: {detail}" if detail else "Status: Paused"
        if state == EngineState.RECONNECTING:
            return "Status: Reconnecting Mic..."
        if detail:
            return f"Status: {detail}"
        return "Status: Starting..."

    def _build_tooltip(self) -> str:
        cfg: AppConfig = self._config_manager.get()
        with self._lock:
            state = self._state
            detail = self._detail

        if state == EngineState.IDLE:
            tip = f"{APP_DISPLAY_NAME} - Idle (Wake: '{cfg.wake_word}')"
        elif state == EngineState.LISTENING_COMMAND:
            tip = f"{APP_DISPLAY_NAME} - Listening Command ({STOP_MODE_LABELS.get(cfg.stop_mode, cfg.stop_mode)})"
        elif state == EngineState.PAUSED:
            tip = (
                f"{APP_DISPLAY_NAME} - {detail}"
                if detail
                else f"{APP_DISPLAY_NAME} - Paused"
            )
        elif state == EngineState.RECONNECTING:
            tip = f"{APP_DISPLAY_NAME} - Reconnecting microphone..."
        else:
            tip = f"{APP_DISPLAY_NAME} - {detail or 'Starting...'}"

        # Windows tray tooltip hard limit is 127 characters
        return tip[:127]

    def _build_menu(self) -> pystray.Menu:
        wake_items = [
            pystray.MenuItem(
                word,
                self._make_wake_word_handler(word),
                checked=self._make_wake_word_checked(word),
                radio=True,
            )
            for word in ALLOWED_WAKE_WORDS
        ]

        stop_items = [
            pystray.MenuItem(
                word,
                self._make_stop_word_handler(word),
                checked=self._make_stop_word_checked(word),
                radio=True,
            )
            for word in ALLOWED_STOP_WORDS
        ]

        stop_mode_items = [
            pystray.MenuItem(
                STOP_MODE_LABELS[mode],
                self._make_stop_mode_handler(mode),
                checked=self._make_stop_mode_checked(mode),
                radio=True,
            )
            for mode in ALLOWED_STOP_MODES
        ]

        return pystray.Menu(
            pystray.MenuItem(lambda _: self._status_label(), None, enabled=False),
            pystray.MenuItem(
                lambda _: (
                    "Resume Listening"
                    if self._is_paused()
                    else "Pause Listening"
                ),
                self._handle_toggle_pause,
                enabled=lambda _: self._can_toggle_pause(),
                default=True,
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Wake Word", pystray.Menu(*wake_items)),
            pystray.MenuItem("Stop Word", pystray.Menu(*stop_items)),
            pystray.MenuItem("Stop Mode", pystray.Menu(*stop_mode_items)),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Open Config", self._handle_open_config),
            pystray.MenuItem(
                "Start with Windows",
                self._handle_toggle_startup,
                checked=lambda _: is_startup_enabled(),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Exit", self._handle_exit),
        )

    def _is_paused(self) -> bool:
        with self._lock:
            return self._state == EngineState.PAUSED

    def _can_toggle_pause(self) -> bool:
        with self._lock:
            return self._state != EngineState.LOADING

    def _make_wake_word_handler(self, word: str) -> Callable[[Any, Any], None]:
        def _handler(icon: Any, item: Any) -> None:
            self._config_manager.set_wake_word(word)
            self.refresh()

        return _handler

    def _make_wake_word_checked(self, word: str) -> Callable[[Any], bool]:
        return lambda _: self._config_manager.get().wake_word == word

    def _make_stop_word_handler(self, word: str) -> Callable[[Any, Any], None]:
        def _handler(icon: Any, item: Any) -> None:
            self._config_manager.set_stop_word(word)
            self.refresh()

        return _handler

    def _make_stop_word_checked(self, word: str) -> Callable[[Any], bool]:
        return lambda _: self._config_manager.get().stop_word == word

    def _make_stop_mode_handler(self, mode: str) -> Callable[[Any, Any], None]:
        def _handler(icon: Any, item: Any) -> None:
            self._config_manager.set_stop_mode(mode)
            self.refresh()

        return _handler

    def _make_stop_mode_checked(self, mode: str) -> Callable[[Any], bool]:
        return lambda _: self._config_manager.get().stop_mode == mode

    def _handle_toggle_pause(self, icon: Any, item: Any) -> None:
        try:
            self._on_toggle_pause()
        except Exception:
            logger.exception("Error while toggling pause state from tray")

    def _handle_open_config(self, icon: Any, item: Any) -> None:
        config_path = self._config_manager.path
        if not config_path.exists():
            self._config_manager.get()
        try:
            if sys.platform == "win32":
                os.startfile(str(config_path))  # type: ignore[attr-defined]
            else:
                subprocess.Popen(["xdg-open", str(config_path)])
            logger.info("Opened config file: %s", config_path)
        except OSError as exc:
            logger.error("Failed to open config.json (%s): %s", config_path, exc)

    def _handle_toggle_startup(self, icon: Any, item: Any) -> None:
        target_state = not is_startup_enabled()
        result = set_startup_enabled(target_state)
        if result == target_state:
            status_text = "enabled" if result else "disabled"
            logger.info("Start with Windows %s.", status_text)
        self.refresh()

    def _handle_exit(self, icon: Any, item: Any) -> None:
        logger.info("Exit requested from System Tray.")
        try:
            self._on_exit()
        finally:
            self.stop()

    def set_state(self, state: EngineState, detail: str | None = None) -> None:
        """Update the tray icon color, status text, and tooltip safely from any thread."""
        with self._lock:
            self._state = state
            self._detail = detail
        self.refresh()

    def refresh(self) -> None:
        """Refresh icon image, tooltip, and dynamic menu items."""
        with self._lock:
            state = self._state
            icon_img = self._icons[state]
        try:
            self._icon.icon = icon_img
            self._icon.title = self._build_tooltip()
            self._icon.update_menu()
        except Exception:
            logger.debug("Tray refresh skipped (icon not active yet).", exc_info=True)

    def notify(self, message: str, title: str = APP_DISPLAY_NAME) -> None:
        """Show a non-blocking Windows tray balloon/toast notification."""
        try:
            self._icon.notify(message, title)
        except Exception:
            logger.debug("Tray notification unavailable: %s", message)

    def run(self, setup: Callable[[pystray.Icon], None] | None = None) -> None:
        """Run the System Tray event loop on the main thread (blocks until stopped)."""
        self._icon.run(setup=setup)

    def stop(self) -> None:
        """Remove the tray icon and stop the event loop."""
        try:
            self._icon.stop()
        except Exception:
            logger.debug("Tray icon stop raised an error", exc_info=True)
