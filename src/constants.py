"""Immutable project constants, closed allowlists, and default settings."""

from __future__ import annotations

APP_NAME = "hang-glider"
APP_DISPLAY_NAME = "Hang Glider"
SINGLE_INSTANCE_MUTEX = "Local\\hang-glider-single-instance-mutex"

# Strict closed list of allowed wake words (no arbitrary custom words permitted)
ALLOWED_WAKE_WORDS: tuple[str, ...] = (
    "skydive",
    "hey sky",
    "hey skydive",
    "computer",
    "assistant",
    "jarvis",
)
DEFAULT_WAKE_WORD: str = "skydive"

# Strict closed list of allowed stop words (no arbitrary custom words permitted)
ALLOWED_STOP_WORDS: tuple[str, ...] = (
    "stop sky",
    "stop skydive",
    "stop listening",
    "cancel",
)
DEFAULT_STOP_WORD: str = "stop sky"

# Strict closed list of stop modes
ALLOWED_STOP_MODES: tuple[str, ...] = (
    "keyword",
    "auto_silence",
    "both",
)
# Safe default for ChatGPT Skydive: auto-closes Skydive after 7 s of silence OR
# earlier when the user says the stop word, preventing idle usage consumption.
DEFAULT_STOP_MODE: str = "both"

STOP_MODE_LABELS: dict[str, str] = {
    "keyword": "Keyword Only",
    "auto_silence": "Auto Silence",
    "both": "Both",
}

# Local Vosk speech model metadata
VOSK_MODEL_NAME = "vosk-model-small-en-us-0.15"
VOSK_MODEL_URL = (
    "https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip"
)

# Strict closed list of launch modes
ALLOWED_LAUNCH_MODES: tuple[str, ...] = (
    "executable",
    "shortcut",
)
DEFAULT_LAUNCH_MODE: str = "executable"

# Default keyboard shortcuts and Windows process targeting
DEFAULT_SKYDIVE_LAUNCH_TARGET: str = (
    r"shell:AppsFolder\OpenAI.Codex_2p2nqsd0c76g0!Skydive"
)
DEFAULT_ACTIVATE_SHORTCUT: tuple[str, ...] = ("ctrl", "shift", "space")
DEFAULT_VOICE_TOGGLE_SHORTCUT: tuple[str, ...] = ("ctrl", "d")
DEFAULT_VOICE_TOGGLE_DELAY_MS: int = 1000
DEFAULT_AUTO_CONTINUE_TRIAL_PILL: bool = True
SKYDIVE_NOTICE_PILL_WAIT_SECONDS: float = 0.90
VOICE_SHORTCUT_PRESETS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Ctrl + D", ("ctrl", "d")),
    ("Ctrl + Shift + Space", ("ctrl", "shift", "space")),
    ("None (Open Only)", ()),
)
DEFAULT_TARGET_PROCESS_NAME: str = "ChatGPT.exe"
DEFAULT_SKYDIVE_PROCESS_NAME: str = "Skydive.exe"
DEFAULT_REQUIRE_TARGET_PROCESS: bool = True
DEFAULT_CLOSE_VIA_WINDOW: bool = True
DEFAULT_FORCE_CLOSE_ON_TIMEOUT: bool = True
DEFAULT_STOP_SHORTCUT: tuple[str, ...] = ("ctrl", "shift", "space")
FOREGROUND_WAIT_TIMEOUT_SECONDS: float = 1.2
SKYDIVE_LAUNCH_TIMEOUT_SECONDS: float = 3.5
SKYDIVE_CLOSE_WAIT_SECONDS: float = 1.0
SKYDIVE_POLL_ALIVE_INTERVAL_SECONDS: float = 1.0
# Legacy dict-format stop shortcut defaults (kept for backward compatibility)
DEFAULT_STOP_SHORTCUT_KEY: str = "esc"
DEFAULT_STOP_SHORTCUT_PRESSES: int = 2
DEFAULT_STOP_SHORTCUT_INTERVAL_MS: int = 150

# Default state machine, VAD, and audio parameters
DEFAULT_INITIAL_GRACE_SECONDS: float = 7.0
DEFAULT_SILENCE_TIMEOUT_SECONDS: float = 7.0
DEFAULT_SILENCE_RMS_THRESHOLD: float = 350.0
DEFAULT_COOLDOWN_SECONDS: float = 3.0
DEFAULT_MAX_LISTEN_SECONDS: float = 0.0
DEFAULT_SAMPLE_RATE: int = 16000
DEFAULT_SOUND_FEEDBACK: bool = True

# Internal signal-processing & polling tuning constants
AUDIO_FRAME_DURATION_SECONDS: float = 0.05  # 50 ms frames (800 samples @ 16 kHz)
SPEECH_ONSET_DEBOUNCE_SECONDS: float = 0.15
START_TONE_GUARD_SECONDS: float = 0.30
MIC_OPEN_SETTLE_SECONDS: float = 0.50
MIN_WORD_CONFIDENCE: float = 0.80
CONFIG_POLL_INTERVAL_SECONDS: float = 1.5
MIC_RECONNECT_INTERVAL_SECONDS: float = 2.0
STREAM_STALL_TIMEOUT_SECONDS: float = 3.0
