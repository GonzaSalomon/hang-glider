"""Native Windows Settings GUI for hang-glider (built with stdlib tkinter/ttk).

All tkinter and sounddevice imports are lazy so this module remains cleanly
importable in headless CI environments without a display or third-party packages.
"""

from __future__ import annotations

import logging
import sys
import threading
from typing import Any, Callable

from src.config import ConfigManager
from src.constants import (
    ALLOWED_LAUNCH_MODES,
    ALLOWED_STOP_MODES,
    ALLOWED_STOP_WORDS,
    ALLOWED_WAKE_WORDS,
    APP_DISPLAY_NAME,
    STOP_MODE_LABELS,
    VOICE_SHORTCUT_PRESETS,
)
from src.paths import get_app_dir, is_frozen
from src.startup import is_startup_enabled, set_startup_enabled
from src.win_guard import is_process_elevated

logger = logging.getLogger(__name__)

LAUNCH_MODE_LABELS: dict[str, str] = {
    "executable": "Direct Executable (Recommended)",
    "shortcut": "Global Shortcut",
}

_STOP_LABEL_TO_MODE: dict[str, str] = {v: k for k, v in STOP_MODE_LABELS.items()}
_LAUNCH_LABEL_TO_MODE: dict[str, str] = {v: k for k, v in LAUNCH_MODE_LABELS.items()}


def format_shortcut_label(keys: tuple[str, ...]) -> str:
    """Return a human-readable label for a voice-toggle shortcut chord."""
    normalized = tuple(k.strip().lower() for k in keys if k.strip())
    for label, preset_keys in VOICE_SHORTCUT_PRESETS:
        if preset_keys == normalized:
            return label
    if not normalized:
        return "None (Open Only)"
    return " + ".join(part.capitalize() for part in normalized)


def _resolve_shortcut_from_label(
    label: str, current_shortcut: tuple[str, ...]
) -> tuple[str, ...]:
    """Map a Voice Shortcut combobox label back to its shortcut key tuple."""
    for preset_label, preset_keys in VOICE_SHORTCUT_PRESETS:
        if label == preset_label:
            return preset_keys
    if current_shortcut and label == format_shortcut_label(current_shortcut):
        return current_shortcut
    return tuple(part.strip().lower() for part in label.split("+") if part.strip())


def list_audio_input_devices() -> list[tuple[str, int | str | None]]:
    """Return selectable audio input devices as (display_label, config_value) pairs."""
    items: list[tuple[str, int | str | None]] = [("System Default", None)]
    try:
        import sounddevice as sd

        for idx, dev in enumerate(sd.query_devices()):
            if dev.get("max_input_channels", 0) > 0:
                name = str(dev.get("name", f"Device {idx}"))
                items.append((f"[{idx}] {name}", idx))
    except Exception:
        logger.debug("Could not enumerate audio input devices for Settings UI.", exc_info=True)
    return items


def _parse_bounded_float(raw: str, label: str, min_val: float, max_val: float) -> float:
    text = raw.strip().replace(",", ".")
    try:
        value = float(text)
    except ValueError as exc:
        raise ValueError(f"{label} must be a valid number.") from exc
    if value < min_val or value > max_val:
        raise ValueError(f"{label} must be between {min_val:g} and {max_val:g}.")
    return value


def _parse_bounded_int(raw: str, label: str, min_val: int, max_val: int) -> int:
    text = raw.strip()
    try:
        value = int(float(text.replace(",", ".")))
    except ValueError as exc:
        raise ValueError(f"{label} must be a whole number.") from exc
    if value < min_val or value > max_val:
        raise ValueError(f"{label} must be between {min_val} and {max_val}.")
    return value


def parse_settings_form(
    *,
    wake_word: str,
    stop_word: str,
    stop_mode_label: str,
    voice_shortcut_label: str,
    voice_toggle_delay_ms: str,
    launch_mode_label: str,
    silence_timeout_seconds: str,
    initial_grace_seconds: str,
    silence_rms_threshold: str,
    cooldown_seconds: str,
    audio_device: int | str | None,
    sound_feedback: bool,
    auto_continue_trial_pill: bool = True,
    current_voice_shortcut: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Parse and validate Settings UI form values into a ConfigManager.update_config dict."""
    if wake_word not in ALLOWED_WAKE_WORDS:
        raise ValueError(f"Invalid wake word: {wake_word!r}")
    if stop_word not in ALLOWED_STOP_WORDS:
        raise ValueError(f"Invalid stop word: {stop_word!r}")

    stop_mode = _STOP_LABEL_TO_MODE.get(stop_mode_label, stop_mode_label)
    if stop_mode not in ALLOWED_STOP_MODES:
        raise ValueError(f"Invalid stop mode: {stop_mode_label!r}")

    launch_mode = _LAUNCH_LABEL_TO_MODE.get(launch_mode_label, launch_mode_label)
    if launch_mode not in ALLOWED_LAUNCH_MODES:
        raise ValueError(f"Invalid launch mode: {launch_mode_label!r}")

    voice_shortcut = _resolve_shortcut_from_label(
        voice_shortcut_label, current_voice_shortcut
    )
    delay_ms = _parse_bounded_int(
        voice_toggle_delay_ms, "Shortcut Delay (ms)", 0, 5000
    )
    silence_timeout = _parse_bounded_float(
        silence_timeout_seconds, "Close after silence (s)", 0.3, 300.0
    )
    initial_grace = _parse_bounded_float(
        initial_grace_seconds, "Initial grace period (s)", 0.5, 300.0
    )
    rms_threshold = _parse_bounded_float(
        silence_rms_threshold, "Mic silence threshold (RMS)", 10.0, 32767.0
    )
    cooldown = _parse_bounded_float(
        cooldown_seconds, "Re-trigger cooldown (s)", 0.0, 30.0
    )

    return {
        "wake_word": wake_word,
        "stop_word": stop_word,
        "stop_mode": stop_mode,
        "voice_toggle_shortcut": list(voice_shortcut) if voice_shortcut else None,
        "voice_toggle_delay_ms": delay_ms,
        "launch_mode": launch_mode,
        "silence_timeout_seconds": silence_timeout,
        "initial_grace_seconds": initial_grace,
        "silence_rms_threshold": rms_threshold,
        "cooldown_seconds": cooldown,
        "audio_device": audio_device,
        "sound_feedback": bool(sound_feedback),
        "auto_continue_trial_pill": bool(auto_continue_trial_pill),
    }


def _find_matching_device_label(
    devices: list[tuple[str, int | str | None]],
    configured_device: int | str | None,
) -> str:
    if configured_device is None:
        return devices[0][0]
    for label, value in devices:
        if value == configured_device:
            return label
    if isinstance(configured_device, str):
        needle = configured_device.lower()
        for label, value in devices:
            if value is not None and needle in label.lower():
                return label
    return devices[0][0]


class SettingsWindowController:
    """Manages a single-instance tkinter Settings window on its own dedicated thread."""

    def __init__(
        self,
        config_manager: ConfigManager,
        on_open_raw_json: Callable[[], None] | None = None,
        on_saved: Callable[[], None] | None = None,
        on_restart_as_admin: Callable[[], None] | None = None,
    ) -> None:
        self._config_manager = config_manager
        self._on_open_raw_json = on_open_raw_json
        self._on_saved = on_saved
        self._on_restart_as_admin = on_restart_as_admin
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._root: Any = None

    def open(self) -> None:
        """Open the Settings window, or bring the existing window to the front."""
        with self._lock:
            existing_root = self._root
            if existing_root is not None:
                try:
                    existing_root.after(0, self._bring_to_front)
                    return
                except Exception:
                    self._root = None

            if self._thread is not None and self._thread.is_alive():
                return

            thread = threading.Thread(
                target=self._run_window,
                name="settings-ui",
                daemon=True,
            )
            self._thread = thread
            thread.start()

    def close(self) -> None:
        """Request closing the Settings window safely from any thread."""
        with self._lock:
            root = self._root
        if root is not None:
            try:
                root.after(0, root.destroy)
            except Exception:
                pass

    def _bring_to_front(self) -> None:
        with self._lock:
            root = self._root
        if root is None:
            return
        try:
            root.deiconify()
            root.lift()
            root.attributes("-topmost", True)
            root.after(150, lambda: root.attributes("-topmost", False))
            root.focus_force()
        except Exception:
            logger.debug("Could not bring Settings window to front.", exc_info=True)

    def _run_window(self) -> None:
        import tkinter as tk
        from tkinter import ttk

        root = tk.Tk()
        with self._lock:
            self._root = root

        try:
            root.title(f"{APP_DISPLAY_NAME} Settings")
            root.resizable(False, False)

            try:
                if is_frozen():
                    root.iconbitmap(default=sys.executable)
                else:
                    icon_path = get_app_dir() / "assets" / "hang-glider.ico"
                    if icon_path.is_file():
                        root.iconbitmap(default=str(icon_path))
            except Exception:
                pass

            style = ttk.Style(root)
            available_themes = style.theme_names()
            if "vista" in available_themes:
                style.theme_use("vista")
            elif "clam" in available_themes:
                style.theme_use("clam")

            base_font = ("Segoe UI", 9)
            header_font = ("Segoe UI", 9, "bold")
            style.configure(".", font=base_font)
            style.configure("TLabelframe.Label", font=header_font)

            cfg = self._config_manager.get()
            devices = list_audio_input_devices()
            device_labels = [label for label, _ in devices]
            device_label_to_val = {label: val for label, val in devices}

            shortcut_labels = [label for label, _ in VOICE_SHORTCUT_PRESETS]
            current_shortcut_label = format_shortcut_label(cfg.voice_toggle_shortcut)
            if current_shortcut_label not in shortcut_labels:
                shortcut_labels.append(current_shortcut_label)

            wake_var = tk.StringVar(value=cfg.wake_word)
            stop_var = tk.StringVar(value=cfg.stop_word)
            stop_mode_var = tk.StringVar(
                value=STOP_MODE_LABELS.get(cfg.stop_mode, STOP_MODE_LABELS["both"])
            )
            voice_shortcut_var = tk.StringVar(value=current_shortcut_label)
            delay_var = tk.StringVar(value=str(cfg.voice_toggle_delay_ms))
            launch_mode_var = tk.StringVar(
                value=LAUNCH_MODE_LABELS.get(
                    cfg.launch_mode, LAUNCH_MODE_LABELS["executable"]
                )
            )
            silence_timeout_var = tk.StringVar(value=f"{cfg.silence_timeout_seconds:g}")
            grace_var = tk.StringVar(value=f"{cfg.initial_grace_seconds:g}")
            rms_var = tk.StringVar(value=f"{cfg.silence_rms_threshold:g}")
            cooldown_var = tk.StringVar(value=f"{cfg.cooldown_seconds:g}")
            mic_var = tk.StringVar(
                value=_find_matching_device_label(devices, cfg.audio_device)
            )
            sound_var = tk.BooleanVar(value=cfg.sound_feedback)
            auto_continue_var = tk.BooleanVar(value=cfg.auto_continue_trial_pill)
            initial_startup = is_startup_enabled()
            startup_var = tk.BooleanVar(value=initial_startup)
            error_var = tk.StringVar(value="")

            container = ttk.Frame(root, padding=14)
            container.pack(fill="both", expand=True)

            # Section 1: Voice Keywords
            kw_frame = ttk.LabelFrame(container, text="Voice Keywords", padding=10)
            kw_frame.pack(fill="x", pady=(0, 8))
            kw_frame.columnconfigure(1, weight=1)

            ttk.Label(kw_frame, text="Wake Word:").grid(
                row=0, column=0, sticky="w", padx=(0, 12), pady=3
            )
            ttk.Combobox(
                kw_frame,
                textvariable=wake_var,
                values=list(ALLOWED_WAKE_WORDS),
                state="readonly",
                width=30,
            ).grid(row=0, column=1, sticky="ew", pady=3)

            ttk.Label(kw_frame, text="Stop Word:").grid(
                row=1, column=0, sticky="w", padx=(0, 12), pady=3
            )
            ttk.Combobox(
                kw_frame,
                textvariable=stop_var,
                values=list(ALLOWED_STOP_WORDS),
                state="readonly",
                width=30,
            ).grid(row=1, column=1, sticky="ew", pady=3)

            ttk.Label(kw_frame, text="Stop Mode:").grid(
                row=2, column=0, sticky="w", padx=(0, 12), pady=3
            )
            ttk.Combobox(
                kw_frame,
                textvariable=stop_mode_var,
                values=[STOP_MODE_LABELS[m] for m in ALLOWED_STOP_MODES],
                state="readonly",
                width=30,
            ).grid(row=2, column=1, sticky="ew", pady=3)

            # Section 2: Skydive Activation
            act_frame = ttk.LabelFrame(container, text="Skydive Activation", padding=10)
            act_frame.pack(fill="x", pady=(0, 8))
            act_frame.columnconfigure(1, weight=1)

            ttk.Label(act_frame, text="Voice Shortcut:").grid(
                row=0, column=0, sticky="w", padx=(0, 12), pady=3
            )
            ttk.Combobox(
                act_frame,
                textvariable=voice_shortcut_var,
                values=shortcut_labels,
                state="readonly",
                width=30,
            ).grid(row=0, column=1, sticky="ew", pady=3)

            ttk.Label(act_frame, text="Shortcut Delay (ms):").grid(
                row=1, column=0, sticky="w", padx=(0, 12), pady=3
            )
            ttk.Spinbox(
                act_frame,
                textvariable=delay_var,
                from_=0,
                to=5000,
                increment=100,
                width=12,
            ).grid(row=1, column=1, sticky="w", pady=3)

            ttk.Label(act_frame, text="Launch Mode:").grid(
                row=2, column=0, sticky="w", padx=(0, 12), pady=3
            )
            ttk.Combobox(
                act_frame,
                textvariable=launch_mode_var,
                values=[LAUNCH_MODE_LABELS[m] for m in ALLOWED_LAUNCH_MODES],
                state="readonly",
                width=30,
            ).grid(row=2, column=1, sticky="ew", pady=3)

            ttk.Checkbutton(
                act_frame,
                text="Auto-click Continue if Skydive shows pause notice",
                variable=auto_continue_var,
            ).grid(row=3, column=0, columnspan=2, sticky="w", pady=(6, 0))

            elev_row = ttk.Frame(act_frame)
            elev_row.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(6, 0))
            elev_row.columnconfigure(0, weight=1)

            if is_process_elevated():
                ttk.Label(
                    elev_row,
                    text="Running as Administrator (Skydive shortcuts enabled)",
                    foreground="#15803D",
                ).grid(row=0, column=0, sticky="w")
            else:
                ttk.Label(
                    elev_row,
                    text="Standard mode — restart as Admin if Skydive ignores shortcuts",
                    foreground="#B45309",
                    wraplength=260,
                ).grid(row=0, column=0, sticky="w", padx=(0, 8))
                if self._on_restart_as_admin is not None:

                    def _on_restart_click() -> None:
                        cb = self._on_restart_as_admin
                        root.destroy()
                        if cb is not None:
                            cb()

                    ttk.Button(
                        elev_row,
                        text="Restart as Admin",
                        command=_on_restart_click,
                    ).grid(row=0, column=1, sticky="e")

            # Section 3: Auto-Silence & Timing
            tim_frame = ttk.LabelFrame(
                container, text="Auto-Silence & Timing", padding=10
            )
            tim_frame.pack(fill="x", pady=(0, 8))
            tim_frame.columnconfigure(1, weight=1)

            ttk.Label(tim_frame, text="Close after silence (s):").grid(
                row=0, column=0, sticky="w", padx=(0, 12), pady=3
            )
            ttk.Spinbox(
                tim_frame,
                textvariable=silence_timeout_var,
                from_=0.5,
                to=300.0,
                increment=0.5,
                width=12,
            ).grid(row=0, column=1, sticky="w", pady=3)

            ttk.Label(tim_frame, text="Initial grace period (s):").grid(
                row=1, column=0, sticky="w", padx=(0, 12), pady=3
            )
            ttk.Spinbox(
                tim_frame,
                textvariable=grace_var,
                from_=0.5,
                to=300.0,
                increment=0.5,
                width=12,
            ).grid(row=1, column=1, sticky="w", pady=3)

            ttk.Label(tim_frame, text="Mic silence threshold (RMS):").grid(
                row=2, column=0, sticky="w", padx=(0, 12), pady=3
            )
            ttk.Spinbox(
                tim_frame,
                textvariable=rms_var,
                from_=10,
                to=10000,
                increment=25,
                width=12,
            ).grid(row=2, column=1, sticky="w", pady=3)

            ttk.Label(tim_frame, text="Re-trigger cooldown (s):").grid(
                row=3, column=0, sticky="w", padx=(0, 12), pady=3
            )
            ttk.Spinbox(
                tim_frame,
                textvariable=cooldown_var,
                from_=0.0,
                to=30.0,
                increment=0.5,
                width=12,
            ).grid(row=3, column=1, sticky="w", pady=3)

            # Section 4: Audio & System
            sys_frame = ttk.LabelFrame(container, text="Audio & System", padding=10)
            sys_frame.pack(fill="x", pady=(0, 8))
            sys_frame.columnconfigure(1, weight=1)

            ttk.Label(sys_frame, text="Microphone:").grid(
                row=0, column=0, sticky="w", padx=(0, 12), pady=3
            )
            ttk.Combobox(
                sys_frame,
                textvariable=mic_var,
                values=device_labels,
                state="readonly",
                width=30,
            ).grid(row=0, column=1, sticky="ew", pady=3)

            ttk.Checkbutton(
                sys_frame,
                text="Play start/stop confirmation tones",
                variable=sound_var,
            ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(6, 2))

            ttk.Checkbutton(
                sys_frame,
                text="Start Hang Glider with Windows",
                variable=startup_var,
            ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(2, 0))

            # Inline validation error label
            ttk.Label(
                container,
                textvariable=error_var,
                foreground="#DC2626",
                wraplength=420,
            ).pack(fill="x", pady=(0, 6))

            # Bottom button bar
            btn_bar = ttk.Frame(container)
            btn_bar.pack(fill="x")

            if self._on_open_raw_json is not None:

                def _on_edit_json() -> None:
                    cb = self._on_open_raw_json
                    if cb is not None:
                        cb()

                ttk.Button(btn_bar, text="Edit JSON...", command=_on_edit_json).pack(
                    side="left"
                )

            def _on_save(_event: Any = None) -> None:
                try:
                    updates = parse_settings_form(
                        wake_word=wake_var.get(),
                        stop_word=stop_var.get(),
                        stop_mode_label=stop_mode_var.get(),
                        voice_shortcut_label=voice_shortcut_var.get(),
                        voice_toggle_delay_ms=delay_var.get(),
                        launch_mode_label=launch_mode_var.get(),
                        silence_timeout_seconds=silence_timeout_var.get(),
                        initial_grace_seconds=grace_var.get(),
                        silence_rms_threshold=rms_var.get(),
                        cooldown_seconds=cooldown_var.get(),
                        audio_device=device_label_to_val.get(mic_var.get()),
                        sound_feedback=bool(sound_var.get()),
                        auto_continue_trial_pill=bool(auto_continue_var.get()),
                        current_voice_shortcut=cfg.voice_toggle_shortcut,
                    )
                except ValueError as exc:
                    error_var.set(str(exc))
                    return

                self._config_manager.update_config(updates)

                desired_startup = bool(startup_var.get())
                if desired_startup != initial_startup:
                    set_startup_enabled(desired_startup)

                if self._on_saved is not None:
                    try:
                        self._on_saved()
                    except Exception:
                        logger.exception("Error inside on_saved callback")

                root.destroy()

            ttk.Button(btn_bar, text="Save", command=_on_save).pack(
                side="right", padx=(6, 0)
            )
            ttk.Button(btn_bar, text="Cancel", command=root.destroy).pack(side="right")

            root.bind("<Return>", _on_save)
            root.bind("<Escape>", lambda _e: root.destroy())

            # Center window on screen and bring to front
            root.update_idletasks()
            width = root.winfo_reqwidth()
            height = root.winfo_reqheight()
            screen_w = root.winfo_screenwidth()
            screen_h = root.winfo_screenheight()
            pos_x = max(0, (screen_w - width) // 2)
            pos_y = max(0, (screen_h - height) // 2)
            root.geometry(f"+{pos_x}+{pos_y}")
            self._bring_to_front()

            root.mainloop()
        except Exception:
            logger.exception("Unhandled error in Settings GUI")
        finally:
            with self._lock:
                if self._root is root:
                    self._root = None
            try:
                root.destroy()
            except Exception:
                pass
