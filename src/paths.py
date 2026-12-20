"""Portable path helpers that work both from source and inside a PyInstaller .exe."""

from __future__ import annotations

import sys
from pathlib import Path

from src.constants import VOSK_MODEL_NAME


def is_frozen() -> bool:
    """Return True when running from a PyInstaller-packaged executable."""
    return bool(getattr(sys, "frozen", False))


def get_app_dir() -> Path:
    """Return the root directory where config.json, app.log, and models/ live.

    When packaged with PyInstaller (--onefile), this resolves to the folder
    containing hang-glider.exe rather than the temporary _MEIPASS directory,
    keeping configuration, logs, and downloaded models persistent and editable.
    """
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def get_config_path() -> Path:
    """Return the path to config.json."""
    return get_app_dir() / "config.json"


def get_log_path() -> Path:
    """Return the path to the rotating app.log file."""
    return get_app_dir() / "app.log"


def get_models_dir() -> Path:
    """Return the path to the local models directory."""
    return get_app_dir() / "models"


def get_vosk_model_dir() -> Path:
    """Return the expected directory for the Vosk English small model."""
    return get_models_dir() / VOSK_MODEL_NAME
