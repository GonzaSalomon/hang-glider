"""Windows process and foreground-window safety guards using pure ctypes (no dependencies).

Ensures hang-glider never leaks synthetic shortcuts (especially Ctrl+D or Ctrl+Shift+Space)
into unrelated applications like browsers, IDEs, or File Explorer, and supports detecting,
focusing, and gracefully closing the real Skydive.exe overlay window.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import logging
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)

_TH32CS_SNAPPROCESS = 0x00000002
_PROCESS_TERMINATE = 0x0001
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_TOKEN_QUERY = 0x0008
_TOKEN_INTEGRITY_LEVEL = 25
_SECURITY_MANDATORY_HIGH_RID = 0x3000
_SW_SHOWNORMAL = 1
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_WM_CLOSE = 0x0010
_IGNORED_WINDOW_CLASSES = frozenset({"ime", "msctfime ui", "default ime"})
_AUTO_SKYDIVE_APPS_FOLDER = r"shell:AppsFolder\OpenAI.Codex_2p2nqsd0c76g0!Skydive"
_AUTO_SKYDIVE_ALIAS = "openai-skydive-taskbar.exe"

WindowInfo = tuple[int, str, str, tuple[int, int, int, int]]


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


def is_process_running(process_name: str) -> bool:
    """Return True if a Windows process matching process_name (e.g. 'ChatGPT.exe') is running."""
    if not process_name:
        return True
    if sys.platform != "win32":
        return True

    target = process_name.strip().lower()
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    snapshot = kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == _INVALID_HANDLE_VALUE:
        logger.debug("CreateToolhelp32Snapshot failed while checking %r", process_name)
        return False

    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        if not kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            return False
        while True:
            if entry.szExeFile.lower() == target:
                return True
            if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                break
        return False
    finally:
        kernel32.CloseHandle(snapshot)


def _get_process_basename(pid: int) -> str | None:
    """Return the executable basename for a given Windows PID, or None."""
    if not pid or sys.platform != "win32":
        return None
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        buf_size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(buf_size.value)
        if not kernel32.QueryFullProcessImageNameW(
            handle, 0, buf, ctypes.byref(buf_size)
        ):
            return None
        return os.path.basename(buf.value)
    finally:
        kernel32.CloseHandle(handle)


def get_foreground_process_name() -> str | None:
    """Return the executable basename (e.g. 'ChatGPT.exe') of the active foreground window."""
    if sys.platform != "win32":
        return None

    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    user32.GetForegroundWindow.restype = wintypes.HWND
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return None

    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return _get_process_basename(pid.value)


def wait_for_foreground_process(
    process_name: str,
    timeout_seconds: float = 1.2,
    poll_interval: float = 0.04,
    get_foreground_fn: Callable[[], str | None] = get_foreground_process_name,
    clock: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> bool:
    """Wait up to timeout_seconds until the foreground window belongs to process_name."""
    if not process_name:
        return True
    target = process_name.strip().lower()
    deadline = clock() + max(0.0, timeout_seconds)

    while True:
        current = get_foreground_fn()
        if current is not None and current.strip().lower() == target:
            return True
        if clock() >= deadline:
            return False
        sleep_fn(poll_interval)


def find_process_windows(
    process_name: str, visible_only: bool = True
) -> list[WindowInfo]:
    """Enumerate top-level windows belonging to process_name.

    Returns a list of (hwnd, class_name, title, (left, top, width, height)).
    """
    if not process_name or sys.platform != "win32":
        return []

    target = process_name.strip().lower()
    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    results: list[WindowInfo] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _enum_callback(hwnd: int, _lparam: int) -> bool:
        if visible_only and not user32.IsWindowVisible(hwnd):
            return True
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        exe = _get_process_basename(pid.value)
        if not exe or exe.lower() != target:
            return True

        cbuf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, cbuf, 256)
        tlen = user32.GetWindowTextLengthW(hwnd)
        tbuf = ctypes.create_unicode_buffer(tlen + 1)
        user32.GetWindowTextW(hwnd, tbuf, tlen + 1)
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        width = max(0, rect.right - rect.left)
        height = max(0, rect.bottom - rect.top)
        results.append((int(hwnd), cbuf.value, tbuf.value, (rect.left, rect.top, width, height)))
        return True

    user32.EnumWindows(_enum_callback, 0)
    return results


def _pick_best_onscreen_window(windows: list[WindowInfo]) -> int | None:
    """Select the primary on-screen interactive window (preferring Skydive WinUI bar)."""
    candidates: list[tuple[int, int]] = []
    for hwnd, class_name, title, (left, _top, width, height) in windows:
        if left <= -10000 or width <= 100 or height <= 20:
            continue
        cls_low = class_name.lower()
        title_low = title.lower()
        if cls_low in _IGNORED_WINDOW_CLASSES:
            continue
        score = 0
        if title_low == "skydive":
            score += 4
        if class_name == "WinUIDesktopWin32WindowClass":
            score += 3
        elif "overlay" not in cls_low:
            score += 1
        candidates.append((score, hwnd))

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def wait_for_process_window(
    process_name: str,
    timeout_seconds: float = 2.5,
    poll_interval: float = 0.05,
    find_windows_fn: Callable[[str, bool], list[WindowInfo]] = find_process_windows,
    clock: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> int | None:
    """Poll until a visible on-screen window for process_name appears, returning its HWND."""
    if not process_name:
        return None
    deadline = clock() + max(0.0, timeout_seconds)
    while True:
        best_hwnd = _pick_best_onscreen_window(find_windows_fn(process_name, True))
        if best_hwnd is not None:
            return best_hwnd
        if clock() >= deadline:
            return None
        sleep_fn(poll_interval)


def focus_process_window(process_name: str, hwnd: int | None = None) -> bool:
    """Focus process_name's window cleanly (handling AttachThreadInput fallback on Win32)."""
    if not process_name:
        return False
    if sys.platform != "win32":
        return False

    target = process_name.strip().lower()
    current_fg = get_foreground_process_name()
    if current_fg is not None and current_fg.strip().lower() == target:
        return True

    target_hwnd = hwnd
    if target_hwnd is None:
        target_hwnd = _pick_best_onscreen_window(
            find_process_windows(process_name, visible_only=True)
        )
    if target_hwnd is None:
        return False

    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]

    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.BringWindowToTop.restype = wintypes.BOOL
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    user32.AttachThreadInput.restype = wintypes.BOOL
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD

    user32.SetForegroundWindow(target_hwnd)
    after = get_foreground_process_name()
    if after is not None and after.strip().lower() == target:
        return True

    fg_hwnd = user32.GetForegroundWindow()
    fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
    cur_tid = kernel32.GetCurrentThreadId()
    attached = False
    try:
        if fg_tid and fg_tid != cur_tid:
            attached = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
        user32.BringWindowToTop(target_hwnd)
        user32.SetForegroundWindow(target_hwnd)
    except Exception:
        logger.debug("AttachThreadInput focus fallback raised an error", exc_info=True)
    finally:
        if attached:
            user32.AttachThreadInput(cur_tid, fg_tid, False)

    after_fallback = get_foreground_process_name()
    return after_fallback is not None and after_fallback.strip().lower() == target


def close_process_windows(process_name: str) -> int:
    """Post WM_CLOSE to real UI top-level windows belonging to process_name."""
    if not process_name or sys.platform != "win32":
        return 0

    windows = find_process_windows(process_name, visible_only=False)
    prioritized: list[tuple[int, int]] = []
    for hwnd, class_name, title, _rect in windows:
        cls_low = class_name.lower()
        if cls_low in _IGNORED_WINDOW_CLASSES:
            continue
        priority = 0
        if title.strip().lower() == "skydive" and cls_low.startswith("openai.skydive.taskbar"):
            priority = 3
        elif title.strip().lower() == "skydive":
            priority = 2
        elif class_name == "WinUIDesktopWin32WindowClass":
            priority = 1
        prioritized.append((priority, hwnd))

    prioritized.sort(key=lambda item: item[0], reverse=True)
    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    user32.PostMessageW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    ]
    user32.PostMessageW.restype = wintypes.BOOL

    posted = 0
    for _prio, hwnd in prioritized:
        try:
            if user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0):
                posted += 1
        except Exception:
            logger.debug("Failed posting WM_CLOSE to hwnd=%s", hex(hwnd), exc_info=True)
    return posted


def wait_for_process_exit(
    process_name: str,
    timeout_seconds: float = 0.6,
    poll_interval: float = 0.05,
    is_running_fn: Callable[[str], bool] = is_process_running,
    clock: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> bool:
    """Wait up to timeout_seconds until process_name is no longer running."""
    if not process_name:
        return True
    deadline = clock() + max(0.0, timeout_seconds)
    while True:
        if not is_running_fn(process_name):
            return True
        if clock() >= deadline:
            return False
        sleep_fn(poll_interval)


def _resolve_executable_path(target: str) -> str | None:
    """Resolve an executable path, PATH alias, or WindowsApps alias."""
    candidate = Path(target)
    if candidate.is_file():
        return str(candidate)

    found = shutil.which(target)
    if found:
        return found

    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            alias_path = Path(local_app_data) / "Microsoft" / "WindowsApps" / target
            if alias_path.exists():
                return str(alias_path)
    return None


def _launch_apps_folder_uri(uri: str) -> bool:
    """Launch a shell:AppsFolder\\... MSIX entry cleanly on Windows."""
    try:
        os.startfile(uri)  # type: ignore[attr-defined]
        return True
    except OSError as exc:
        logger.debug("os.startfile(%r) failed (%s); trying explorer.exe fallback.", uri, exc)
    try:
        subprocess.Popen(["explorer.exe", uri])
        return True
    except OSError as exc:
        logger.error("Failed to launch AppsFolder target %r: %s", uri, exc)
        return False


def launch_skydive_target(target: str) -> bool:
    """Launch Skydive directly via shell:AppsFolder MSIX entry or executable path."""
    if sys.platform != "win32":
        return False

    cleaned = target.strip()
    if not cleaned:
        logger.error("skydive_launch_target is empty.")
        return False

    if cleaned.lower() == "auto":
        if _launch_apps_folder_uri(_AUTO_SKYDIVE_APPS_FOLDER):
            return True
        resolved_alias = _resolve_executable_path(_AUTO_SKYDIVE_ALIAS)
        if resolved_alias:
            cleaned = resolved_alias
        else:
            return False

    if cleaned.lower().startswith("shell:appsfolder\\"):
        return _launch_apps_folder_uri(cleaned)

    resolved = _resolve_executable_path(cleaned)
    if not resolved:
        logger.error("Skydive executable target not found: %r", cleaned)
        return False

    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        subprocess.Popen([resolved], creationflags=creation_flags)
        return True
    except OSError as exc:
        logger.error("Failed to launch Skydive executable %r: %s", resolved, exc)
        return False


def _get_pid_integrity_level(pid: int) -> int | None:
    """Return the Windows mandatory integrity RID for pid (e.g. 0x2000 Medium, 0x3000 High)."""
    if not pid or sys.platform != "win32":
        return None

    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    advapi32 = ctypes.windll.advapi32  # type: ignore[attr-defined]

    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)
    advapi32.GetSidSubAuthorityCount.argtypes = [ctypes.c_void_p]
    advapi32.GetSidSubAuthority.restype = ctypes.POINTER(wintypes.DWORD)
    advapi32.GetSidSubAuthority.argtypes = [ctypes.c_void_p, wintypes.DWORD]

    process_handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not process_handle:
        return None

    token_handle = wintypes.HANDLE()
    try:
        if not advapi32.OpenProcessToken(
            process_handle, _TOKEN_QUERY, ctypes.byref(token_handle)
        ):
            return None
        needed = wintypes.DWORD(0)
        buf = ctypes.create_string_buffer(256)
        if not advapi32.GetTokenInformation(
            token_handle,
            _TOKEN_INTEGRITY_LEVEL,
            buf,
            len(buf),
            ctypes.byref(needed),
        ):
            return None
        sid_ptr = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]
        if not sid_ptr:
            return None
        count_ptr = advapi32.GetSidSubAuthorityCount(sid_ptr)
        if not count_ptr or count_ptr[0] == 0:
            return None
        rid_ptr = advapi32.GetSidSubAuthority(sid_ptr, count_ptr[0] - 1)
        if not rid_ptr:
            return None
        return int(rid_ptr[0])
    except Exception:
        logger.debug("Failed querying integrity level for pid=%d", pid, exc_info=True)
        return None
    finally:
        if token_handle:
            kernel32.CloseHandle(token_handle)
        kernel32.CloseHandle(process_handle)


def get_current_integrity_level() -> int | None:
    """Return the Windows mandatory integrity RID of the current process."""
    if sys.platform != "win32":
        return None
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    kernel32.GetCurrentProcessId.restype = wintypes.DWORD
    return _get_pid_integrity_level(int(kernel32.GetCurrentProcessId()))


def is_process_elevated() -> bool:
    """Return True if the current process runs at High Integrity (Administrator) or higher."""
    if sys.platform != "win32":
        return False
    return (get_current_integrity_level() or 0) >= _SECURITY_MANDATORY_HIGH_RID


def get_process_integrity_level(process_name: str) -> int | None:
    """Return the highest mandatory integrity RID among running processes matching process_name."""
    if not process_name or sys.platform != "win32":
        return None

    target = process_name.strip().lower()
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    snapshot = kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == _INVALID_HANDLE_VALUE:
        return None

    pids: list[int] = []
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        if kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            while True:
                if entry.szExeFile.lower() == target:
                    pids.append(int(entry.th32ProcessID))
                if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                    break
    finally:
        kernel32.CloseHandle(snapshot)

    highest: int | None = None
    for pid in pids:
        il = _get_pid_integrity_level(pid)
        if il is not None and (highest is None or il > highest):
            highest = il
    return highest


def is_uipi_blocked(
    target_process_name: str,
    current_il_fn: Callable[[], int | None] = get_current_integrity_level,
    target_il_fn: Callable[[str], int | None] = get_process_integrity_level,
) -> bool:
    """Return True if Windows UIPI blocks SendInput from this process to target_process_name."""
    if not target_process_name or not target_process_name.strip():
        return False
    cur_il = current_il_fn()
    target_il = target_il_fn(target_process_name)
    if not isinstance(cur_il, int) or not isinstance(target_il, int):
        return False
    return cur_il < target_il


def relaunch_as_admin(extra_args: str = "--restarting") -> bool:
    """Relaunch hang-glider elevated via official Windows UAC (ShellExecuteW 'runas')."""
    if sys.platform != "win32":
        return False

    if getattr(sys, "frozen", False):
        exe = sys.executable
        params = extra_args
        cwd = str(Path(sys.executable).resolve().parent)
    else:
        exe = sys.executable
        main_script = Path(__file__).resolve().parent / "main.py"
        params = f'"{main_script}" {extra_args}'.strip()
        cwd = str(Path(__file__).resolve().parent.parent)

    shell32 = ctypes.windll.shell32  # type: ignore[attr-defined]
    shell32.ShellExecuteW.argtypes = [
        wintypes.HWND,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        ctypes.c_int,
    ]
    shell32.ShellExecuteW.restype = ctypes.c_void_p

    res = shell32.ShellExecuteW(None, "runas", exe, params, cwd, _SW_SHOWNORMAL)
    return int(res or 0) > 32


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUT_UNION)]


def _pick_skydive_notice_pill(windows: list[WindowInfo]) -> WindowInfo | None:
    """Return the visible on-screen 'Skydive task' pause/continue notice pill if present."""
    for info in windows:
        _hwnd, class_name, title, (left, _top, width, height) = info
        if (
            class_name == "WinUIDesktopWin32WindowClass"
            and title.strip().lower() == "skydive task"
            and left > -10000
            and 140 <= width <= 650
            and 18 <= height <= 72
        ):
            return info
    return None


def _compute_continue_button_point(
    rect: tuple[int, int, int, int], dpi: int = 96
) -> tuple[int, int]:
    """Compute the screen center of the blue 'Continue' button inside a notice pill."""
    left, top, width, height = rect
    scale = max(0.5, dpi / 96.0)
    offset_from_right = int(round(34 * scale))
    click_x = max(
        left + width // 2,
        min(left + width - 6, left + width - offset_from_right),
    )
    click_y = top + height // 2
    return (click_x, click_y)


def find_skydive_notice_pill(
    process_name: str,
    find_windows_fn: Callable[[str, bool], list[WindowInfo]] = find_process_windows,
) -> WindowInfo | None:
    """Return the currently visible Skydive notice pill WindowInfo, or None."""
    if not process_name:
        return None
    return _pick_skydive_notice_pill(find_windows_fn(process_name, True))


def wait_for_skydive_notice_pill(
    process_name: str,
    timeout_seconds: float = 0.90,
    poll_interval: float = 0.08,
    find_windows_fn: Callable[[str, bool], list[WindowInfo]] = find_process_windows,
    clock: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> WindowInfo | None:
    """Poll up to timeout_seconds for a Skydive notice pill to appear."""
    if not process_name:
        return None
    deadline = clock() + max(0.0, timeout_seconds)
    while True:
        pill = find_skydive_notice_pill(process_name, find_windows_fn=find_windows_fn)
        if pill is not None:
            return pill
        if clock() >= deadline:
            return None
        sleep_fn(poll_interval)


def click_skydive_notice_continue(process_name: str, pill: WindowInfo) -> bool:
    """Click the 'Continue' button on a verified Skydive notice pill and restore cursor."""
    if sys.platform != "win32" or not process_name or pill is None:
        return False

    hwnd, _cls, _title, rect = pill
    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    user32.GetDpiForWindow.argtypes = [wintypes.HWND]
    user32.GetDpiForWindow.restype = wintypes.UINT
    user32.WindowFromPoint.argtypes = [wintypes.POINT]
    user32.WindowFromPoint.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    user32.GetCursorPos.restype = wintypes.BOOL
    user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
    user32.SetCursorPos.restype = wintypes.BOOL
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int
    user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
    user32.SendInput.restype = wintypes.UINT

    try:
        dpi = int(user32.GetDpiForWindow(hwnd) or 96)
    except Exception:
        dpi = 96

    click_x, click_y = _compute_continue_button_point(rect, dpi=dpi)

    hit_hwnd = user32.WindowFromPoint(wintypes.POINT(click_x, click_y))
    hit_pid = wintypes.DWORD(0)
    if hit_hwnd:
        user32.GetWindowThreadProcessId(hit_hwnd, ctypes.byref(hit_pid))
    hit_proc = _get_process_basename(int(hit_pid.value))
    if hit_proc is None or hit_proc.strip().lower() != process_name.strip().lower():
        logger.warning(
            "Skipped clicking Continue on notice pill: point (%d, %d) belongs to %r (expected %s).",
            click_x,
            click_y,
            hit_proc,
            process_name,
        )
        return False

    vx = int(user32.GetSystemMetrics(76))  # SM_XVIRTUALSCREEN
    vy = int(user32.GetSystemMetrics(77))  # SM_YVIRTUALSCREEN
    vw = max(1, int(user32.GetSystemMetrics(78)) - 1)  # SM_CXVIRTUALSCREEN - 1
    vh = max(1, int(user32.GetSystemMetrics(79)) - 1)  # SM_CYVIRTUALSCREEN - 1

    def _send_mouse(px: int, py: int, flags: int) -> None:
        ax = int((px - vx) * 65535 / vw)
        ay = int((py - vy) * 65535 / vh)
        inp = _INPUT(
            type=0,
            u=_INPUT_UNION(
                mi=_MOUSEINPUT(
                    dx=ax,
                    dy=ay,
                    mouseData=0,
                    dwFlags=flags | 0x4000 | 0x8000,  # VIRTUALDESK | ABSOLUTE
                    time=0,
                    dwExtraInfo=0,
                )
            ),
        )
        user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))

    orig = wintypes.POINT()
    has_orig = bool(user32.GetCursorPos(ctypes.byref(orig)))
    try:
        _send_mouse(click_x, click_y, 0x0001)  # MOUSEEVENTF_MOVE
        time.sleep(0.05)
        _send_mouse(click_x, click_y, 0x0001 | 0x0002)  # LEFTDOWN
        time.sleep(0.04)
        _send_mouse(click_x, click_y, 0x0001 | 0x0004)  # LEFTUP
        time.sleep(0.05)
    finally:
        if has_orig:
            _send_mouse(int(orig.x), int(orig.y), 0x0001)
            user32.SetCursorPos(int(orig.x), int(orig.y))

    logger.info(
        "Clicked Continue on Skydive notice pill at (%d, %d) (rect=%s).",
        click_x,
        click_y,
        rect,
    )
    return True


def terminate_process(process_name: str) -> int:
    """Strictly terminate processes whose executable basename matches process_name.

    Used only as a fallback if WM_CLOSE does not exit Skydive.exe in time.
    """
    if not process_name or sys.platform != "win32":
        return 0

    target = process_name.strip().lower()
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.TerminateProcess.restype = wintypes.BOOL
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    snapshot = kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == _INVALID_HANDLE_VALUE:
        logger.debug("CreateToolhelp32Snapshot failed while terminating %r", process_name)
        return 0

    pids: list[int] = []
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        if kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            while True:
                if entry.szExeFile.lower() == target:
                    pids.append(int(entry.th32ProcessID))
                if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                    break
    finally:
        kernel32.CloseHandle(snapshot)

    terminated = 0
    for pid in pids:
        handle = kernel32.OpenProcess(_PROCESS_TERMINATE, False, pid)
        if not handle:
            continue
        try:
            if kernel32.TerminateProcess(handle, 0):
                terminated += 1
        except Exception:
            logger.debug("TerminateProcess failed for pid=%d", pid, exc_info=True)
        finally:
            kernel32.CloseHandle(handle)
    return terminated
