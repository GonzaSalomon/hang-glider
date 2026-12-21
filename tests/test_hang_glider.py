"""Automated unit tests for config validation, VAD, recognizer, downloader, and state machine."""

from __future__ import annotations

import array
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import Any

from src.audio_engine import AudioEngine, EngineState
from src.config import (
    AppConfig,
    ConfigManager,
    StopShortcutConfig,
    load_config,
    save_config,
    validate_config_dict,
)
from src.constants import (
    ALLOWED_STOP_MODES,
    ALLOWED_STOP_WORDS,
    ALLOWED_WAKE_WORDS,
    DEFAULT_STOP_MODE,
    DEFAULT_STOP_WORD,
    DEFAULT_WAKE_WORD,
    VOICE_SHORTCUT_PRESETS,
)
from src.win_guard import (
    _compute_continue_button_point,
    _pick_skydive_notice_pill,
    is_uipi_blocked,
)
from src.model_downloader import ModelDownloadError, _safe_extract_zip, is_model_ready
from src.recognizer import (
    KeywordRecognizer,
    build_restricted_grammar,
    contains_exact_phrase,
)
from src.vad import SilenceDetector, calculate_rms


def make_pcm_frame(amplitude: int, samples: int = 800) -> bytes:
    """Create a 16-bit signed little-endian PCM frame of constant amplitude."""
    buf = array.array("h", [amplitude] * samples)
    return buf.tobytes()


class FakeKaldiRecognizer:
    """Scriptable stand-in for vosk.KaldiRecognizer."""

    def __init__(self, sample_rate: int, grammar_json: str) -> None:
        self.sample_rate = sample_rate
        self.grammar_json = grammar_json
        self.reset_count = 0
        self.queue: list[tuple[bool, str, list[dict[str, Any]] | None]] = []
        self._last_text = ""
        self._last_words: list[dict[str, Any]] | None = None

    def PushFinal(self, text: str, words: list[dict[str, Any]] | None = None) -> None:
        self.queue.append((True, text, words))

    def push(
        self,
        is_final: bool,
        text: str,
        words: list[dict[str, Any]] | None = None,
    ) -> None:
        self.queue.append((is_final, text, words))

    def AcceptWaveform(self, data: bytes) -> bool:
        if self.queue:
            is_final, text, words = self.queue.pop(0)
            self._last_text = text
            self._last_words = words
            return is_final
        self._last_text = ""
        self._last_words = None
        return False

    def Result(self) -> str:
        payload: dict[str, Any] = {"text": self._last_text}
        if self._last_words is not None:
            payload["result"] = self._last_words
        return json.dumps(payload)

    def PartialResult(self) -> str:
        return json.dumps({"partial": self._last_text})

    def Reset(self) -> None:
        self.reset_count += 1
        self._last_text = ""


class FakeActions:
    """Records shortcut and tone invocations without touching OS input/audio."""

    def __init__(self) -> None:
        self.activations: list[tuple[str, ...]] = []
        self.voice_toggles: list[tuple[str, ...]] = []
        self.stops: list[StopShortcutConfig] = []
        self.start_tones: list[bool] = []
        self.stop_tones: list[bool] = []

    def send_activate_shortcut(self, keys: tuple[str, ...]) -> None:
        self.activations.append(keys)

    def send_voice_toggle_shortcut(self, keys: tuple[str, ...]) -> None:
        self.voice_toggles.append(keys)

    def send_stop_shortcut(self, stop_cfg: StopShortcutConfig) -> None:
        self.stops.append(stop_cfg)

    def play_start_tone(self, enabled: bool = True) -> None:
        self.start_tones.append(enabled)

    def play_stop_tone(self, enabled: bool = True) -> None:
        self.stop_tones.append(enabled)


class TestConfigValidation(unittest.TestCase):
    def test_all_allowed_words_and_modes_are_accepted(self) -> None:
        for wake in ALLOWED_WAKE_WORDS:
            cfg = validate_config_dict({"wake_word": wake})
            self.assertEqual(cfg.wake_word, wake)
        for stop in ALLOWED_STOP_WORDS:
            cfg = validate_config_dict({"stop_word": stop})
            self.assertEqual(cfg.stop_word, stop)
        for mode in ALLOWED_STOP_MODES:
            cfg = validate_config_dict({"stop_mode": mode})
            self.assertEqual(cfg.stop_mode, mode)

    def test_arbitrary_words_log_warning_and_fall_back_to_defaults(self) -> None:
        with self.assertLogs("src.config", level="WARNING") as cm:
            cfg = validate_config_dict(
                {
                    "wake_word": "alexa",
                    "stop_word": "shut up",
                    "stop_mode": "telepathy",
                }
            )
        self.assertEqual(cfg.wake_word, DEFAULT_WAKE_WORD)
        self.assertEqual(cfg.stop_word, DEFAULT_STOP_WORD)
        self.assertEqual(cfg.stop_mode, DEFAULT_STOP_MODE)
        self.assertGreaterEqual(len(cm.output), 3)

    def test_non_string_and_out_of_range_values_fall_back(self) -> None:
        with self.assertLogs("src.config", level="WARNING"):
            cfg = validate_config_dict(
                {
                    "wake_word": None,
                    "stop_word": ["cancel"],
                    "initial_grace_seconds": -1.0,
                    "silence_timeout_seconds": 999.0,
                    "silence_rms_threshold": "loud",
                    "cooldown_seconds": -3.0,
                    "stop_shortcut": {"key": "", "presses": 0, "interval_ms": 1},
                }
            )
        self.assertEqual(cfg.wake_word, DEFAULT_WAKE_WORD)
        self.assertEqual(cfg.stop_word, DEFAULT_STOP_WORD)
        self.assertEqual(cfg.initial_grace_seconds, 7.0)
        self.assertEqual(cfg.silence_timeout_seconds, 7.0)
        self.assertEqual(cfg.silence_rms_threshold, 350.0)
        self.assertEqual(cfg.cooldown_seconds, 3.0)
        self.assertEqual(cfg.stop_shortcut, StopShortcutConfig("esc", 2, 150))

    def test_activate_shortcut_accepts_plus_string(self) -> None:
        cfg = validate_config_dict({"activate_shortcut": "Ctrl + Shift + Space"})
        self.assertEqual(cfg.activate_shortcut, ("ctrl", "shift", "space"))

    def test_silence_timeout_supports_longer_idle_windows_up_to_300s(self) -> None:
        cfg = validate_config_dict({"silence_timeout_seconds": 180.0})
        self.assertEqual(cfg.silence_timeout_seconds, 180.0)
        with self.assertLogs("src.config", level="WARNING"):
            fallback_cfg = validate_config_dict({"silence_timeout_seconds": 400.0})
        self.assertEqual(fallback_cfg.silence_timeout_seconds, 7.0)

    def test_voice_toggle_and_target_process_validation(self) -> None:
        # Default values
        default_cfg = validate_config_dict({})
        self.assertEqual(default_cfg.stop_mode, "both")
        self.assertEqual(default_cfg.launch_mode, "executable")
        self.assertEqual(
            default_cfg.skydive_launch_target,
            r"shell:AppsFolder\OpenAI.Codex_2p2nqsd0c76g0!Skydive",
        )
        self.assertEqual(default_cfg.initial_grace_seconds, 7.0)
        self.assertEqual(default_cfg.silence_timeout_seconds, 7.0)
        self.assertEqual(default_cfg.voice_toggle_shortcut, ("ctrl", "d"))
        self.assertEqual(default_cfg.voice_toggle_delay_ms, 1000)
        self.assertEqual(default_cfg.target_process_name, "ChatGPT.exe")
        self.assertEqual(default_cfg.skydive_process_name, "Skydive.exe")
        self.assertTrue(default_cfg.require_target_process)
        self.assertTrue(default_cfg.close_via_window)
        self.assertTrue(default_cfg.force_close_on_timeout)
        self.assertEqual(default_cfg.stop_shortcut, ())

        # String form
        str_cfg = validate_config_dict(
            {
                "launch_mode": "shortcut",
                "voice_toggle_shortcut": "Ctrl + D",
                "stop_shortcut": "Ctrl + Shift + Space",
            }
        )
        self.assertEqual(str_cfg.launch_mode, "shortcut")
        self.assertEqual(str_cfg.voice_toggle_shortcut, ("ctrl", "d"))
        self.assertEqual(str_cfg.stop_shortcut, ("ctrl", "shift", "space"))

        # Explicit disable via null or empty list
        self.assertEqual(
            validate_config_dict({"voice_toggle_shortcut": None}).voice_toggle_shortcut,
            (),
        )
        self.assertEqual(
            validate_config_dict({"voice_toggle_shortcut": []}).voice_toggle_shortcut,
            (),
        )
        self.assertEqual(
            validate_config_dict({"stop_shortcut": None}).stop_shortcut,
            (),
        )
        self.assertEqual(
            validate_config_dict({"stop_shortcut": []}).stop_shortcut,
            (),
        )
        self.assertIsNone(
            validate_config_dict({"target_process_name": None}).target_process_name
        )
        self.assertIsNone(
            validate_config_dict({"skydive_process_name": None}).skydive_process_name
        )

        # Invalid types warn and fall back to defaults
        with self.assertLogs("src.config", level="WARNING") as cm:
            bad_cfg = validate_config_dict(
                {
                    "launch_mode": "magic",
                    "skydive_launch_target": "",
                    "voice_toggle_shortcut": 123,
                    "voice_toggle_delay_ms": 9000,
                    "target_process_name": 999,
                    "skydive_process_name": 888,
                    "require_target_process": "yes",
                    "close_via_window": "no",
                    "force_close_on_timeout": "maybe",
                    "stop_shortcut": 42,
                }
            )
        self.assertEqual(bad_cfg.launch_mode, "executable")
        self.assertEqual(
            bad_cfg.skydive_launch_target,
            r"shell:AppsFolder\OpenAI.Codex_2p2nqsd0c76g0!Skydive",
        )
        self.assertEqual(bad_cfg.voice_toggle_shortcut, ("ctrl", "d"))
        self.assertEqual(bad_cfg.voice_toggle_delay_ms, 1000)
        self.assertEqual(bad_cfg.target_process_name, "ChatGPT.exe")
        self.assertEqual(bad_cfg.skydive_process_name, "Skydive.exe")
        self.assertTrue(bad_cfg.require_target_process)
        self.assertTrue(bad_cfg.close_via_window)
        self.assertTrue(bad_cfg.force_close_on_timeout)
        self.assertEqual(bad_cfg.stop_shortcut, ("ctrl", "shift", "space"))
        self.assertGreaterEqual(len(cm.output), 10)

    def test_config_manager_enforces_allowlist_and_hot_reloads(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            manager = ConfigManager(path=cfg_path)
            self.assertTrue(cfg_path.is_file())

            notified: list[AppConfig] = []
            manager.add_listener(notified.append)

            # Disallowed word via setter is ignored
            with self.assertLogs("src.config", level="WARNING"):
                manager.set_wake_word("hey siri")
            self.assertEqual(manager.get().wake_word, DEFAULT_WAKE_WORD)
            self.assertEqual(len(notified), 0)

            # Allowed word persists and notifies listeners
            manager.set_wake_word("jarvis")
            self.assertEqual(manager.get().wake_word, "jarvis")
            self.assertEqual(load_config(cfg_path).wake_word, "jarvis")
            self.assertEqual(len(notified), 1)

            # External edit with valid threshold + invalid stop word hot-reloads safely
            raw = manager.get().to_dict()
            raw["silence_rms_threshold"] = 520.0
            raw["stop_word"] = "arbitrary stop"
            cfg_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")

            with self.assertLogs("src.config", level="WARNING"):
                changed = manager.reload_if_changed()
            self.assertTrue(changed)
            self.assertEqual(manager.get().silence_rms_threshold, 520.0)
            self.assertEqual(manager.get().stop_word, DEFAULT_STOP_WORD)

            # Broken JSON edit keeps previous valid config active without crashing
            cfg_path.write_text("{ broken json", encoding="utf-8")
            with self.assertLogs("src.config", level="WARNING"):
                changed = manager.reload_if_changed()
            self.assertFalse(changed)
            self.assertEqual(manager.get().silence_rms_threshold, 520.0)


class TestSilenceDetector(unittest.TestCase):
    def test_calculate_rms_accuracy(self) -> None:
        self.assertEqual(calculate_rms(b""), 0.0)
        self.assertEqual(calculate_rms(make_pcm_frame(0)), 0.0)
        self.assertAlmostEqual(calculate_rms(make_pcm_frame(1000)), 1000.0, places=3)
        self.assertAlmostEqual(calculate_rms(make_pcm_frame(-750)), 750.0, places=3)

    def test_tone_guard_and_debounce_prevent_false_speech(self) -> None:
        vad = SilenceDetector(
            initial_grace_seconds=4.0,
            silence_timeout_seconds=2.5,
            rms_threshold=350.0,
            speech_debounce_seconds=0.15,
            tone_guard_seconds=0.30,
        )
        vad.start(now=10.0)

        # Loud beep during start-tone guard window (0.10 s) must be ignored
        dec = vad.evaluate(rms=2000.0, now=10.10)
        self.assertFalse(dec.should_stop)
        self.assertFalse(dec.speech_detected)

        # Single brief click (50 ms) after guard window must not set speech_detected
        vad.evaluate(rms=1200.0, now=11.00)
        dec = vad.evaluate(rms=50.0, now=11.05)
        self.assertFalse(dec.speech_detected)
        self.assertFalse(dec.should_stop)

        # Grace expires at t=14.0 with no speech -> auto-stop
        dec = vad.evaluate(rms=50.0, now=14.00)
        self.assertTrue(dec.should_stop)
        self.assertEqual(dec.reason, "grace_expired_no_speech")

    def test_speech_followed_by_continuous_silence_stops(self) -> None:
        vad = SilenceDetector(
            initial_grace_seconds=4.0,
            silence_timeout_seconds=2.5,
            rms_threshold=350.0,
            speech_debounce_seconds=0.15,
            tone_guard_seconds=0.30,
        )
        vad.start(now=0.0)

        # User starts speaking at t=1.0 s for 0.2 s -> speech_detected becomes True
        vad.evaluate(rms=800.0, now=1.00)
        dec = vad.evaluate(rms=900.0, now=1.15)
        self.assertTrue(dec.speech_detected)
        self.assertFalse(dec.should_stop)

        # Short pause (1.0 s < 2.5 s) then continues speaking -> resets silence timer
        vad.evaluate(rms=100.0, now=1.20)
        dec = vad.evaluate(rms=100.0, now=2.20)
        self.assertFalse(dec.should_stop)
        dec = vad.evaluate(rms=950.0, now=2.30)
        self.assertEqual(dec.silence_elapsed, 0.0)

        # User finishes speaking at t=2.50 -> continuous silence until t=5.00 (2.5 s)
        dec = vad.evaluate(rms=80.0, now=2.50)
        self.assertFalse(dec.should_stop)
        dec = vad.evaluate(rms=80.0, now=4.95)
        self.assertFalse(dec.should_stop)
        dec = vad.evaluate(rms=80.0, now=5.00)
        self.assertTrue(dec.should_stop)
        self.assertEqual(dec.reason, "silence_after_speech")

    def test_max_listen_timeout_triggers_safety_stop(self) -> None:
        vad = SilenceDetector(max_listen_seconds=10.0)
        vad.start(now=100.0)
        dec = vad.evaluate(rms=1500.0, now=110.0)
        self.assertTrue(dec.should_stop)
        self.assertEqual(dec.reason, "max_listen_timeout")


class TestRecognizer(unittest.TestCase):
    def test_restricted_grammar_and_phrase_boundaries(self) -> None:
        grammar = json.loads(build_restricted_grammar("skydive"))
        self.assertEqual(grammar[0], "skydive")
        self.assertEqual(grammar[-1], "[unk]")
        self.assertIn("sky", grammar)
        self.assertIn("side", grammar)
        self.assertTrue(contains_exact_phrase("skydive", "skydive"))
        self.assertTrue(contains_exact_phrase("[unk] stop sky", "stop sky"))
        self.assertFalse(contains_exact_phrase("stop [unk] sky", "stop sky"))
        self.assertFalse(contains_exact_phrase("[unk]", "skydive"))

    def test_final_result_confidence_filtering_and_hot_reload(self) -> None:
        created: list[FakeKaldiRecognizer] = []

        def factory(sample_rate: int, grammar_json: str) -> FakeKaldiRecognizer:
            rec = FakeKaldiRecognizer(sample_rate, grammar_json)
            created.append(rec)
            return rec

        recognizer = KeywordRecognizer(
            sample_rate=16000,
            wake_word="skydive",
            stop_word="stop sky",
            min_confidence=0.80,
            recognizer_factory=factory,
        )
        wake_rec, stop_rec = created[0], created[1]
        self.assertEqual(json.loads(wake_rec.grammar_json)[0], "skydive")
        self.assertEqual(json.loads(stop_rec.grammar_json)[0], "stop sky")

        # Unstable partials must NEVER trigger false positives
        wake_rec.push(False, "skydive")
        wake_rec.push(False, "skydive")
        self.assertFalse(recognizer.process_wake_frame(make_pcm_frame(500)))
        self.assertFalse(recognizer.process_wake_frame(make_pcm_frame(500)))

        # Low-confidence finalized result must be rejected
        wake_rec.push(True, "skydive", [{"word": "skydive", "conf": 0.45}])
        self.assertFalse(recognizer.process_wake_frame(make_pcm_frame(500)))

        # High-confidence finalized result triggers cleanly
        wake_rec.push(True, "skydive", [{"word": "skydive", "conf": 0.96}])
        self.assertTrue(recognizer.process_wake_frame(make_pcm_frame(500)))

        # Multi-word stop phrase with high confidence triggers cleanly
        stop_rec.push(
            True,
            "[unk] stop sky",
            [
                {"word": "[unk]", "conf": 1.0},
                {"word": "stop", "conf": 0.95},
                {"word": "sky", "conf": 0.92},
            ],
        )
        self.assertTrue(recognizer.process_stop_frame(make_pcm_frame(500)))

        # Hot-reload swaps grammar cleanly and rejects disallowed words
        recognizer.set_wake_word("jarvis")
        self.assertEqual(recognizer.wake_word, "jarvis")
        self.assertEqual(json.loads(created[-1].grammar_json)[0], "jarvis")

        with self.assertLogs("src.recognizer", level="WARNING"):
            recognizer.set_wake_word("unauthorized")
        self.assertEqual(recognizer.wake_word, "jarvis")


class TestAudioEngineStateMachine(unittest.TestCase):
    def _build_engine(
        self,
        stop_mode: str = "both",
        launch_mode: str = "executable",
        cooldown_seconds: float = 3.0,
        target_running: bool = True,
        skydive_running_seq: list[bool] | None = None,
        foreground_process: str | None = "Skydive.exe",
        focus_sets_fg: bool = True,
        launch_ok: bool = True,
        wm_close_count: int = 1,
        wm_close_exits: bool = False,
        terminate_count: int = 1,
        force_close_on_timeout: bool = True,
        stop_shortcut: tuple[str, ...] | StopShortcutConfig = (),
        initial_grace_seconds: float = 7.0,
        silence_timeout_seconds: float = 7.0,
        uipi_blocked: bool = False,
        auto_continue_trial_pill: bool = True,
        pill_before: Any = None,
        pill_after: Any = None,
    ) -> tuple[AudioEngine, FakeActions, list[FakeKaldiRecognizer], list[EngineState], dict[str, Any]]:
        created: list[FakeKaldiRecognizer] = []
        spy: dict[str, Any] = {
            "fg": foreground_process,
            "skydive_running": True if skydive_running_seq is None else skydive_running_seq[0],
            "launch_calls": [],
            "terminate_calls": [],
            "close_calls": [],
            "focus_calls": [],
            "uipi_events": [],
            "pill_clicks": [],
            "wait_pill_calls": 0,
        }
        seq_iter = iter(skydive_running_seq or [])

        def factory(sample_rate: int, grammar_json: str) -> FakeKaldiRecognizer:
            rec = FakeKaldiRecognizer(sample_rate, grammar_json)
            created.append(rec)
            return rec

        def is_running(proc_name: str) -> bool:
            if proc_name.lower() == "skydive.exe":
                if skydive_running_seq is not None:
                    try:
                        spy["skydive_running"] = next(seq_iter)
                    except StopIteration:
                        pass
                return bool(spy["skydive_running"])
            return target_running

        def focus_win(proc_name: str, hwnd: int | None) -> bool:
            spy["focus_calls"].append((proc_name, hwnd))
            if focus_sets_fg:
                spy["fg"] = proc_name
                return True
            return False

        def close_wins(proc_name: str) -> int:
            spy["close_calls"].append(proc_name)
            return wm_close_count

        def launch_fn(target: str) -> bool:
            spy["launch_calls"].append(target)
            return launch_ok

        def terminate_fn(proc_name: str) -> int:
            spy["terminate_calls"].append(proc_name)
            spy["skydive_running"] = False
            return terminate_count

        def wait_exit(_proc_name: str, _timeout: float) -> bool:
            return wm_close_exits or bool(spy["terminate_calls"])

        cfg = AppConfig(
            wake_word="skydive",
            stop_word="stop sky",
            stop_mode=stop_mode,
            launch_mode=launch_mode,
            auto_continue_trial_pill=auto_continue_trial_pill,
            force_close_on_timeout=force_close_on_timeout,
            stop_shortcut=stop_shortcut,
            initial_grace_seconds=initial_grace_seconds,
            silence_timeout_seconds=silence_timeout_seconds,
            silence_rms_threshold=350.0,
            cooldown_seconds=cooldown_seconds,
        )
        recognizer = KeywordRecognizer(
            wake_word=cfg.wake_word,
            stop_word=cfg.stop_word,
            recognizer_factory=factory,
        )
        actions = FakeActions()
        states: list[EngineState] = []

        def wait_pill(_proc_name: str, _timeout: float) -> Any:
            spy["wait_pill_calls"] += 1
            return pill_after

        def click_pill(proc_name: str, pill: Any) -> bool:
            spy["pill_clicks"].append((proc_name, pill))
            return True

        engine = AudioEngine(
            config=cfg,
            recognizer=recognizer,
            actions=actions,
            on_state_change=lambda st, _: states.append(st),
            is_process_running_fn=is_running,
            wait_for_foreground_fn=lambda _, __: focus_sets_fg,
            get_foreground_fn=lambda: spy["fg"],
            wait_for_process_window_fn=lambda _, __: 0x1234,
            focus_process_window_fn=focus_win,
            close_process_windows_fn=close_wins,
            wait_for_process_exit_fn=wait_exit,
            launch_skydive_fn=launch_fn,
            terminate_process_fn=terminate_fn,
            is_uipi_blocked_fn=lambda _: uipi_blocked,
            on_uipi_blocked=lambda proc: spy["uipi_events"].append(proc),
            find_notice_pill_fn=lambda _: pill_before,
            wait_for_notice_pill_fn=wait_pill,
            click_notice_continue_fn=click_pill,
            sleep_fn=lambda _: None,
        )
        return engine, actions, created, states, spy

    def test_executable_mode_launches_directly_even_without_chatgpt_running(self) -> None:
        engine, actions, created, _, spy = self._build_engine(
            launch_mode="executable",
            target_running=False,
            skydive_running_seq=[False],
            foreground_process="Skydive.exe",
        )
        created[0].push(True, "skydive")
        engine.process_audio_frame(make_pcm_frame(50), now=10.0)

        self.assertEqual(engine.state, EngineState.LISTENING_COMMAND)
        self.assertEqual(
            spy["launch_calls"],
            [r"shell:AppsFolder\OpenAI.Codex_2p2nqsd0c76g0!Skydive"],
        )
        self.assertEqual(actions.activations, [])
        self.assertEqual(actions.voice_toggles, [("ctrl", "d")])

    def test_executable_launch_failure_stays_idle_with_zero_shortcuts(self) -> None:
        engine, actions, created, _, spy = self._build_engine(
            launch_mode="executable",
            skydive_running_seq=[False],
            launch_ok=False,
        )
        created[0].push(True, "skydive")
        with self.assertLogs("src.audio_engine", level="ERROR"):
            engine.process_audio_frame(make_pcm_frame(50), now=10.0)

        self.assertEqual(engine.state, EngineState.IDLE)
        self.assertEqual(len(spy["launch_calls"]), 1)
        self.assertEqual(actions.activations, [])
        self.assertEqual(actions.voice_toggles, [])

    def test_wake_ignored_in_shortcut_mode_when_target_process_not_running(self) -> None:
        engine, actions, created, _, _ = self._build_engine(
            launch_mode="shortcut", target_running=False
        )
        wake_rec = created[0]
        quiet = make_pcm_frame(50)

        wake_rec.push(True, "skydive")
        with self.assertLogs("src.audio_engine", level="WARNING"):
            engine.process_audio_frame(quiet, now=10.0)

        self.assertEqual(engine.state, EngineState.IDLE)
        self.assertEqual(actions.activations, [])
        self.assertEqual(actions.voice_toggles, [])
        self.assertEqual(actions.start_tones, [])

    def test_activation_skips_open_shortcut_if_skydive_already_open_and_focuses_for_ctrl_d(self) -> None:
        # Already open -> skips launch/shortcut, focuses Skydive.exe from explorer.exe, sends Ctrl+D
        engine, actions, created, _, spy = self._build_engine(
            launch_mode="executable",
            target_running=True,
            skydive_running_seq=[True],
            foreground_process="explorer.exe",
            focus_sets_fg=True,
        )
        created[0].push(True, "skydive")
        engine.process_audio_frame(make_pcm_frame(50), now=10.0)
        self.assertEqual(spy["launch_calls"], [])
        self.assertEqual(actions.activations, [])
        self.assertEqual(spy["focus_calls"], [("Skydive.exe", 0x1234)])
        self.assertEqual(actions.voice_toggles, [("ctrl", "d")])
        self.assertEqual(engine.state, EngineState.LISTENING_COMMAND)

    def test_voice_toggle_sent_only_when_skydive_or_chatgpt_is_foreground(self) -> None:
        # Case 1: Skydive.exe closed initially (shortcut mode) -> sends Ctrl+Shift+Space & Ctrl+D
        engine, actions, created, _, _ = self._build_engine(
            launch_mode="shortcut",
            target_running=True,
            skydive_running_seq=[False],
            foreground_process="Skydive.exe",
            focus_sets_fg=True,
        )
        created[0].push(True, "skydive")
        engine.process_audio_frame(make_pcm_frame(50), now=10.0)
        self.assertEqual(actions.activations, [("ctrl", "shift", "space")])
        self.assertEqual(actions.voice_toggles, [("ctrl", "d")])
        self.assertEqual(engine.state, EngineState.LISTENING_COMMAND)

        # Case 2: Unrelated app (chrome.exe) refuses to yield focus -> Ctrl+D skipped!
        engine2, actions2, created2, _, _ = self._build_engine(
            launch_mode="executable",
            target_running=True,
            skydive_running_seq=[False],
            foreground_process="chrome.exe",
            focus_sets_fg=False,
        )
        created2[0].push(True, "skydive")
        with self.assertLogs("src.audio_engine", level="WARNING"):
            engine2.process_audio_frame(make_pcm_frame(50), now=10.0)
        self.assertEqual(actions2.activations, [])
        self.assertEqual(actions2.voice_toggles, [])
        self.assertEqual(engine2.state, EngineState.LISTENING_COMMAND)

    def test_stop_closes_via_wm_close_and_skips_fallbacks(self) -> None:
        engine, actions, created, _, spy = self._build_engine(
            stop_mode="keyword",
            skydive_running_seq=[False, True],
            wm_close_count=2,
            wm_close_exits=True,
        )
        created[0].push(True, "skydive")
        engine.process_audio_frame(make_pcm_frame(50), now=1.0)
        self.assertEqual(engine.state, EngineState.LISTENING_COMMAND)

        created[1].push(True, "stop sky")
        engine.process_audio_frame(make_pcm_frame(50), now=2.0)
        self.assertEqual(engine.state, EngineState.IDLE)
        self.assertEqual(spy["close_calls"], ["Skydive.exe"])
        self.assertEqual(spy["terminate_calls"], [])
        self.assertEqual(actions.stops, [])
        self.assertEqual(actions.stop_tones, [True])

    def test_stop_terminates_only_skydive_if_wm_close_times_out_no_shortcuts(self) -> None:
        engine, actions, created, _, spy = self._build_engine(
            stop_mode="keyword",
            skydive_running_seq=[False, True],
            wm_close_count=1,
            wm_close_exits=False,
            force_close_on_timeout=True,
            stop_shortcut=("ctrl", "shift", "space"),
        )
        created[0].push(True, "skydive")
        engine.process_audio_frame(make_pcm_frame(50), now=1.0)

        created[1].push(True, "stop sky")
        engine.process_audio_frame(make_pcm_frame(50), now=2.0)
        self.assertEqual(engine.state, EngineState.IDLE)
        self.assertEqual(spy["close_calls"], ["Skydive.exe"])
        self.assertEqual(spy["terminate_calls"], ["Skydive.exe"])
        self.assertEqual(actions.stops, [])
        self.assertEqual(actions.stop_tones, [True])

    def test_stop_falls_back_to_close_shortcut_when_force_close_disabled(self) -> None:
        engine, actions, created, _, spy = self._build_engine(
            stop_mode="keyword",
            launch_mode="shortcut",
            skydive_running_seq=[False, True],
            wm_close_count=1,
            wm_close_exits=False,
            force_close_on_timeout=False,
            stop_shortcut=("ctrl", "shift", "space"),
        )
        created[0].push(True, "skydive")
        engine.process_audio_frame(make_pcm_frame(50), now=1.0)

        created[1].push(True, "stop sky")
        engine.process_audio_frame(make_pcm_frame(50), now=2.0)
        self.assertEqual(engine.state, EngineState.IDLE)
        self.assertEqual(spy["close_calls"], ["Skydive.exe"])
        self.assertEqual(spy["terminate_calls"], [])
        self.assertEqual(actions.stops, [("ctrl", "shift", "space")])
        self.assertEqual(actions.stop_tones, [True])

    def test_external_skydive_close_returns_to_idle_without_shortcuts(self) -> None:
        engine, actions, created, _, spy = self._build_engine(
            stop_mode="keyword",
            skydive_running_seq=[False],
        )
        created[0].push(True, "skydive")
        engine.process_audio_frame(make_pcm_frame(50), now=1.0)
        self.assertEqual(engine.state, EngineState.LISTENING_COMMAND)

        # User closes Skydive manually; poll after >= 2.5 s returns to IDLE cleanly
        spy["skydive_running"] = False
        engine.process_audio_frame(make_pcm_frame(50), now=4.0)
        self.assertEqual(engine.state, EngineState.IDLE)
        self.assertEqual(actions.stops, [])
        self.assertEqual(spy["close_calls"], [])

    def test_wake_to_stop_keyword_and_cooldown(self) -> None:
        engine, actions, created, states, spy = self._build_engine(
            stop_mode="keyword",
            launch_mode="executable",
            cooldown_seconds=3.0,
            skydive_running_seq=[False],
            wm_close_exits=False,
        )
        wake_rec, stop_rec = created[0], created[1]
        quiet = make_pcm_frame(50)

        # Wake detected at t=10.0 -> launches Skydive directly & enters LISTENING_COMMAND
        wake_rec.push(True, "skydive")
        engine.process_audio_frame(quiet, now=10.0)
        self.assertEqual(engine.state, EngineState.LISTENING_COMMAND)
        self.assertEqual(len(spy["launch_calls"]), 1)
        self.assertEqual(actions.activations, [])
        self.assertEqual(actions.start_tones, [True])

        # Mark Skydive as running so external-close detector stays active
        spy["skydive_running"] = True
        # In keyword-only mode, long silence (20 s) must NOT close
        engine.process_audio_frame(quiet, now=30.0)
        self.assertEqual(engine.state, EngineState.LISTENING_COMMAND)

        # Stop keyword detected at t=31.0 -> closes Skydive & enters IDLE with 3 s cooldown
        stop_rec.push(True, "[unk] stop sky")
        engine.process_audio_frame(quiet, now=31.0)
        self.assertEqual(engine.state, EngineState.IDLE)
        self.assertEqual(spy["close_calls"], ["Skydive.exe"])
        self.assertEqual(spy["terminate_calls"], ["Skydive.exe"])
        self.assertEqual(actions.stop_tones, [True])

        # Wake during cooldown (t=32.5 < 34.0) must be ignored
        wake_rec.push(True, "skydive")
        engine.process_audio_frame(quiet, now=32.5)
        self.assertEqual(engine.state, EngineState.IDLE)
        self.assertEqual(len(spy["launch_calls"]), 1)

        # Wake after cooldown (t=34.1 >= 34.0) succeeds
        wake_rec.push(True, "skydive")
        engine.process_audio_frame(quiet, now=34.1)
        self.assertEqual(engine.state, EngineState.LISTENING_COMMAND)
        self.assertEqual(len(spy["launch_calls"]), 2)
        self.assertEqual(
            states,
            [
                EngineState.LISTENING_COMMAND,
                EngineState.IDLE,
                EngineState.LISTENING_COMMAND,
            ],
        )

    def test_auto_silence_mode_ignores_stop_word_and_closes_after_7s_silence(self) -> None:
        engine, actions, created, _, spy = self._build_engine(
            stop_mode="auto_silence",
            skydive_running_seq=[False],
            wm_close_exits=True,
        )
        wake_rec, stop_rec = created[0], created[1]
        quiet = make_pcm_frame(60)
        loud = make_pcm_frame(900)

        wake_rec.push(True, "skydive")
        engine.process_audio_frame(quiet, now=0.0)
        self.assertEqual(engine.state, EngineState.LISTENING_COMMAND)
        spy["skydive_running"] = True

        # Stop word in auto_silence mode is ignored
        stop_rec.push(True, "stop sky")
        engine.process_audio_frame(loud, now=0.50)
        self.assertEqual(engine.state, EngineState.LISTENING_COMMAND)

        # Speech sustained >= 150 ms
        engine.process_audio_frame(loud, now=0.70)
        # Silence begins at t=1.00, must remain open at t=7.90 (6.9 s), close at t=8.00 (7.0 s)
        engine.process_audio_frame(quiet, now=1.00)
        self.assertEqual(engine.state, EngineState.LISTENING_COMMAND)
        engine.process_audio_frame(quiet, now=7.90)
        self.assertEqual(engine.state, EngineState.LISTENING_COMMAND)
        engine.process_audio_frame(quiet, now=8.00)
        self.assertEqual(engine.state, EngineState.IDLE)
        self.assertEqual(spy["close_calls"], ["Skydive.exe"])

    def test_both_mode_allows_early_keyword_stop_and_pause_resume(self) -> None:
        engine, actions, created, _, spy = self._build_engine(
            stop_mode="both",
            skydive_running_seq=[False],
            wm_close_exits=True,
        )
        wake_rec, stop_rec = created[0], created[1]
        quiet = make_pcm_frame(50)

        # Pause ignores incoming wake words
        engine.pause()
        self.assertEqual(engine.state, EngineState.PAUSED)
        wake_rec.push(True, "skydive")
        engine.process_audio_frame(quiet, now=1.0)
        self.assertEqual(len(actions.activations), 0)

        # Resume back to IDLE and activate
        engine.resume()
        self.assertEqual(engine.state, EngineState.IDLE)
        wake_rec.push(True, "skydive")
        engine.process_audio_frame(quiet, now=2.0)
        self.assertEqual(engine.state, EngineState.LISTENING_COMMAND)
        spy["skydive_running"] = True

        # Early stop via keyword before 7 s grace/silence expires
        stop_rec.push(True, "stop sky")
        engine.process_audio_frame(quiet, now=2.8)
        self.assertEqual(engine.state, EngineState.IDLE)
        self.assertEqual(spy["close_calls"], ["Skydive.exe"])

    def test_uipi_blocked_warns_and_notifies_once_while_continuing(self) -> None:
        engine, actions, created, _, spy = self._build_engine(
            launch_mode="executable",
            skydive_running_seq=[False],
            foreground_process="Skydive.exe",
            uipi_blocked=True,
            wm_close_exits=True,
        )
        wake_rec, stop_rec = created[0], created[1]
        quiet = make_pcm_frame(50)

        # First activation logs WARNING and triggers on_uipi_blocked once
        wake_rec.push(True, "skydive")
        with self.assertLogs("src.audio_engine", level="WARNING") as cm:
            engine.process_audio_frame(quiet, now=10.0)
        self.assertTrue(any("UIPI" in line for line in cm.output))
        self.assertEqual(spy["uipi_events"], ["Skydive.exe"])
        self.assertEqual(engine.state, EngineState.LISTENING_COMMAND)
        self.assertEqual(actions.voice_toggles, [("ctrl", "d")])

        # Stop and re-trigger after cooldown -> logs again, callback deduplicated
        stop_rec.push(True, "stop sky")
        engine.process_audio_frame(quiet, now=11.0)
        self.assertEqual(engine.state, EngineState.IDLE)

        wake_rec.push(True, "skydive")
        with self.assertLogs("src.audio_engine", level="WARNING"):
            engine.process_audio_frame(quiet, now=15.0)
        self.assertEqual(spy["uipi_events"], ["Skydive.exe"])
        self.assertEqual(engine.state, EngineState.LISTENING_COMMAND)

    def test_auto_continue_clicks_only_when_new_notice_pill_appears(self) -> None:
        pill = (0x5555, "WinUIDesktopWin32WindowClass", "Skydive task", (821, 60, 278, 28))
        quiet = make_pcm_frame(50)

        # Case 1: new pill appears after Ctrl+D -> clicks Continue once
        eng1, actions1, created1, _, spy1 = self._build_engine(
            skydive_running_seq=[False],
            pill_before=None,
            pill_after=pill,
        )
        created1[0].push(True, "skydive")
        eng1.process_audio_frame(quiet, now=1.0)
        self.assertEqual(actions1.voice_toggles, [("ctrl", "d")])
        self.assertEqual(spy1["wait_pill_calls"], 1)
        self.assertEqual(spy1["pill_clicks"], [("Skydive.exe", pill)])

        # Case 2: no pill appears -> proceeds with zero clicks
        eng2, _, created2, _, spy2 = self._build_engine(
            skydive_running_seq=[False],
            pill_before=None,
            pill_after=None,
        )
        created2[0].push(True, "skydive")
        eng2.process_audio_frame(quiet, now=1.0)
        self.assertEqual(spy2["wait_pill_calls"], 1)
        self.assertEqual(spy2["pill_clicks"], [])

        # Case 3: pill already present before Ctrl+D -> does not click
        eng3, _, created3, _, spy3 = self._build_engine(
            skydive_running_seq=[False],
            pill_before=pill,
            pill_after=pill,
        )
        created3[0].push(True, "skydive")
        eng3.process_audio_frame(quiet, now=1.0)
        self.assertEqual(spy3["wait_pill_calls"], 0)
        self.assertEqual(spy3["pill_clicks"], [])

        # Case 4: disabled via config -> never waits or clicks
        eng4, _, created4, _, spy4 = self._build_engine(
            skydive_running_seq=[False],
            auto_continue_trial_pill=False,
            pill_before=None,
            pill_after=pill,
        )
        created4[0].push(True, "skydive")
        eng4.process_audio_frame(quiet, now=1.0)
        self.assertEqual(spy4["wait_pill_calls"], 0)
        self.assertEqual(spy4["pill_clicks"], [])


class TestModelDownloader(unittest.TestCase):
    def test_is_model_ready_checks_required_subfolders(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            model_dir = Path(tmp) / "vosk-model-small-en-us-0.15"
            self.assertFalse(is_model_ready(model_dir))
            (model_dir / "conf").mkdir(parents=True)
            self.assertFalse(is_model_ready(model_dir))
            (model_dir / "am").mkdir(parents=True)
            self.assertTrue(is_model_ready(model_dir))

    def test_safe_extract_zip_blocks_path_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bad_zip = tmp_path / "bad.zip"
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr("../escape.txt", "malicious")

            extract_dir = tmp_path / "out"
            extract_dir.mkdir()
            with self.assertRaises(ModelDownloadError):
                _safe_extract_zip(bad_zip, extract_dir)


class TestTrayHelpers(unittest.TestCase):
    def test_is_valid_json_editor(self) -> None:
        from src.tray import _is_valid_json_editor

        self.assertFalse(_is_valid_json_editor(None))
        self.assertFalse(_is_valid_json_editor(""))
        self.assertFalse(_is_valid_json_editor(r"C:\WINDOWS\system32\OpenWith.exe"))
        self.assertFalse(
            _is_valid_json_editor(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
        )
        self.assertFalse(
            _is_valid_json_editor(
                r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
            )
        )
        self.assertTrue(
            _is_valid_json_editor(
                r"C:\Users\dev\AppData\Local\Programs\Microsoft VS Code\Code.exe"
            )
        )
        self.assertTrue(
            _is_valid_json_editor(r"C:\Program Files\Notepad++\notepad++.exe")
        )

    def test_voice_shortcut_presets_include_expected_chords(self) -> None:
        chords = {keys for _label, keys in VOICE_SHORTCUT_PRESETS}
        self.assertIn(("ctrl", "d"), chords)
        self.assertIn(("ctrl", "shift", "space"), chords)
        self.assertIn((), chords)

    def test_set_voice_toggle_shortcut_persists_and_notifies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            mgr = ConfigManager(path=cfg_path)
            seen: list[tuple[str, ...]] = []
            mgr.add_listener(lambda cfg: seen.append(cfg.voice_toggle_shortcut))

            mgr.set_voice_toggle_shortcut(("ctrl", "shift", "space"))
            self.assertEqual(mgr.get().voice_toggle_shortcut, ("ctrl", "shift", "space"))
            self.assertEqual(
                load_config(cfg_path, create_if_missing=False).voice_toggle_shortcut,
                ("ctrl", "shift", "space"),
            )

            mgr.set_voice_toggle_shortcut(("ctrl", "d"))
            mgr.set_voice_toggle_shortcut(())
            self.assertEqual(
                seen,
                [("ctrl", "shift", "space"), ("ctrl", "d"), ()],
            )
            self.assertEqual(
                load_config(cfg_path, create_if_missing=False).voice_toggle_shortcut,
                (),
            )

    def test_is_uipi_blocked_compares_integrity_levels(self) -> None:
        self.assertTrue(
            is_uipi_blocked(
                "Skydive.exe",
                current_il_fn=lambda: 0x2000,
                target_il_fn=lambda _: 0x3000,
            )
        )
        self.assertFalse(
            is_uipi_blocked(
                "Skydive.exe",
                current_il_fn=lambda: 0x3000,
                target_il_fn=lambda _: 0x3000,
            )
        )
        self.assertFalse(
            is_uipi_blocked(
                "Skydive.exe",
                current_il_fn=lambda: None,
                target_il_fn=lambda _: 0x3000,
            )
        )
        self.assertFalse(
            is_uipi_blocked(
                "Skydive.exe",
                current_il_fn=lambda: 0x2000,
                target_il_fn=lambda _: None,
            )
        )

    def test_update_config_merges_validates_persists_and_notifies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            mgr = ConfigManager(path=cfg_path)
            notified: list[AppConfig] = []
            mgr.add_listener(lambda cfg: notified.append(cfg))

            with self.assertLogs("src.config", level="WARNING"):
                updated = mgr.update_config(
                    {
                        "wake_word": "unauthorized_word",
                        "stop_word": "cancel",
                        "stop_mode": "auto_silence",
                        "silence_timeout_seconds": 12.5,
                        "voice_toggle_shortcut": ["ctrl", "shift", "space"],
                        "sound_feedback": False,
                    }
                )

            self.assertEqual(updated.wake_word, DEFAULT_WAKE_WORD)
            self.assertEqual(updated.stop_word, "cancel")
            self.assertEqual(updated.stop_mode, "auto_silence")
            self.assertEqual(updated.silence_timeout_seconds, 12.5)
            self.assertEqual(
                updated.voice_toggle_shortcut, ("ctrl", "shift", "space")
            )
            self.assertFalse(updated.sound_feedback)
            self.assertEqual(len(notified), 1)

            reloaded = load_config(cfg_path, create_if_missing=False)
            self.assertEqual(reloaded, updated)

    def test_settings_ui_imports_headless_and_parses_form(self) -> None:
        import sys

        from src.settings_ui import format_shortcut_label, parse_settings_form

        self.assertNotIn("tkinter", sys.modules)
        self.assertEqual(format_shortcut_label(("ctrl", "d")), "Ctrl + D")
        self.assertEqual(
            format_shortcut_label(("ctrl", "shift", "space")), "Ctrl + Shift + Space"
        )
        self.assertEqual(format_shortcut_label(()), "None (Open Only)")
        self.assertEqual(format_shortcut_label(("alt", "f9")), "Alt + F9")

        valid = parse_settings_form(
            wake_word="jarvis",
            stop_word="stop listening",
            stop_mode_label="Both",
            voice_shortcut_label="Ctrl + Shift + Space",
            voice_toggle_delay_ms="1500",
            launch_mode_label="Direct Executable (Recommended)",
            silence_timeout_seconds="10.0",
            initial_grace_seconds="8.5",
            silence_rms_threshold="400",
            cooldown_seconds="2.5",
            audio_device=1,
            sound_feedback=True,
        )
        self.assertEqual(valid["wake_word"], "jarvis")
        self.assertEqual(valid["stop_word"], "stop listening")
        self.assertEqual(valid["stop_mode"], "both")
        self.assertEqual(valid["voice_toggle_shortcut"], ["ctrl", "shift", "space"])
        self.assertEqual(valid["voice_toggle_delay_ms"], 1500)
        self.assertEqual(valid["launch_mode"], "executable")
        self.assertEqual(valid["silence_timeout_seconds"], 10.0)
        self.assertEqual(valid["initial_grace_seconds"], 8.5)
        self.assertEqual(valid["silence_rms_threshold"], 400.0)
        self.assertEqual(valid["cooldown_seconds"], 2.5)
        self.assertEqual(valid["audio_device"], 1)
        self.assertTrue(valid["sound_feedback"])

        disabled = parse_settings_form(
            wake_word="skydive",
            stop_word="stop sky",
            stop_mode_label="Auto Silence",
            voice_shortcut_label="None (Open Only)",
            voice_toggle_delay_ms="0",
            launch_mode_label="Global Shortcut",
            silence_timeout_seconds="7",
            initial_grace_seconds="7",
            silence_rms_threshold="350",
            cooldown_seconds="3",
            audio_device=None,
            sound_feedback=False,
        )
        self.assertIsNone(disabled["voice_toggle_shortcut"])
        self.assertEqual(disabled["launch_mode"], "shortcut")

        with self.assertRaises(ValueError):
            parse_settings_form(
                wake_word="skydive",
                stop_word="stop sky",
                stop_mode_label="Both",
                voice_shortcut_label="Ctrl + D",
                voice_toggle_delay_ms="abc",
                launch_mode_label="Direct Executable (Recommended)",
                silence_timeout_seconds="7",
                initial_grace_seconds="7",
                silence_rms_threshold="350",
                cooldown_seconds="3",
                audio_device=None,
                sound_feedback=True,
            )

        with self.assertRaises(ValueError):
            parse_settings_form(
                wake_word="skydive",
                stop_word="stop sky",
                stop_mode_label="Both",
                voice_shortcut_label="Ctrl + D",
                voice_toggle_delay_ms="1200",
                launch_mode_label="Direct Executable (Recommended)",
                silence_timeout_seconds="999",
                initial_grace_seconds="7",
                silence_rms_threshold="350",
                cooldown_seconds="3",
                audio_device=None,
                sound_feedback=True,
            )

    def test_notice_pill_picker_and_continue_button_point(self) -> None:
        windows = [
            (0x1, "WinUIDesktopWin32WindowClass", "Skydive", (0, -8, 1920, 240)),
            (0x2, "OpenAI.Skydive.Overlay", "", (817, -5, 286, 82)),
            (0x3, "WinUIDesktopWin32WindowClass", "Skydive task", (-32000, -32000, 278, 28)),
            (0x4, "WinUIDesktopWin32WindowClass", "Skydive task", (821, 60, 278, 28)),
        ]
        picked = _pick_skydive_notice_pill(windows)
        self.assertEqual(picked, windows[3])
        self.assertIsNone(_pick_skydive_notice_pill(windows[:3]))

        self.assertEqual(_compute_continue_button_point((821, 60, 278, 28), dpi=96), (1065, 74))
        self.assertEqual(_compute_continue_button_point((821, 60, 278, 28), dpi=144), (1048, 74))

    def test_auto_continue_trial_pill_config_and_form(self) -> None:
        from src.settings_ui import parse_settings_form

        self.assertTrue(validate_config_dict({}).auto_continue_trial_pill)
        self.assertFalse(
            validate_config_dict({"auto_continue_trial_pill": False}).auto_continue_trial_pill
        )
        with self.assertLogs("src.config", level="WARNING"):
            self.assertTrue(
                validate_config_dict({"auto_continue_trial_pill": "yes"}).auto_continue_trial_pill
            )

        parsed = parse_settings_form(
            wake_word="skydive",
            stop_word="stop sky",
            stop_mode_label="Both",
            voice_shortcut_label="Ctrl + D",
            voice_toggle_delay_ms="1000",
            launch_mode_label="Direct Executable (Recommended)",
            silence_timeout_seconds="7",
            initial_grace_seconds="7",
            silence_rms_threshold="350",
            cooldown_seconds="3",
            audio_device=None,
            sound_feedback=True,
            auto_continue_trial_pill=False,
        )
        self.assertFalse(parsed["auto_continue_trial_pill"])


if __name__ == "__main__":
    unittest.main()
