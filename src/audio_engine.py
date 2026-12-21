"""Real-time in-memory audio capture, disconnect recovery, and IDLE/LISTENING_COMMAND state machine."""

from __future__ import annotations

import logging
import queue
import threading
import time
from enum import Enum
from typing import Any, Callable

from src.actions import ActionDispatcher
from src.config import AppConfig
from src.constants import (
    AUDIO_FRAME_DURATION_SECONDS,
    MIC_OPEN_SETTLE_SECONDS,
    MIC_RECONNECT_INTERVAL_SECONDS,
    SKYDIVE_CLOSE_WAIT_SECONDS,
    SKYDIVE_LAUNCH_TIMEOUT_SECONDS,
    SKYDIVE_NOTICE_PILL_WAIT_SECONDS,
    SKYDIVE_POLL_ALIVE_INTERVAL_SECONDS,
    STREAM_STALL_TIMEOUT_SECONDS,
)
from src.recognizer import KeywordRecognizer
from src.vad import SilenceDetector, calculate_rms
from src.win_guard import (
    click_skydive_notice_continue,
    close_process_windows,
    find_skydive_notice_pill,
    focus_process_window,
    get_foreground_process_name,
    is_process_running,
    is_uipi_blocked,
    launch_skydive_target,
    terminate_process,
    wait_for_foreground_process,
    wait_for_process_exit,
    wait_for_process_window,
    wait_for_skydive_notice_pill,
)

logger = logging.getLogger(__name__)


class EngineState(Enum):
    """Operational states of the hang-glider audio engine."""

    LOADING = "loading"
    IDLE = "idle"
    LISTENING_COMMAND = "listening_command"
    PAUSED = "paused"
    RECONNECTING = "reconnecting"


StateChangeCallback = Callable[[EngineState, str | None], None]


def resolve_input_device(
    sd_module: Any, requested_device: int | str | None
) -> int | None:
    """Resolve config audio_device (None, index, or name substring) to a valid PortAudio device."""
    devices = sd_module.query_devices()

    if requested_device is None:
        default_in = sd_module.default.device[0]
        if isinstance(default_in, int) and default_in >= 0:
            if default_in < len(devices) and devices[default_in]["max_input_channels"] > 0:
                return default_in
        # Fallback: first device with input channels
        for idx, dev in enumerate(devices):
            if dev["max_input_channels"] > 0:
                return idx
        raise RuntimeError("No audio input devices found.")

    if isinstance(requested_device, int):
        if 0 <= requested_device < len(devices) and devices[requested_device]["max_input_channels"] > 0:
            return requested_device
        logger.warning(
            "Configured audio_device index %d is unavailable. Falling back to default microphone.",
            requested_device,
        )
        return resolve_input_device(sd_module, None)

    if isinstance(requested_device, str):
        needle = requested_device.lower()
        for idx, dev in enumerate(devices):
            if dev["max_input_channels"] > 0 and needle in dev["name"].lower():
                return idx
        logger.warning(
            "Configured audio_device %r not found. Falling back to default microphone.",
            requested_device,
        )
        return resolve_input_device(sd_module, None)

    return resolve_input_device(sd_module, None)


class AudioEngine:
    """Manages local microphone capture and the IDLE <-> LISTENING_COMMAND state machine.

    Privacy guarantee: audio frames remain strictly in memory and are discarded immediately
    after frame-by-frame recognition and RMS calculation.
    """

    def __init__(
        self,
        config: AppConfig,
        recognizer: KeywordRecognizer,
        actions: ActionDispatcher | None = None,
        on_state_change: StateChangeCallback | None = None,
        clock: Callable[[], float] = time.monotonic,
        is_process_running_fn: Callable[[str], bool] = is_process_running,
        wait_for_foreground_fn: Callable[[str, float], bool] = wait_for_foreground_process,
        get_foreground_fn: Callable[[], str | None] = get_foreground_process_name,
        wait_for_process_window_fn: Callable[[str, float], int | None] = wait_for_process_window,
        focus_process_window_fn: Callable[[str, int | None], bool] = focus_process_window,
        close_process_windows_fn: Callable[[str], int] = close_process_windows,
        wait_for_process_exit_fn: Callable[[str, float], bool] = wait_for_process_exit,
        launch_skydive_fn: Callable[[str], bool] = launch_skydive_target,
        terminate_process_fn: Callable[[str], int] = terminate_process,
        is_uipi_blocked_fn: Callable[[str], bool] = is_uipi_blocked,
        on_uipi_blocked: Callable[[str], None] | None = None,
        find_notice_pill_fn: Callable[[str], Any] = find_skydive_notice_pill,
        wait_for_notice_pill_fn: Callable[[str, float], Any] = wait_for_skydive_notice_pill,
        click_notice_continue_fn: Callable[[str, Any], bool] = click_skydive_notice_continue,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._lock = threading.RLock()
        self._config = config
        self._recognizer = recognizer
        self._actions = actions or ActionDispatcher()
        self._on_state_change = on_state_change
        self._clock = clock
        self._is_process_running = is_process_running_fn
        self._wait_for_foreground = wait_for_foreground_fn
        self._get_foreground = get_foreground_fn
        self._wait_for_process_window = wait_for_process_window_fn
        self._focus_process_window = focus_process_window_fn
        self._close_process_windows = close_process_windows_fn
        self._wait_for_process_exit = wait_for_process_exit_fn
        self._launch_skydive = launch_skydive_fn
        self._terminate_process = terminate_process_fn
        self._is_uipi_blocked = is_uipi_blocked_fn
        self._on_uipi_blocked = on_uipi_blocked
        self._find_notice_pill = find_notice_pill_fn
        self._wait_for_notice_pill = wait_for_notice_pill_fn
        self._click_notice_continue = click_notice_continue_fn
        self._uipi_notified: bool = False
        self._sleep = sleep_fn

        self._silence_detector = SilenceDetector(
            initial_grace_seconds=config.initial_grace_seconds,
            silence_timeout_seconds=config.silence_timeout_seconds,
            rms_threshold=config.silence_rms_threshold,
            max_listen_seconds=config.max_listen_seconds,
        )

        self._state: EngineState = EngineState.IDLE
        self._status_detail: str | None = None
        self._cooldown_until: float = 0.0
        self._listening_started_at: float = 0.0
        self._last_alive_check_at: float = 0.0

        self._audio_queue: queue.Queue[bytes] = queue.Queue(maxsize=40)
        self._stop_event = threading.Event()
        self._paused_event = threading.Event()
        self._restart_stream_event = threading.Event()
        self._worker_thread: threading.Thread | None = None

    @property
    def state(self) -> EngineState:
        with self._lock:
            return self._state

    @property
    def is_paused(self) -> bool:
        return self._paused_event.is_set()

    def _set_state(self, new_state: EngineState, detail: str | None = None) -> None:
        callback: StateChangeCallback | None = None
        with self._lock:
            if new_state == self._state and detail == self._status_detail:
                return
            self._state = new_state
            self._status_detail = detail
            callback = self._on_state_change
        if callback is not None:
            try:
                callback(new_state, detail)
            except Exception:
                logger.exception("Error inside state change callback")

    def _drain_audio_queue(self) -> None:
        while True:
            try:
                self._audio_queue.get_nowait()
            except queue.Empty:
                break

    def apply_config(self, new_config: AppConfig) -> None:
        """Hot-reload configuration values without restarting the application."""
        with self._lock:
            old_config = self._config
            self._config = new_config

            self._recognizer.set_wake_word(new_config.wake_word)
            self._recognizer.set_stop_word(new_config.stop_word)
            if new_config.sample_rate != old_config.sample_rate:
                self._recognizer.set_sample_rate(new_config.sample_rate)

            self._silence_detector.update_parameters(
                initial_grace_seconds=new_config.initial_grace_seconds,
                silence_timeout_seconds=new_config.silence_timeout_seconds,
                rms_threshold=new_config.silence_rms_threshold,
                max_listen_seconds=new_config.max_listen_seconds,
            )

            needs_stream_restart = (
                new_config.audio_device != old_config.audio_device
                or new_config.sample_rate != old_config.sample_rate
            )

        if needs_stream_restart:
            logger.info("Audio device or sample rate changed; restarting microphone stream.")
            self._restart_stream_event.set()

    def pause(self) -> None:
        """Pause background listening and release the microphone cleanly."""
        if self._paused_event.is_set():
            return
        self._paused_event.set()
        with self._lock:
            self._recognizer.reset_all()
            self._cooldown_until = 0.0
        self._drain_audio_queue()
        self._set_state(EngineState.PAUSED)
        logger.info("Listening paused by user.")

    def resume(self) -> None:
        """Resume listening in IDLE state."""
        if not self._paused_event.is_set():
            return
        with self._lock:
            self._recognizer.reset_all()
            self._cooldown_until = 0.0
        self._drain_audio_queue()
        self._paused_event.clear()
        self._set_state(EngineState.IDLE)
        logger.info("Listening resumed by user.")

    def toggle_pause(self) -> bool:
        """Toggle paused state and return True if now paused."""
        if self.is_paused:
            self.resume()
            return False
        self.pause()
        return True

    def start(self) -> None:
        """Start the background audio capture and state-machine thread."""
        if self._worker_thread and self._worker_thread.is_alive():
            return
        self._stop_event.clear()
        if not self._paused_event.is_set():
            self._set_state(EngineState.IDLE)
        self._worker_thread = threading.Thread(
            target=self._run_capture_loop,
            name="audio-engine",
            daemon=True,
        )
        self._worker_thread.start()
        logger.info("Audio engine started.")

    def stop(self, timeout: float = 3.0) -> None:
        """Stop audio capture gracefully and wait for the worker thread."""
        self._stop_event.set()
        self._restart_stream_event.set()
        if self._worker_thread and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=timeout)
        self._drain_audio_queue()
        logger.info("Audio engine stopped.")

    def process_audio_frame(
        self, pcm_bytes: bytes, now: float | None = None
    ) -> None:
        """Process a single in-memory PCM audio frame through the two-state machine."""
        if not pcm_bytes or self._paused_event.is_set():
            return

        is_live_clock = now is None
        current_time = self._clock() if is_live_clock else now
        with self._lock:
            state = self._state
            cfg = self._config

        if state == EngineState.IDLE:
            if current_time < self._cooldown_until:
                return
            if self._recognizer.process_wake_frame(pcm_bytes):
                self._enter_listening_command(
                    cfg, current_time, is_live_clock=is_live_clock
                )
            return

        if state == EngineState.LISTENING_COMMAND:
            if (
                cfg.skydive_process_name
                and (current_time - self._listening_started_at) >= 2.5
                and (current_time - self._last_alive_check_at)
                >= SKYDIVE_POLL_ALIVE_INTERVAL_SECONDS
            ):
                self._last_alive_check_at = current_time
                if not self._is_process_running(cfg.skydive_process_name):
                    logger.info(
                        "%s was closed externally; returning to IDLE.",
                        cfg.skydive_process_name,
                    )
                    self._recognizer.reset_all()
                    self._drain_audio_queue()
                    with self._lock:
                        self._cooldown_until = current_time + 1.0
                    self._set_state(EngineState.IDLE)
                    return

            use_keyword = cfg.stop_mode in ("keyword", "both")
            use_silence = cfg.stop_mode in ("auto_silence", "both")

            if use_keyword and self._recognizer.process_stop_frame(pcm_bytes):
                self._exit_listening_command(
                    cfg, reason=f"stop_word ({cfg.stop_word})", now=current_time
                )
                return

            if use_silence:
                rms = calculate_rms(pcm_bytes)
                decision = self._silence_detector.evaluate(rms, current_time)
                if decision.should_stop:
                    self._exit_listening_command(
                        cfg,
                        reason=decision.reason or "auto_silence",
                        now=current_time,
                    )
                    return

    def _enter_listening_command(
        self, cfg: AppConfig, now: float, is_live_clock: bool = False
    ) -> None:
        if (
            cfg.launch_mode == "shortcut"
            and cfg.require_target_process
            and cfg.target_process_name
            and not self._is_process_running(cfg.target_process_name)
        ):
            logger.warning(
                "Wake word %r ignored because %s is not running.",
                cfg.wake_word,
                cfg.target_process_name,
            )
            self._recognizer.reset_all()
            self._drain_audio_queue()
            with self._lock:
                self._cooldown_until = now + 1.0
            return

        logger.info(
            "Wake word %r detected -> opening Skydive (launch_mode=%s, stop_mode=%s)",
            cfg.wake_word,
            cfg.launch_mode,
            cfg.stop_mode,
        )
        self._recognizer.reset_all()
        self._drain_audio_queue()

        skydive_proc = cfg.skydive_process_name
        already_open = bool(skydive_proc and self._is_process_running(skydive_proc))
        if already_open:
            logger.info(
                "%s is already running; skipping launch to avoid toggling it closed.",
                skydive_proc,
            )
        elif cfg.launch_mode == "executable":
            launched = self._launch_skydive(cfg.skydive_launch_target)
            if not launched:
                logger.error(
                    "Failed to launch Skydive target %r; staying in IDLE.",
                    cfg.skydive_launch_target,
                )
                with self._lock:
                    self._cooldown_until = now + 1.0
                return
        else:
            self._actions.send_activate_shortcut(cfg.activate_shortcut)

        hwnd: int | None = None
        if skydive_proc:
            hwnd = self._wait_for_process_window(
                skydive_proc, SKYDIVE_LAUNCH_TIMEOUT_SECONDS
            )

        if cfg.voice_toggle_shortcut:
            if skydive_proc and self._is_uipi_blocked(skydive_proc):
                logger.warning(
                    "Windows UIPI is blocking %s to %s (target runs elevated). "
                    "Right-click Hang Glider -> 'Restart as Administrator' so Skydive "
                    "receives the microphone shortcut.",
                    "+".join(cfg.voice_toggle_shortcut),
                    skydive_proc,
                )
                if self._on_uipi_blocked is not None and not self._uipi_notified:
                    self._uipi_notified = True
                    try:
                        self._on_uipi_blocked(skydive_proc)
                    except Exception:
                        logger.exception("Error inside on_uipi_blocked callback")

            if cfg.voice_toggle_delay_ms > 0:
                delay_ms = (
                    min(cfg.voice_toggle_delay_ms, 200)
                    if already_open
                    else cfg.voice_toggle_delay_ms
                )
                self._sleep(delay_ms / 1000.0)

            allowed_fg = {
                name.strip().lower()
                for name in (skydive_proc, cfg.target_process_name)
                if name and name.strip()
            }
            if skydive_proc or cfg.target_process_name:
                fg = self._get_foreground()
                if fg is None or fg.strip().lower() not in allowed_fg:
                    if skydive_proc:
                        self._focus_process_window(skydive_proc, hwnd)
                    elif cfg.target_process_name:
                        self._wait_for_foreground(cfg.target_process_name, 0.8)
                    fg = self._get_foreground()

                if fg is not None and fg.strip().lower() in allowed_fg:
                    had_pill_before = bool(
                        cfg.auto_continue_trial_pill
                        and skydive_proc
                        and self._find_notice_pill(skydive_proc) is not None
                    )
                    self._actions.send_voice_toggle_shortcut(
                        cfg.voice_toggle_shortcut
                    )
                    logger.info(
                        "Sent voice toggle shortcut %s to %s.",
                        "+".join(cfg.voice_toggle_shortcut),
                        fg,
                    )
                    if (
                        cfg.auto_continue_trial_pill
                        and skydive_proc
                        and not had_pill_before
                    ):
                        pill = self._wait_for_notice_pill(
                            skydive_proc, SKYDIVE_NOTICE_PILL_WAIT_SECONDS
                        )
                        if pill is not None:
                            if self._click_notice_continue(skydive_proc, pill):
                                self._sleep(0.35)
                else:
                    expected = ", ".join(
                        p for p in (skydive_proc, cfg.target_process_name) if p
                    )
                    logger.warning(
                        "Skipped voice toggle shortcut %s: foreground is %r (expected %s).",
                        "+".join(cfg.voice_toggle_shortcut),
                        fg,
                        expected,
                    )
            else:
                self._actions.send_voice_toggle_shortcut(cfg.voice_toggle_shortcut)
                logger.info(
                    "Sent voice toggle shortcut %s (process targeting disabled).",
                    "+".join(cfg.voice_toggle_shortcut),
                )

        self._actions.play_start_tone(cfg.sound_feedback)
        self._recognizer.reset_all()
        self._drain_audio_queue()
        effective_now = self._clock() if is_live_clock else now
        with self._lock:
            self._silence_detector.start(effective_now)
            self._listening_started_at = effective_now
            self._last_alive_check_at = effective_now
        self._set_state(EngineState.LISTENING_COMMAND)

    def _exit_listening_command(
        self, cfg: AppConfig, reason: str, now: float
    ) -> None:
        skydive_proc = cfg.skydive_process_name
        if skydive_proc and not self._is_process_running(skydive_proc):
            logger.info(
                "Skydive (%s) is already closed; returning to IDLE (reason=%s).",
                skydive_proc,
                reason,
            )
        else:
            logger.info("Closing Skydive (reason=%s)", reason)
            closed = False
            if cfg.close_via_window and skydive_proc:
                posted = self._close_process_windows(skydive_proc)
                if posted > 0 and self._wait_for_process_exit(
                    skydive_proc, SKYDIVE_CLOSE_WAIT_SECONDS
                ):
                    closed = True
                    logger.info("Closed %s cleanly via WM_CLOSE.", skydive_proc)

            if not closed and cfg.force_close_on_timeout and skydive_proc:
                killed = self._terminate_process(skydive_proc)
                if killed > 0 and self._wait_for_process_exit(skydive_proc, 0.5):
                    closed = True
                    logger.info(
                        "Closed %s via process termination fallback (pids=%d).",
                        skydive_proc,
                        killed,
                    )

            if not closed and cfg.stop_shortcut:
                can_send_fallback = (
                    not cfg.require_target_process
                    or not cfg.target_process_name
                    or self._is_process_running(cfg.target_process_name)
                )
                if can_send_fallback:
                    self._actions.send_stop_shortcut(cfg.stop_shortcut)
                else:
                    logger.info(
                        "Skipping close shortcut fallback because %s is not running.",
                        cfg.target_process_name,
                    )
            self._actions.play_stop_tone(cfg.sound_feedback)

        self._recognizer.reset_all()
        self._drain_audio_queue()
        with self._lock:
            self._cooldown_until = now + cfg.cooldown_seconds
        self._set_state(EngineState.IDLE)

    def _run_capture_loop(self) -> None:
        import sounddevice as sd

        while not self._stop_event.is_set():
            if self._paused_event.is_set():
                self._stop_event.wait(0.2)
                continue

            self._restart_stream_event.clear()
            with self._lock:
                cfg = self._config
                sample_rate = cfg.sample_rate
                requested_device = cfg.audio_device

            blocksize = max(160, int(sample_rate * AUDIO_FRAME_DURATION_SECONDS))

            def _audio_callback(
                indata: bytes, frames: int, time_info: Any, status: Any
            ) -> None:
                if status:
                    logger.debug("sounddevice stream status: %s", status)
                if self._paused_event.is_set() or self._stop_event.is_set():
                    return
                raw_chunk = bytes(indata)
                try:
                    self._audio_queue.put_nowait(raw_chunk)
                except queue.Full:
                    # Drop oldest frame so recognition stays real-time without growing lag
                    try:
                        self._audio_queue.get_nowait()
                    except queue.Empty:
                        pass
                    try:
                        self._audio_queue.put_nowait(raw_chunk)
                    except queue.Full:
                        pass

            try:
                device_index = resolve_input_device(sd, requested_device)
                device_info = sd.query_devices(device_index)
                logger.info(
                    "Opening microphone [%s] %s at %d Hz",
                    device_index,
                    device_info["name"],
                    sample_rate,
                )

                self._drain_audio_queue()
                self._recognizer.reset_all()

                with sd.RawInputStream(
                    samplerate=sample_rate,
                    blocksize=blocksize,
                    device=device_index,
                    channels=1,
                    dtype="int16",
                    callback=_audio_callback,
                ) as stream:
                    if not self._paused_event.is_set():
                        # Brief settle guard so USB mic-open pops or tray-click noise
                        # right after opening/resuming cannot trigger a false wake.
                        with self._lock:
                            self._cooldown_until = max(
                                self._cooldown_until,
                                self._clock() + MIC_OPEN_SETTLE_SECONDS,
                            )
                        self._set_state(EngineState.IDLE)

                    last_frame_at = self._clock()

                    while (
                        not self._stop_event.is_set()
                        and not self._paused_event.is_set()
                        and not self._restart_stream_event.is_set()
                    ):
                        if not stream.active:
                            raise sd.PortAudioError(
                                "Microphone stream became inactive."
                            )

                        try:
                            pcm_bytes = self._audio_queue.get(timeout=0.25)
                        except queue.Empty:
                            if (
                                self._clock() - last_frame_at
                                >= STREAM_STALL_TIMEOUT_SECONDS
                            ):
                                raise sd.PortAudioError(
                                    "Audio stream stalled (microphone disconnected or suspended)."
                                )
                            continue

                        last_frame_at = self._clock()
                        self.process_audio_frame(pcm_bytes)

            except Exception as exc:
                if self._stop_event.is_set() or self._paused_event.is_set():
                    continue
                logger.warning(
                    "Microphone error (%s). Reconnecting in %.1f s...",
                    exc,
                    MIC_RECONNECT_INTERVAL_SECONDS,
                )
                self._set_state(EngineState.RECONNECTING, detail="Microphone disconnected")
                self._reinitialize_portaudio(sd)
                self._stop_event.wait(MIC_RECONNECT_INTERVAL_SECONDS)

    @staticmethod
    def _reinitialize_portaudio(sd_module: Any) -> None:
        """Refresh PortAudio's cached Windows device table after a disconnect."""
        try:
            sd_module._terminate()
            sd_module._initialize()
        except Exception:
            logger.debug("PortAudio reinitialization raised an error", exc_info=True)
