"""Manage the 'Start with Windows' shortcut in the user's Windows Startup folder."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path

from src.constants import APP_DISPLAY_NAME, APP_NAME
from src.paths import get_app_dir, is_frozen

logger = logging.getLogger(__name__)


def get_startup_dir() -> Path:
    """Return the current user's Windows Startup folder path."""
    appdata = os.environ.get("APPDATA")
    if appdata:
        return (
            Path(appdata)
            / "Microsoft"
            / "Windows"
            / "Start Menu"
            / "Programs"
            / "Startup"
        )
    return (
        Path.home()
        / "AppData"
        / "Roaming"
        / "Microsoft"
        / "Windows"
        / "Start Menu"
        / "Programs"
        / "Startup"
    )


def get_startup_shortcut_path() -> Path:
    """Return the path to hang-glider's Windows Startup .lnk shortcut."""
    return get_startup_dir() / f"{APP_NAME}.lnk"


def is_startup_enabled() -> bool:
    """Return True if hang-glider is currently registered to start with Windows."""
    return get_startup_shortcut_path().is_file()


def _resolve_launch_command() -> tuple[Path, str, Path]:
    """Return (target_executable, arguments, working_directory) for the shortcut."""
    app_dir = get_app_dir()
    if is_frozen():
        return Path(sys.executable).resolve(), "", app_dir

    # In source/dev mode, prefer pythonw.exe so Windows startup does not flash a console
    python_exe = Path(sys.executable).resolve()
    pythonw_exe = python_exe.with_name("pythonw.exe")
    target = pythonw_exe if pythonw_exe.is_file() else python_exe
    return target, "-m src.main", app_dir


def set_startup_enabled(enabled: bool) -> bool:
    """Enable or disable automatic startup via the Windows Startup folder shortcut."""
    shortcut_path = get_startup_shortcut_path()

    if not enabled:
        if shortcut_path.exists():
            try:
                shortcut_path.unlink()
                logger.info("Removed Windows Startup shortcut: %s", shortcut_path)
            except OSError as exc:
                logger.error("Failed to remove Windows Startup shortcut: %s", exc)
                return is_startup_enabled()
        return False

    if sys.platform != "win32":
        logger.warning("Start with Windows is only supported on Windows.")
        return False

    shortcut_path.parent.mkdir(parents=True, exist_ok=True)
    target, arguments, working_dir = _resolve_launch_command()

    ps_script = (
        "$ws = New-Object -ComObject WScript.Shell; "
        "$sc = $ws.CreateShortcut($env:HG_SHORTCUT_PATH); "
        "$sc.TargetPath = $env:HG_TARGET_PATH; "
        "$sc.Arguments = $env:HG_ARGUMENTS; "
        "$sc.WorkingDirectory = $env:HG_WORKING_DIR; "
        "$sc.Description = $env:HG_DESCRIPTION; "
        "$sc.Save()"
    )
    env = os.environ.copy()
    env.update(
        {
            "HG_SHORTCUT_PATH": str(shortcut_path),
            "HG_TARGET_PATH": str(target),
            "HG_ARGUMENTS": arguments,
            "HG_WORKING_DIR": str(working_dir),
            "HG_DESCRIPTION": f"{APP_DISPLAY_NAME} - Local Skydive Wake-Word Listener",
        }
    )

    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-WindowStyle",
                "Hidden",
                "-Command",
                ps_script,
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=creation_flags,
            check=False,
        )
        if result.returncode != 0:
            logger.error(
                "Failed to create Windows Startup shortcut (exit %d): %s",
                result.returncode,
                result.stderr.strip(),
            )
            return False
        logger.info("Created Windows Startup shortcut: %s -> %s", shortcut_path, target)
        return shortcut_path.is_file()
    except (OSError, subprocess.SubprocessError) as exc:
        logger.error("Error creating Windows Startup shortcut: %s", exc)
        return False
