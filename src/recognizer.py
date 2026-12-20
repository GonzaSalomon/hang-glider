"""Thread-safe local Vosk recognizer using restricted grammars, decoys, and hot-reload."""

from __future__ import annotations

import json
import logging
import re
import threading
from pathlib import Path
from typing import Any, Callable, Protocol

from src.constants import (
    ALLOWED_STOP_WORDS,
    ALLOWED_WAKE_WORDS,
    DEFAULT_SAMPLE_RATE,
    DEFAULT_STOP_WORD,
    DEFAULT_WAKE_WORD,
    MIN_WORD_CONFIDENCE,
)

logger = logging.getLogger(__name__)

# Compact phonetic/common decoy set included alongside [unk] inside the restricted
# grammar so near-sounding words ("sky", "side", "stay", "five", etc.), breaths,
# and casual speech map to decoys instead of false-triggering the active keyword.
_GRAMMAR_DECOYS: tuple[str, ...] = (
    "sky",
    "dive",
    "side",
    "stay",
    "five",
    "time",
    "hi",
    "hey",
    "stop",
    "start",
    "yes",
    "no",
    "okay",
    "the",
    "is",
    "it",
    "that",
    "this",
    "like",
    "why",
    "my",
    "by",
    "right",
    "light",
    "night",
    "high",
    "guy",
    "try",
    "kind",
    "find",
    "mind",
    "line",
    "fine",
    "eye",
    "i",
    "you",
    "we",
    "he",
    "she",
    "what",
    "how",
    "so",
    "go",
    "oh",
    "uh",
    "um",
    "ah",
    "hello",
    "please",
    "thanks",
    "sorry",
    "wait",
    "now",
    "here",
    "there",
    "good",
    "bye",
    "see",
    "say",
    "day",
    "way",
    "may",
    "play",
    "pay",
    "service",
    "nervous",
    "system",
    "distant",
    "instant",
    "pencil",
    "council",
    "candle",
    "commuter",
    "future",
    "listening",
)


class KaldiRecognizerProtocol(Protocol):
    """Minimal protocol matching vosk.KaldiRecognizer for clean testability."""

    def AcceptWaveform(self, data: bytes) -> bool: ...
    def Result(self) -> str: ...
    def PartialResult(self) -> str: ...
    def Reset(self) -> None: ...


RecognizerFactory = Callable[[int, str], KaldiRecognizerProtocol]


def build_restricted_grammar(phrase: str) -> str:
    """Build a Vosk JSON restricted grammar with the target phrase, phonetic decoys, and [unk]."""
    entries: list[str] = [phrase]
    seen = {phrase}
    for decoy in _GRAMMAR_DECOYS:
        if decoy not in seen:
            entries.append(decoy)
            seen.add(decoy)
    entries.append("[unk]")
    return json.dumps(entries)


def contains_exact_phrase(recognized_text: str, target_phrase: str) -> bool:
    """Return True if target_phrase appears as contiguous whole words in recognized_text.

    Preserves '[unk]' and decoy tokens intentionally so separated words like
    'stop [unk] sky' never falsely match 'stop sky'.
    """
    if not recognized_text or not target_phrase:
        return False
    normalized_text = " ".join(recognized_text.strip().lower().split())
    normalized_target = " ".join(target_phrase.strip().lower().split())
    if not normalized_text or not normalized_target:
        return False
    pattern = rf"(?:^|\s){re.escape(normalized_target)}(?:$|\s)"
    return bool(re.search(pattern, normalized_text))


def matches_result_with_confidence(
    result_payload: dict[str, Any],
    target_phrase: str,
    min_confidence: float = MIN_WORD_CONFIDENCE,
) -> bool:
    """Verify exact contiguous phrase match AND minimum word-level confidence in a Vosk Result."""
    text = str(result_payload.get("text", ""))
    if not contains_exact_phrase(text, target_phrase):
        return False

    word_entries = result_payload.get("result")
    if not isinstance(word_entries, list) or not word_entries:
        # Fallback when a mock/custom recognizer does not emit per-word metadata
        return True

    target_tokens = target_phrase.strip().lower().split()
    window_len = len(target_tokens)
    if window_len == 0 or len(word_entries) < window_len:
        return False

    for idx in range(len(word_entries) - window_len + 1):
        window = word_entries[idx : idx + window_len]
        words = [str(item.get("word", "")).strip().lower() for item in window]
        if words == target_tokens:
            confs = [float(item.get("conf", 1.0)) for item in window]
            if min(confs) >= min_confidence:
                return True
    return False


class KeywordRecognizer:
    """Manages local restricted-grammar wake and stop word recognition with hot-reload."""

    def __init__(
        self,
        model_dir: Path | None = None,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        wake_word: str = DEFAULT_WAKE_WORD,
        stop_word: str = DEFAULT_STOP_WORD,
        min_confidence: float = MIN_WORD_CONFIDENCE,
        recognizer_factory: RecognizerFactory | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._sample_rate = sample_rate
        self._min_confidence = min_confidence

        self._wake_word = (
            wake_word if wake_word in ALLOWED_WAKE_WORDS else DEFAULT_WAKE_WORD
        )
        self._stop_word = (
            stop_word if stop_word in ALLOWED_STOP_WORDS else DEFAULT_STOP_WORD
        )

        self._model: Any = None
        if recognizer_factory is not None:
            self._factory = recognizer_factory
        else:
            if model_dir is None:
                raise ValueError(
                    "model_dir is required when recognizer_factory is not provided."
                )
            import vosk  # Imported lazily so unit tests run without native DLLs

            vosk.SetLogLevel(-1)
            logger.info("Loading local Vosk model from %s", model_dir)
            self._model = vosk.Model(str(model_dir))
            self._factory = self._create_vosk_recognizer

        self._wake_rec = self._factory(
            self._sample_rate, build_restricted_grammar(self._wake_word)
        )
        self._stop_rec = self._factory(
            self._sample_rate, build_restricted_grammar(self._stop_word)
        )

    def _create_vosk_recognizer(
        self, sample_rate: int, grammar_json: str
    ) -> KaldiRecognizerProtocol:
        import vosk

        rec = vosk.KaldiRecognizer(self._model, sample_rate, grammar_json)
        rec.SetWords(True)
        return rec

    @property
    def wake_word(self) -> str:
        with self._lock:
            return self._wake_word

    @property
    def stop_word(self) -> str:
        with self._lock:
            return self._stop_word

    @property
    def sample_rate(self) -> int:
        with self._lock:
            return self._sample_rate

    def set_wake_word(self, word: str) -> None:
        """Hot-reload the wake-word KaldiRecognizer grammar without restarting."""
        if word not in ALLOWED_WAKE_WORDS:
            logger.warning(
                "Ignored disallowed wake word %r in recognizer hot-reload.", word
            )
            return
        with self._lock:
            if word == self._wake_word:
                return
            self._wake_word = word
            self._wake_rec = self._factory(
                self._sample_rate, build_restricted_grammar(self._wake_word)
            )
            logger.info("Hot-reloaded wake grammar for %r", self._wake_word)

    def set_stop_word(self, word: str) -> None:
        """Hot-reload the stop-word KaldiRecognizer grammar without restarting."""
        if word not in ALLOWED_STOP_WORDS:
            logger.warning(
                "Ignored disallowed stop word %r in recognizer hot-reload.", word
            )
            return
        with self._lock:
            if word == self._stop_word:
                return
            self._stop_word = word
            self._stop_rec = self._factory(
                self._sample_rate, build_restricted_grammar(self._stop_word)
            )
            logger.info("Hot-reloaded stop grammar for %r", self._stop_word)

    def set_sample_rate(self, sample_rate: int) -> None:
        """Rebuild recognizers if the audio sample rate changed."""
        with self._lock:
            if sample_rate == self._sample_rate:
                return
            self._sample_rate = sample_rate
            self._wake_rec = self._factory(
                self._sample_rate, build_restricted_grammar(self._wake_word)
            )
            self._stop_rec = self._factory(
                self._sample_rate, build_restricted_grammar(self._stop_word)
            )
            logger.info("Rebuilt Vosk recognizers for sample rate %d Hz", sample_rate)

    def reset_wake(self) -> None:
        """Reset wake recognizer internal state."""
        with self._lock:
            self._wake_rec.Reset()

    def reset_stop(self) -> None:
        """Reset stop recognizer internal state."""
        with self._lock:
            self._stop_rec.Reset()

    def reset_all(self) -> None:
        """Reset both wake and stop recognizers."""
        with self._lock:
            self._wake_rec.Reset()
            self._stop_rec.Reset()

    def _feed_recognizer(
        self,
        recognizer: KaldiRecognizerProtocol,
        pcm_bytes: bytes,
        target_phrase: str,
    ) -> bool:
        if not pcm_bytes:
            return False

        # Only trigger on finalized utterance results (AcceptWaveform == True) with
        # word-level confidence checks so unstable partial hallucinations never fire.
        if not recognizer.AcceptWaveform(pcm_bytes):
            return False

        try:
            payload = json.loads(recognizer.Result())
        except json.JSONDecodeError:
            return False

        if matches_result_with_confidence(
            payload, target_phrase, min_confidence=self._min_confidence
        ):
            recognizer.Reset()
            return True
        return False

    def process_wake_frame(self, pcm_bytes: bytes) -> bool:
        """Process one in-memory PCM frame for the active wake word."""
        with self._lock:
            return self._feed_recognizer(
                self._wake_rec, pcm_bytes, self._wake_word
            )

    def process_stop_frame(self, pcm_bytes: bytes) -> bool:
        """Process one in-memory PCM frame for the active stop word."""
        with self._lock:
            return self._feed_recognizer(
                self._stop_rec, pcm_bytes, self._stop_word
            )
