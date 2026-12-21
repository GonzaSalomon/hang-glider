"""Keyboard shortcut simulation (pynput) and subtle audio feedback tones (winsound)."""

from __future__ import annotations

import logging
import sys
import threading
import time
from typing import Any

from src.config import StopShortcutConfig

logger = logging.getLogger(__name__)


def _resolve_pynput_key(key_name: str) -> Any:
    """Resolve a human-readable key string from config.json to a pynput Key/KeyCode."""
    from pynput.keyboard import Key, KeyCode

    normalized = key_name.strip().lower()
    special_keys: dict[str, Any] = {
        "ctrl": Key.ctrl_l,
        "control": Key.ctrl_l,
        "ctrl_l": Key.ctrl_l,
        "ctrl_r": Key.ctrl_r,
        "shift": Key.shift_l,
        "shift_l": Key.shift_l,
        "shift_r": Key.shift_r,
        "alt": Key.alt_l,
        "alt_l": Key.alt_l,
        "alt_r": Key.alt_r,
        "alt_gr": Key.alt_gr,
        "win": Key.cmd,
        "cmd": Key.cmd,
        "super": Key.cmd,
        "space": Key.space,
        "esc": Key.esc,
        "escape": Key.esc,
        "enter": Key.enter,
        "return": Key.enter,
        "tab": Key.tab,
        "backspace": Key.backspace,
        "delete": Key.delete,
        "del": Key.delete,
        "up": Key.up,
        "down": Key.down,
        "left": Key.left,
        "right": Key.right,
        "home": Key.home,
        "end": Key.end,
        "page_up": Key.page_up,
        "page_down": Key.page_down,
        "insert": Key.insert,
        "caps_lock": Key.caps_lock,
    }
    for num in range(1, 13):
        key_attr = getattr(Key, f"f{num}", None)
        if key_attr is not None:
            special_keys[f"f{num}"] = key_attr

    if normalized in special_keys:
        return special_keys[normalized]
    if len(normalized) == 1:
        return KeyCode.from_char(normalized)

    raise ValueError(f"Unsupported key name in config.json: {key_name!r}")


class ActionDispatcher:
    """Sends global keyboard shortcuts and plays subtle Windows feedback tones."""

    def __init__(self) -> None:
        self._keyboard: Any = None
        self._keyboard_lock = threading.Lock()
        self._tone_lock = threading.Lock()

    def _get_keyboard(self) -> Any:
        if self._keyboard is None:
            from pynput.keyboard import Controller

            self._keyboard = Controller()
        return self._keyboard

    def send_shortcut_chord(
        self, keys: tuple[str, ...], label: str = "shortcut"
    ) -> None:
        """Press and release a hotkey chord with clean Win32 modifier timing."""
        try:
            resolved = [_resolve_pynput_key(name) for name in keys]
        except ValueError as exc:
            logger.error("Cannot send %s %s: %s", label, list(keys), exc)
            return

        if not resolved:
            logger.warning("%s is empty; nothing sent.", label.capitalize())
            return

        modifiers = resolved[:-1]
        main_key = resolved[-1]

        with self._keyboard_lock:
            kb = self._get_keyboard()
            pressed_modifiers: list[Any] = []
            main_pressed = False
            try:
                for mod in modifiers:
                    kb.press(mod)
                    pressed_modifiers.append(mod)
                if modifiers:
                    time.sleep(0.035)
                kb.press(main_key)
                main_pressed = True
                time.sleep(0.050)
            except Exception:
                logger.exception("Failed while pressing %s %s", label, list(keys))
            finally:
                if main_pressed:
                    try:
                        kb.release(main_key)
                    except Exception:
                        logger.exception("Failed while releasing key %r", main_key)
                if pressed_modifiers:
                    time.sleep(0.025)
                for mod in reversed(pressed_modifiers):
                    try:
                        kb.release(mod)
                    except Exception:
                        logger.exception("Failed while releasing key %r", mod)

        logger.debug("Sent %s: %s", label, "+".join(keys))

    def send_activate_shortcut(self, keys: tuple[str, ...]) -> None:
        """Press and release the configured activation hotkey chord (default: Ctrl+Shift+Space)."""
        self.send_shortcut_chord(keys, label="activate shortcut")

    def send_voice_toggle_shortcut(self, keys: tuple[str, ...]) -> None:
        """Press and release the configured voice-mode toggle chord (default: Ctrl+D)."""
        self.send_shortcut_chord(keys, label="voice toggle shortcut")

    def send_stop_shortcut(
        self, stop_cfg: tuple[str, ...] | StopShortcutConfig
    ) -> None:
        """Send the configured stop/close shortcut (chord tuple or legacy repeated key)."""
        if isinstance(stop_cfg, tuple):
            self.send_shortcut_chord(stop_cfg, label="stop/close shortcut")
            return

        try:
            key = _resolve_pynput_key(stop_cfg.key)
        except ValueError as exc:
            logger.error("Cannot send stop shortcut %r: %s", stop_cfg.key, exc)
            return

        interval_sec = stop_cfg.interval_ms / 1000.0
        with self._keyboard_lock:
            kb = self._get_keyboard()
            try:
                for idx in range(stop_cfg.presses):
                    kb.press(key)
                    time.sleep(0.020)
                    kb.release(key)
                    if idx < stop_cfg.presses - 1:
                        time.sleep(interval_sec)
            except Exception:
                logger.exception("Failed while sending stop shortcut %r", stop_cfg)

        logger.debug(
            "Sent stop shortcut: %s x%d (%d ms interval)",
            stop_cfg.key,
            stop_cfg.presses,
            stop_cfg.interval_ms,
        )

    def _play_beep_async(self, frequency: int, duration_ms: int) -> None:
        if sys.platform != "win32":
            return

        def _worker() -> None:
            with self._tone_lock:
                try:
                    import winsound

                    winsound.Beep(frequency, duration_ms)
                except (RuntimeError, OSError) as exc:
                    logger.debug("Feedback tone skipped (%s)", exc)

        threading.Thread(target=_worker, name="feedback-tone", daemon=True).start()

    def play_start_tone(self, enabled: bool = True) -> None:
        """Play a brief, subtle ascending confirmation tone when Skydive activates."""
        if enabled:
            self._play_beep_async(frequency=880, duration_ms=85)

    def play_stop_tone(self, enabled: bool = True) -> None:
        """Play a brief, subtle lower confirmation tone when Skydive stops."""
        if enabled:
            self._play_beep_async(frequency=520, duration_ms=100)
