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
        self.stops: list[StopShortcutConfig] = []
        self.start_tones: list[bool] = []
        self.stop_tones: list[bool] = []

    def send_activate_shortcut(self, keys: tuple[str, ...]) -> None:
        self.activations.append(keys)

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
        self.assertEqual(cfg.initial_grace_seconds, 4.0)
        self.assertEqual(cfg.silence_timeout_seconds, 2.5)
        self.assertEqual(cfg.silence_rms_threshold, 350.0)
        self.assertEqual(cfg.cooldown_seconds, 3.0)
        self.assertEqual(cfg.stop_shortcut, StopShortcutConfig("esc", 2, 150))

    def test_activate_shortcut_accepts_plus_string(self) -> None:
        cfg = validate_config_dict({"activate_shortcut": "Ctrl + Shift + Space"})
        self.assertEqual(cfg.activate_shortcut, ("ctrl", "shift", "space"))

    def test_silence_timeout_supports_longer_idle_windows_up_to_120s(self) -> None:
        cfg = validate_config_dict({"silence_timeout_seconds": 60.0})
        self.assertEqual(cfg.silence_timeout_seconds, 60.0)
        with self.assertLogs("src.config", level="WARNING"):
            fallback_cfg = validate_config_dict({"silence_timeout_seconds": 150.0})
        self.assertEqual(fallback_cfg.silence_timeout_seconds, 2.5)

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
        self, stop_mode: str = "both", cooldown_seconds: float = 3.0
    ) -> tuple[AudioEngine, FakeActions, list[FakeKaldiRecognizer], list[EngineState]]:
        created: list[FakeKaldiRecognizer] = []

        def factory(sample_rate: int, grammar_json: str) -> FakeKaldiRecognizer:
            rec = FakeKaldiRecognizer(sample_rate, grammar_json)
            created.append(rec)
            return rec

        cfg = AppConfig(
            wake_word="skydive",
            stop_word="stop sky",
            stop_mode=stop_mode,
            initial_grace_seconds=4.0,
            silence_timeout_seconds=2.5,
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

        engine = AudioEngine(
            config=cfg,
            recognizer=recognizer,
            actions=actions,
            on_state_change=lambda st, _: states.append(st),
        )
        return engine, actions, created, states

    def test_wake_to_stop_keyword_and_cooldown(self) -> None:
        engine, actions, created, states = self._build_engine(
            stop_mode="keyword", cooldown_seconds=3.0
        )
        wake_rec, stop_rec = created[0], created[1]
        quiet = make_pcm_frame(50)

        # Wake detected at t=10.0 -> sends Ctrl+Shift+Space & enters LISTENING_COMMAND
        wake_rec.push(True, "skydive")
        engine.process_audio_frame(quiet, now=10.0)
        self.assertEqual(engine.state, EngineState.LISTENING_COMMAND)
        self.assertEqual(actions.activations, [("ctrl", "shift", "space")])
        self.assertEqual(actions.start_tones, [True])

        # In keyword-only mode, long silence (20 s) must NOT stop
        engine.process_audio_frame(quiet, now=30.0)
        self.assertEqual(engine.state, EngineState.LISTENING_COMMAND)

        # Stop keyword detected at t=31.0 -> sends double Esc & enters IDLE with 3 s cooldown
        stop_rec.push(True, "[unk] stop sky")
        engine.process_audio_frame(quiet, now=31.0)
        self.assertEqual(engine.state, EngineState.IDLE)
        self.assertEqual(actions.stops, [StopShortcutConfig("esc", 2, 150)])
        self.assertEqual(actions.stop_tones, [True])

        # Wake during cooldown (t=32.5 < 34.0) must be ignored
        wake_rec.push(True, "skydive")
        engine.process_audio_frame(quiet, now=32.5)
        self.assertEqual(engine.state, EngineState.IDLE)
        self.assertEqual(len(actions.activations), 1)

        # Wake after cooldown (t=34.1 >= 34.0) succeeds
        wake_rec.push(True, "skydive")
        engine.process_audio_frame(quiet, now=34.1)
        self.assertEqual(engine.state, EngineState.LISTENING_COMMAND)
        self.assertEqual(len(actions.activations), 2)
        self.assertEqual(
            states,
            [
                EngineState.LISTENING_COMMAND,
                EngineState.IDLE,
                EngineState.LISTENING_COMMAND,
            ],
        )

    def test_auto_silence_mode_ignores_stop_word_and_stops_on_silence(self) -> None:
        engine, actions, created, _ = self._build_engine(stop_mode="auto_silence")
        wake_rec, stop_rec = created[0], created[1]
        quiet = make_pcm_frame(60)
        loud = make_pcm_frame(900)

        wake_rec.push(True, "skydive")
        engine.process_audio_frame(quiet, now=0.0)
        self.assertEqual(engine.state, EngineState.LISTENING_COMMAND)

        # Stop word in auto_silence mode is ignored
        stop_rec.push(True, "stop sky")
        engine.process_audio_frame(loud, now=0.50)
        self.assertEqual(engine.state, EngineState.LISTENING_COMMAND)

        # Speech sustained >= 150 ms
        engine.process_audio_frame(loud, now=0.70)
        # Silence begins at t=1.00, ends at t=3.50 (2.5 s) -> stops Skydive
        engine.process_audio_frame(quiet, now=1.00)
        self.assertEqual(engine.state, EngineState.LISTENING_COMMAND)
        engine.process_audio_frame(quiet, now=3.50)
        self.assertEqual(engine.state, EngineState.IDLE)
        self.assertEqual(len(actions.stops), 1)

    def test_both_mode_allows_early_keyword_stop_and_pause_resume(self) -> None:
        engine, actions, created, _ = self._build_engine(stop_mode="both")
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

        # Early stop via keyword before grace/silence expires
        stop_rec.push(True, "stop sky")
        engine.process_audio_frame(quiet, now=2.8)
        self.assertEqual(engine.state, EngineState.IDLE)
        self.assertEqual(len(actions.stops), 1)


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


if __name__ == "__main__":
    unittest.main()
