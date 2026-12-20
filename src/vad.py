"""In-memory RMS voice activity detection and silence tracking (no audioop dependency)."""

from __future__ import annotations

import array
import math
import sys
from dataclasses import dataclass

from src.constants import (
    DEFAULT_INITIAL_GRACE_SECONDS,
    DEFAULT_MAX_LISTEN_SECONDS,
    DEFAULT_SILENCE_RMS_THRESHOLD,
    DEFAULT_SILENCE_TIMEOUT_SECONDS,
    SPEECH_ONSET_DEBOUNCE_SECONDS,
    START_TONE_GUARD_SECONDS,
)


def calculate_rms(pcm_bytes: bytes) -> float:
    """Compute the root-mean-square amplitude of 16-bit signed little-endian PCM bytes.

    Operates strictly in memory using Python's standard library (Python 3.10–3.13+ safe).
    """
    usable_len = len(pcm_bytes) - (len(pcm_bytes) % 2)
    if usable_len <= 0:
        return 0.0

    samples = array.array("h")
    samples.frombytes(pcm_bytes[:usable_len])
    if sys.byteorder != "little":
        samples.byteswap()

    count = len(samples)
    if count == 0:
        return 0.0

    sum_sq = sum(sample * sample for sample in samples)
    return math.sqrt(sum_sq / count)


@dataclass(frozen=True)
class SilenceDecision:
    """Result of evaluating one audio frame against the silence tracker."""

    should_stop: bool
    reason: str | None
    speech_detected: bool
    silence_elapsed: float


class SilenceDetector:
    """Tracks initial grace period, speech onset debounce, and post-speech silence.

    Behavior in LISTENING_COMMAND state:
    1. Ignores frames during the brief start-tone guard window (~300 ms) so speaker
       bleed from the activation beep cannot fake speech onset.
    2. Requires sustained energy above `rms_threshold` for `speech_debounce_seconds`
       (~150 ms) before marking `speech_detected = True`, filtering transient clicks.
    3. Once speech has been detected, triggers stop (`silence_after_speech`) as soon
       as continuous silence lasts `silence_timeout_seconds`.
    4. If `initial_grace_seconds` elapses without any speech detected, auto-stops
       (`grace_expired_no_speech`) so accidental triggers never leave Skydive open.
    """

    def __init__(
        self,
        initial_grace_seconds: float = DEFAULT_INITIAL_GRACE_SECONDS,
        silence_timeout_seconds: float = DEFAULT_SILENCE_TIMEOUT_SECONDS,
        rms_threshold: float = DEFAULT_SILENCE_RMS_THRESHOLD,
        speech_debounce_seconds: float = SPEECH_ONSET_DEBOUNCE_SECONDS,
        tone_guard_seconds: float = START_TONE_GUARD_SECONDS,
        max_listen_seconds: float = DEFAULT_MAX_LISTEN_SECONDS,
    ) -> None:
        self.initial_grace_seconds = initial_grace_seconds
        self.silence_timeout_seconds = silence_timeout_seconds
        self.rms_threshold = rms_threshold
        self.speech_debounce_seconds = speech_debounce_seconds
        self.tone_guard_seconds = tone_guard_seconds
        self.max_listen_seconds = max_listen_seconds

        self._started_at: float = 0.0
        self._speech_detected: bool = False
        self._above_threshold_since: float | None = None
        self._silence_started_at: float | None = None

    @property
    def speech_detected(self) -> bool:
        return self._speech_detected

    def start(self, now: float) -> None:
        """Reset tracker state at the start of a new LISTENING_COMMAND cycle."""
        self._started_at = now
        self._speech_detected = False
        self._above_threshold_since = None
        self._silence_started_at = None

    def update_parameters(
        self,
        initial_grace_seconds: float,
        silence_timeout_seconds: float,
        rms_threshold: float,
        max_listen_seconds: float = DEFAULT_MAX_LISTEN_SECONDS,
    ) -> None:
        """Update configurable VAD thresholds live without restarting."""
        self.initial_grace_seconds = initial_grace_seconds
        self.silence_timeout_seconds = silence_timeout_seconds
        self.rms_threshold = rms_threshold
        self.max_listen_seconds = max_listen_seconds

    def evaluate(self, rms: float, now: float) -> SilenceDecision:
        """Evaluate a frame's RMS level at monotonic timestamp `now`."""
        elapsed = max(0.0, now - self._started_at)

        eps = 1e-9

        if self.max_listen_seconds > 0.0 and (elapsed + eps) >= self.max_listen_seconds:
            return SilenceDecision(
                should_stop=True,
                reason="max_listen_timeout",
                speech_detected=self._speech_detected,
                silence_elapsed=0.0,
            )

        # Ignore speaker bleed from the start feedback tone
        if (elapsed + eps) < self.tone_guard_seconds:
            return SilenceDecision(
                should_stop=False,
                reason=None,
                speech_detected=self._speech_detected,
                silence_elapsed=0.0,
            )

        if rms >= self.rms_threshold:
            self._silence_started_at = None
            if not self._speech_detected:
                if self._above_threshold_since is None:
                    self._above_threshold_since = now
                if ((now - self._above_threshold_since) + eps) >= self.speech_debounce_seconds:
                    self._speech_detected = True
            return SilenceDecision(
                should_stop=False,
                reason=None,
                speech_detected=self._speech_detected,
                silence_elapsed=0.0,
            )

        # Frame is below threshold (silence)
        self._above_threshold_since = None
        if self._speech_detected:
            if self._silence_started_at is None:
                self._silence_started_at = now
            silence_elapsed = max(0.0, now - self._silence_started_at)
            if (silence_elapsed + eps) >= self.silence_timeout_seconds:
                return SilenceDecision(
                    should_stop=True,
                    reason="silence_after_speech",
                    speech_detected=True,
                    silence_elapsed=silence_elapsed,
                )
            return SilenceDecision(
                should_stop=False,
                reason=None,
                speech_detected=True,
                silence_elapsed=silence_elapsed,
            )

        # No speech detected yet: stop automatically once initial grace period expires
        if (elapsed + eps) >= self.initial_grace_seconds:
            return SilenceDecision(
                should_stop=True,
                reason="grace_expired_no_speech",
                speech_detected=False,
                silence_elapsed=elapsed,
            )

        return SilenceDecision(
            should_stop=False,
            reason=None,
            speech_detected=False,
            silence_elapsed=elapsed,
        )
