"""Configuration management with strict closed-list validation and live hot-reload."""

from __future__ import annotations

import json
import logging
import os
import threading
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable

from src.constants import (
    ALLOWED_LAUNCH_MODES,
    ALLOWED_STOP_MODES,
    ALLOWED_STOP_WORDS,
    ALLOWED_WAKE_WORDS,
    CONFIG_POLL_INTERVAL_SECONDS,
    DEFAULT_ACTIVATE_SHORTCUT,
    DEFAULT_AUTO_CONTINUE_TRIAL_PILL,
    DEFAULT_CLOSE_VIA_WINDOW,
    DEFAULT_COOLDOWN_SECONDS,
    DEFAULT_FORCE_CLOSE_ON_TIMEOUT,
    DEFAULT_INITIAL_GRACE_SECONDS,
    DEFAULT_LAUNCH_MODE,
    DEFAULT_MAX_LISTEN_SECONDS,
    DEFAULT_REQUIRE_TARGET_PROCESS,
    DEFAULT_SAMPLE_RATE,
    DEFAULT_SILENCE_RMS_THRESHOLD,
    DEFAULT_SILENCE_TIMEOUT_SECONDS,
    DEFAULT_SKYDIVE_LAUNCH_TARGET,
    DEFAULT_SKYDIVE_PROCESS_NAME,
    DEFAULT_SOUND_FEEDBACK,
    DEFAULT_STOP_MODE,
    DEFAULT_STOP_SHORTCUT,
    DEFAULT_STOP_SHORTCUT_INTERVAL_MS,
    DEFAULT_STOP_SHORTCUT_KEY,
    DEFAULT_STOP_SHORTCUT_PRESSES,
    DEFAULT_STOP_WORD,
    DEFAULT_TARGET_PROCESS_NAME,
    DEFAULT_VOICE_TOGGLE_DELAY_MS,
    DEFAULT_VOICE_TOGGLE_SHORTCUT,
    DEFAULT_WAKE_WORD,
)
from src.paths import get_config_path

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class StopShortcutConfig:
    """Configuration for the stop keyboard action (default: double Esc, 150 ms apart)."""

    key: str = DEFAULT_STOP_SHORTCUT_KEY
    presses: int = DEFAULT_STOP_SHORTCUT_PRESSES
    interval_ms: int = DEFAULT_STOP_SHORTCUT_INTERVAL_MS

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "presses": self.presses,
            "interval_ms": self.interval_ms,
        }


@dataclass(frozen=True)
class AppConfig:
    """Validated runtime configuration for hang-glider."""

    wake_word: str = DEFAULT_WAKE_WORD
    stop_word: str = DEFAULT_STOP_WORD
    stop_mode: str = DEFAULT_STOP_MODE
    launch_mode: str = DEFAULT_LAUNCH_MODE
    skydive_launch_target: str = DEFAULT_SKYDIVE_LAUNCH_TARGET
    activate_shortcut: tuple[str, ...] = DEFAULT_ACTIVATE_SHORTCUT
    voice_toggle_shortcut: tuple[str, ...] = DEFAULT_VOICE_TOGGLE_SHORTCUT
    voice_toggle_delay_ms: int = DEFAULT_VOICE_TOGGLE_DELAY_MS
    auto_continue_trial_pill: bool = DEFAULT_AUTO_CONTINUE_TRIAL_PILL
    target_process_name: str | None = DEFAULT_TARGET_PROCESS_NAME
    skydive_process_name: str | None = DEFAULT_SKYDIVE_PROCESS_NAME
    require_target_process: bool = DEFAULT_REQUIRE_TARGET_PROCESS
    close_via_window: bool = DEFAULT_CLOSE_VIA_WINDOW
    force_close_on_timeout: bool = DEFAULT_FORCE_CLOSE_ON_TIMEOUT
    stop_shortcut: tuple[str, ...] | StopShortcutConfig = ()
    initial_grace_seconds: float = DEFAULT_INITIAL_GRACE_SECONDS
    silence_timeout_seconds: float = DEFAULT_SILENCE_TIMEOUT_SECONDS
    silence_rms_threshold: float = DEFAULT_SILENCE_RMS_THRESHOLD
    cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS
    max_listen_seconds: float = DEFAULT_MAX_LISTEN_SECONDS
    audio_device: int | str | None = None
    sample_rate: int = DEFAULT_SAMPLE_RATE
    sound_feedback: bool = DEFAULT_SOUND_FEEDBACK

    def to_dict(self) -> dict[str, Any]:
        return {
            "wake_word": self.wake_word,
            "stop_word": self.stop_word,
            "stop_mode": self.stop_mode,
            "launch_mode": self.launch_mode,
            "skydive_launch_target": self.skydive_launch_target,
            "activate_shortcut": list(self.activate_shortcut),
            "voice_toggle_shortcut": (
                list(self.voice_toggle_shortcut)
                if self.voice_toggle_shortcut
                else None
            ),
            "voice_toggle_delay_ms": self.voice_toggle_delay_ms,
            "auto_continue_trial_pill": self.auto_continue_trial_pill,
            "target_process_name": self.target_process_name,
            "skydive_process_name": self.skydive_process_name,
            "require_target_process": self.require_target_process,
            "close_via_window": self.close_via_window,
            "force_close_on_timeout": self.force_close_on_timeout,
            "stop_shortcut": (
                list(self.stop_shortcut)
                if isinstance(self.stop_shortcut, tuple)
                else self.stop_shortcut.to_dict()
                if isinstance(self.stop_shortcut, StopShortcutConfig)
                else None
            ),
            "initial_grace_seconds": self.initial_grace_seconds,
            "silence_timeout_seconds": self.silence_timeout_seconds,
            "silence_rms_threshold": self.silence_rms_threshold,
            "cooldown_seconds": self.cooldown_seconds,
            "max_listen_seconds": self.max_listen_seconds,
            "audio_device": self.audio_device,
            "sample_rate": self.sample_rate,
            "sound_feedback": self.sound_feedback,
        }


_MISSING = object()


def _validate_closed_choice(
    field_name: str,
    raw_value: Any,
    allowed: tuple[str, ...],
    default: str,
) -> str:
    """Strictly validate a value against a closed allowlist, falling back on mismatch."""
    if raw_value is _MISSING:
        return default
    if isinstance(raw_value, str):
        normalized = " ".join(raw_value.strip().lower().split())
        if normalized in allowed:
            return normalized
    logger.warning(
        "Invalid '%s' value %r in config.json (allowed: %s). Falling back to default %r.",
        field_name,
        raw_value,
        ", ".join(allowed),
        default,
    )
    return default


def _validate_float(
    field_name: str,
    raw_value: Any,
    default: float,
    min_value: float,
    max_value: float,
) -> float:
    """Validate a bounded numeric float value."""
    if raw_value is None:
        return default
    if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
        logger.warning(
            "Invalid '%s' value %r (expected number). Falling back to %s.",
            field_name,
            raw_value,
            default,
        )
        return default
    value = float(raw_value)
    if value < min_value or value > max_value:
        logger.warning(
            "Out-of-range '%s' value %s (expected [%s, %s]). Falling back to %s.",
            field_name,
            value,
            min_value,
            max_value,
            default,
        )
        return default
    return value


def _validate_int(
    field_name: str,
    raw_value: Any,
    default: int,
    min_value: int,
    max_value: int,
) -> int:
    """Validate a bounded integer value."""
    if raw_value is None:
        return default
    if isinstance(raw_value, bool) or not isinstance(raw_value, int):
        logger.warning(
            "Invalid '%s' value %r (expected integer). Falling back to %s.",
            field_name,
            raw_value,
            default,
        )
        return default
    if raw_value < min_value or raw_value > max_value:
        logger.warning(
            "Out-of-range '%s' value %s (expected [%s, %s]). Falling back to %s.",
            field_name,
            raw_value,
            min_value,
            max_value,
            default,
        )
        return default
    return raw_value


def _validate_activate_shortcut(raw_value: Any) -> tuple[str, ...]:
    """Validate activate_shortcut as a list of keys or a '+'-separated string."""
    if raw_value is None:
        return DEFAULT_ACTIVATE_SHORTCUT

    items: list[str]
    if isinstance(raw_value, str):
        items = [part.strip().lower() for part in raw_value.split("+") if part.strip()]
    elif isinstance(raw_value, list) and all(isinstance(k, str) for k in raw_value):
        items = [k.strip().lower() for k in raw_value if k.strip()]
    else:
        logger.warning(
            "Invalid 'activate_shortcut' value %r. Falling back to %s.",
            raw_value,
            list(DEFAULT_ACTIVATE_SHORTCUT),
        )
        return DEFAULT_ACTIVATE_SHORTCUT

    if not items:
        logger.warning(
            "Empty 'activate_shortcut' in config.json. Falling back to %s.",
            list(DEFAULT_ACTIVATE_SHORTCUT),
        )
        return DEFAULT_ACTIVATE_SHORTCUT
    return tuple(items)


def _validate_optional_shortcut(
    field_name: str,
    raw_value: Any,
    default: tuple[str, ...],
) -> tuple[str, ...]:
    """Validate an optional hotkey chord (list of keys, '+'-separated string, or null/[] to disable)."""
    if raw_value is _MISSING:
        return default
    if raw_value is None or raw_value == []:
        return ()
    if isinstance(raw_value, str):
        if not raw_value.strip():
            return ()
        items = [part.strip().lower() for part in raw_value.split("+") if part.strip()]
        return tuple(items)
    if isinstance(raw_value, list) and all(isinstance(k, str) for k in raw_value):
        items = [k.strip().lower() for k in raw_value if k.strip()]
        return tuple(items)
    logger.warning(
        "Invalid '%s' value %r. Falling back to %s.",
        field_name,
        raw_value,
        list(default),
    )
    return default


def _validate_target_process_name(
    raw_value: Any,
    field_name: str = "target_process_name",
    default: str = DEFAULT_TARGET_PROCESS_NAME,
) -> str | None:
    """Validate a Windows process name (exe basename string, or null/empty to disable)."""
    if raw_value is _MISSING:
        return default
    if raw_value is None:
        return None
    if isinstance(raw_value, str):
        stripped = raw_value.strip()
        return stripped if stripped else None
    logger.warning(
        "Invalid '%s' value %r. Falling back to %r.",
        field_name,
        raw_value,
        default,
    )
    return default


def _validate_stop_shortcut(raw_value: Any) -> tuple[str, ...] | StopShortcutConfig:
    """Validate stop_shortcut as a hotkey chord list/string, null/[] to disable, or legacy object."""
    if raw_value is _MISSING:
        return ()
    if raw_value is None or raw_value == []:
        return ()

    if isinstance(raw_value, str):
        stripped = raw_value.strip()
        if not stripped:
            return ()
        items = [part.strip().lower() for part in stripped.split("+") if part.strip()]
        return tuple(items)

    if isinstance(raw_value, list) and all(isinstance(k, str) for k in raw_value):
        items = [k.strip().lower() for k in raw_value if k.strip()]
        return tuple(items)

    if not isinstance(raw_value, dict):
        logger.warning(
            "Invalid 'stop_shortcut' value %r (expected shortcut list/string, null, or object). Falling back to %s.",
            raw_value,
            list(DEFAULT_STOP_SHORTCUT),
        )
        return DEFAULT_STOP_SHORTCUT

    raw_key = raw_value.get("key", DEFAULT_STOP_SHORTCUT_KEY)
    if isinstance(raw_key, str) and raw_key.strip():
        key = raw_key.strip().lower()
    else:
        logger.warning(
            "Invalid 'stop_shortcut.key' value %r. Falling back to %r.",
            raw_key,
            DEFAULT_STOP_SHORTCUT_KEY,
        )
        key = DEFAULT_STOP_SHORTCUT_KEY

    presses = _validate_int(
        "stop_shortcut.presses",
        raw_value.get("presses"),
        DEFAULT_STOP_SHORTCUT_PRESSES,
        min_value=1,
        max_value=5,
    )
    interval_ms = _validate_int(
        "stop_shortcut.interval_ms",
        raw_value.get("interval_ms"),
        DEFAULT_STOP_SHORTCUT_INTERVAL_MS,
        min_value=10,
        max_value=5000,
    )
    return StopShortcutConfig(key=key, presses=presses, interval_ms=interval_ms)


def _validate_audio_device(raw_value: Any) -> int | str | None:
    """Validate audio_device (null for default, device index int, or name substring)."""
    if raw_value is None:
        return None
    if isinstance(raw_value, bool):
        logger.warning(
            "Invalid 'audio_device' value %r. Falling back to system default.",
            raw_value,
        )
        return None
    if isinstance(raw_value, int) and raw_value >= 0:
        return raw_value
    if isinstance(raw_value, str) and raw_value.strip():
        return raw_value.strip()
    logger.warning(
        "Invalid 'audio_device' value %r. Falling back to system default.",
        raw_value,
    )
    return None


def validate_config_dict(raw: dict[str, Any]) -> AppConfig:
    """Parse and strictly validate a raw dictionary into an AppConfig."""
    if not isinstance(raw, dict):
        logger.warning("config.json root must be a JSON object. Using defaults.")
        return AppConfig()

    wake_word = _validate_closed_choice(
        "wake_word",
        raw.get("wake_word", _MISSING),
        ALLOWED_WAKE_WORDS,
        DEFAULT_WAKE_WORD,
    )
    stop_word = _validate_closed_choice(
        "stop_word",
        raw.get("stop_word", _MISSING),
        ALLOWED_STOP_WORDS,
        DEFAULT_STOP_WORD,
    )
    stop_mode = _validate_closed_choice(
        "stop_mode",
        raw.get("stop_mode", _MISSING),
        ALLOWED_STOP_MODES,
        DEFAULT_STOP_MODE,
    )
    launch_mode = _validate_closed_choice(
        "launch_mode",
        raw.get("launch_mode", _MISSING),
        ALLOWED_LAUNCH_MODES,
        DEFAULT_LAUNCH_MODE,
    )
    raw_launch_target = raw.get("skydive_launch_target", _MISSING)
    if raw_launch_target is _MISSING:
        skydive_launch_target = DEFAULT_SKYDIVE_LAUNCH_TARGET
    elif isinstance(raw_launch_target, str) and raw_launch_target.strip():
        skydive_launch_target = raw_launch_target.strip()
    else:
        logger.warning(
            "Invalid 'skydive_launch_target' value %r. Falling back to default %r.",
            raw_launch_target,
            DEFAULT_SKYDIVE_LAUNCH_TARGET,
        )
        skydive_launch_target = DEFAULT_SKYDIVE_LAUNCH_TARGET
    activate_shortcut = _validate_activate_shortcut(raw.get("activate_shortcut"))
    voice_toggle_shortcut = _validate_optional_shortcut(
        "voice_toggle_shortcut",
        raw.get("voice_toggle_shortcut", _MISSING),
        DEFAULT_VOICE_TOGGLE_SHORTCUT,
    )
    voice_toggle_delay_ms = _validate_int(
        "voice_toggle_delay_ms",
        raw.get("voice_toggle_delay_ms"),
        DEFAULT_VOICE_TOGGLE_DELAY_MS,
        min_value=0,
        max_value=5000,
    )
    raw_auto_continue = raw.get(
        "auto_continue_trial_pill", DEFAULT_AUTO_CONTINUE_TRIAL_PILL
    )
    if isinstance(raw_auto_continue, bool):
        auto_continue_trial_pill = raw_auto_continue
    else:
        logger.warning(
            "Invalid 'auto_continue_trial_pill' value %r (expected boolean). Falling back to %s.",
            raw_auto_continue,
            DEFAULT_AUTO_CONTINUE_TRIAL_PILL,
        )
        auto_continue_trial_pill = DEFAULT_AUTO_CONTINUE_TRIAL_PILL
    target_process_name = _validate_target_process_name(
        raw.get("target_process_name", _MISSING),
        field_name="target_process_name",
        default=DEFAULT_TARGET_PROCESS_NAME,
    )
    skydive_process_name = _validate_target_process_name(
        raw.get("skydive_process_name", _MISSING),
        field_name="skydive_process_name",
        default=DEFAULT_SKYDIVE_PROCESS_NAME,
    )
    raw_require = raw.get("require_target_process", DEFAULT_REQUIRE_TARGET_PROCESS)
    if isinstance(raw_require, bool):
        require_target_process = raw_require
    else:
        logger.warning(
            "Invalid 'require_target_process' value %r (expected boolean). Falling back to %s.",
            raw_require,
            DEFAULT_REQUIRE_TARGET_PROCESS,
        )
        require_target_process = DEFAULT_REQUIRE_TARGET_PROCESS
    raw_close_via = raw.get("close_via_window", DEFAULT_CLOSE_VIA_WINDOW)
    if isinstance(raw_close_via, bool):
        close_via_window = raw_close_via
    else:
        logger.warning(
            "Invalid 'close_via_window' value %r (expected boolean). Falling back to %s.",
            raw_close_via,
            DEFAULT_CLOSE_VIA_WINDOW,
        )
        close_via_window = DEFAULT_CLOSE_VIA_WINDOW
    raw_force_close = raw.get("force_close_on_timeout", DEFAULT_FORCE_CLOSE_ON_TIMEOUT)
    if isinstance(raw_force_close, bool):
        force_close_on_timeout = raw_force_close
    else:
        logger.warning(
            "Invalid 'force_close_on_timeout' value %r (expected boolean). Falling back to %s.",
            raw_force_close,
            DEFAULT_FORCE_CLOSE_ON_TIMEOUT,
        )
        force_close_on_timeout = DEFAULT_FORCE_CLOSE_ON_TIMEOUT
    stop_shortcut = _validate_stop_shortcut(raw.get("stop_shortcut", _MISSING))
    initial_grace = _validate_float(
        "initial_grace_seconds",
        raw.get("initial_grace_seconds"),
        DEFAULT_INITIAL_GRACE_SECONDS,
        min_value=0.5,
        max_value=300.0,
    )
    silence_timeout = _validate_float(
        "silence_timeout_seconds",
        raw.get("silence_timeout_seconds"),
        DEFAULT_SILENCE_TIMEOUT_SECONDS,
        min_value=0.3,
        max_value=300.0,
    )
    silence_rms = _validate_float(
        "silence_rms_threshold",
        raw.get("silence_rms_threshold"),
        DEFAULT_SILENCE_RMS_THRESHOLD,
        min_value=10.0,
        max_value=32767.0,
    )
    cooldown = _validate_float(
        "cooldown_seconds",
        raw.get("cooldown_seconds"),
        DEFAULT_COOLDOWN_SECONDS,
        min_value=0.0,
        max_value=30.0,
    )
    max_listen = _validate_float(
        "max_listen_seconds",
        raw.get("max_listen_seconds"),
        DEFAULT_MAX_LISTEN_SECONDS,
        min_value=0.0,
        max_value=600.0,
    )
    audio_device = _validate_audio_device(raw.get("audio_device"))
    sample_rate = _validate_int(
        "sample_rate",
        raw.get("sample_rate"),
        DEFAULT_SAMPLE_RATE,
        min_value=8000,
        max_value=48000,
    )

    raw_feedback = raw.get("sound_feedback", DEFAULT_SOUND_FEEDBACK)
    if isinstance(raw_feedback, bool):
        sound_feedback = raw_feedback
    else:
        logger.warning(
            "Invalid 'sound_feedback' value %r (expected boolean). Falling back to %s.",
            raw_feedback,
            DEFAULT_SOUND_FEEDBACK,
        )
        sound_feedback = DEFAULT_SOUND_FEEDBACK

    return AppConfig(
        wake_word=wake_word,
        stop_word=stop_word,
        stop_mode=stop_mode,
        launch_mode=launch_mode,
        skydive_launch_target=skydive_launch_target,
        activate_shortcut=activate_shortcut,
        voice_toggle_shortcut=voice_toggle_shortcut,
        voice_toggle_delay_ms=voice_toggle_delay_ms,
        auto_continue_trial_pill=auto_continue_trial_pill,
        target_process_name=target_process_name,
        skydive_process_name=skydive_process_name,
        require_target_process=require_target_process,
        close_via_window=close_via_window,
        force_close_on_timeout=force_close_on_timeout,
        stop_shortcut=stop_shortcut,
        initial_grace_seconds=initial_grace,
        silence_timeout_seconds=silence_timeout,
        silence_rms_threshold=silence_rms,
        cooldown_seconds=cooldown,
        max_listen_seconds=max_listen,
        audio_device=audio_device,
        sample_rate=sample_rate,
        sound_feedback=sound_feedback,
    )


def save_config(config: AppConfig, path: Path | None = None) -> None:
    """Write config.json atomically so manual edits or crashes never corrupt the file."""
    target = path or get_config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_suffix(".json.tmp")
    payload = json.dumps(config.to_dict(), indent=2) + "\n"
    tmp_path.write_text(payload, encoding="utf-8")
    os.replace(tmp_path, target)


def load_config(path: Path | None = None, create_if_missing: bool = True) -> AppConfig:
    """Load and validate config.json, creating defaults if missing."""
    target = path or get_config_path()
    if not target.exists():
        default_cfg = AppConfig()
        if create_if_missing:
            try:
                save_config(default_cfg, target)
                logger.info("Created default configuration file at %s", target)
            except OSError as exc:
                logger.warning("Could not write default config.json: %s", exc)
        return default_cfg

    try:
        raw_text = target.read_text(encoding="utf-8")
        raw_data = json.loads(raw_text)
    except (OSError, json.JSONDecodeError) as exc:
        logger.error(
            "Failed to read/parse %s (%s). Using default configuration in memory.",
            target,
            exc,
        )
        return AppConfig()

    return validate_config_dict(raw_data)


ConfigListener = Callable[[AppConfig], None]


class ConfigManager:
    """Thread-safe configuration holder with file-save auto-reload and tray update helpers."""

    def __init__(self, path: Path | None = None) -> None:
        self.path: Path = path or get_config_path()
        self._lock = threading.RLock()
        self._listeners: list[ConfigListener] = []
        self._config: AppConfig = load_config(self.path, create_if_missing=True)
        self._last_signature: tuple[int, int] | None = self._read_file_signature()
        self._watch_thread: threading.Thread | None = None

    def _read_file_signature(self) -> tuple[int, int] | None:
        try:
            stat = self.path.stat()
            return (stat.st_mtime_ns, stat.st_size)
        except OSError:
            return None

    def get(self) -> AppConfig:
        with self._lock:
            return self._config

    def add_listener(self, callback: ConfigListener) -> None:
        with self._lock:
            if callback not in self._listeners:
                self._listeners.append(callback)

    def _notify_listeners(self, config: AppConfig) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener(config)
            except Exception:
                logger.exception("Error while notifying config listener")

    def _replace_and_save(self, new_config: AppConfig) -> AppConfig:
        with self._lock:
            self._config = new_config
            try:
                save_config(new_config, self.path)
                self._last_signature = self._read_file_signature()
            except OSError as exc:
                logger.error("Failed to persist config.json: %s", exc)
        self._notify_listeners(new_config)
        return new_config

    def set_wake_word(self, word: str) -> AppConfig:
        """Select a wake word strictly from ALLOWED_WAKE_WORDS and persist."""
        if word not in ALLOWED_WAKE_WORDS:
            logger.warning(
                "Rejected wake word %r outside ALLOWED_WAKE_WORDS. Keeping current.",
                word,
            )
            return self.get()
        current = self.get()
        if current.wake_word == word:
            return current
        logger.info("Wake word updated to %r", word)
        return self._replace_and_save(replace(current, wake_word=word))

    def set_stop_word(self, word: str) -> AppConfig:
        """Select a stop word strictly from ALLOWED_STOP_WORDS and persist."""
        if word not in ALLOWED_STOP_WORDS:
            logger.warning(
                "Rejected stop word %r outside ALLOWED_STOP_WORDS. Keeping current.",
                word,
            )
            return self.get()
        current = self.get()
        if current.stop_word == word:
            return current
        logger.info("Stop word updated to %r", word)
        return self._replace_and_save(replace(current, stop_word=word))

    def set_stop_mode(self, mode: str) -> AppConfig:
        """Select a stop mode strictly from ALLOWED_STOP_MODES and persist."""
        if mode not in ALLOWED_STOP_MODES:
            logger.warning(
                "Rejected stop mode %r outside ALLOWED_STOP_MODES. Keeping current.",
                mode,
            )
            return self.get()
        current = self.get()
        if current.stop_mode == mode:
            return current
        logger.info("Stop mode updated to %r", mode)
        return self._replace_and_save(replace(current, stop_mode=mode))

    def set_voice_toggle_shortcut(self, shortcut: tuple[str, ...]) -> AppConfig:
        """Update the voice-mode toggle shortcut chord (or () to disable) and persist."""
        normalized = tuple(k.strip().lower() for k in shortcut if k.strip())
        current = self.get()
        if current.voice_toggle_shortcut == normalized:
            return current
        logger.info(
            "Voice toggle shortcut updated to %s",
            "+".join(normalized) if normalized else "(disabled)",
        )
        return self._replace_and_save(replace(current, voice_toggle_shortcut=normalized))

    def update_config(self, updates: dict[str, Any]) -> AppConfig:
        """Merge partial updates, strictly validate via validate_config_dict, persist, and notify."""
        current = self.get()
        merged = current.to_dict()
        merged.update(updates)
        validated = validate_config_dict(merged)
        if validated == current:
            return current
        logger.info(
            "Configuration updated (wake=%r, stop=%r, mode=%r, voice_shortcut=%s, grace=%.1fs, silence=%.1fs)",
            validated.wake_word,
            validated.stop_word,
            validated.stop_mode,
            "+".join(validated.voice_toggle_shortcut)
            if validated.voice_toggle_shortcut
            else "none",
            validated.initial_grace_seconds,
            validated.silence_timeout_seconds,
        )
        return self._replace_and_save(validated)

    def reload_if_changed(self) -> bool:
        """Check if config.json changed on disk; validate and hot-reload if valid."""
        signature = self._read_file_signature()
        with self._lock:
            if signature is None or signature == self._last_signature:
                return False
            self._last_signature = signature

        try:
            raw_text = self.path.read_text(encoding="utf-8")
            raw_data = json.loads(raw_text)
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning(
                "Detected config.json edit but could not parse JSON (%s). Keeping previous active config.",
                exc,
            )
            return False

        validated = validate_config_dict(raw_data)
        with self._lock:
            changed = validated != self._config
            self._config = validated

        if changed:
            logger.info(
                "Hot-reloaded config.json (wake=%r, stop=%r, mode=%r, rms=%.1f, grace=%.1fs, silence=%.1fs)",
                validated.wake_word,
                validated.stop_word,
                validated.stop_mode,
                validated.silence_rms_threshold,
                validated.initial_grace_seconds,
                validated.silence_timeout_seconds,
            )
            self._notify_listeners(validated)
        return changed

    def start_watching(
        self,
        stop_event: threading.Event,
        interval_seconds: float = CONFIG_POLL_INTERVAL_SECONDS,
    ) -> None:
        """Start a lightweight background thread to auto-reload config.json on save."""
        if self._watch_thread and self._watch_thread.is_alive():
            return

        def _watch_loop() -> None:
            while not stop_event.wait(interval_seconds):
                try:
                    self.reload_if_changed()
                except Exception:
                    logger.exception("Unexpected error in config file watcher")

        self._watch_thread = threading.Thread(
            target=_watch_loop,
            name="config-watcher",
            daemon=True,
        )
        self._watch_thread.start()
