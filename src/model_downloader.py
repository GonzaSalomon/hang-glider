"""Auto-download and extract the local Vosk English small model if missing."""

from __future__ import annotations

import logging
import shutil
import sys
import threading
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable

# Allow running directly as `python src/model_downloader.py`
if __package__ in (None, ""):
    _repo_root = str(Path(__file__).resolve().parent.parent)
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)

from src.constants import VOSK_MODEL_NAME, VOSK_MODEL_URL
from src.paths import get_models_dir, get_vosk_model_dir

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[int, int | None], None]
_DOWNLOAD_LOCK = threading.Lock()
_CHUNK_SIZE = 64 * 1024  # 64 KiB


class ModelDownloadError(RuntimeError):
    """Raised when downloading or extracting the Vosk model fails."""


class DownloadCancelledError(ModelDownloadError):
    """Raised when a model download is cancelled before completion."""


def is_model_ready(model_dir: Path | None = None) -> bool:
    """Return True if the local Vosk model directory exists and looks complete."""
    target = model_dir or get_vosk_model_dir()
    if not target.is_dir():
        return False
    has_conf = (target / "conf").is_dir()
    has_am = (target / "am").is_dir()
    has_graph = (target / "graph").is_dir()
    return has_conf and (has_am or has_graph)


def _safe_extract_zip(zip_path: Path, destination: Path) -> None:
    """Extract a zip archive while guarding against path traversal (Zip Slip)."""
    dest_resolved = destination.resolve()
    with zipfile.ZipFile(zip_path, "r") as archive:
        for member in archive.infolist():
            member_path = (dest_resolved / member.filename).resolve()
            if not member_path.is_relative_to(dest_resolved):
                raise ModelDownloadError(
                    f"Refusing to extract unsafe archive path: {member.filename!r}"
                )
        archive.extractall(dest_resolved)


def _locate_extracted_model_dir(extract_root: Path) -> Path:
    """Find the extracted Vosk model directory inside the temporary extraction folder."""
    expected = extract_root / VOSK_MODEL_NAME
    if is_model_ready(expected):
        return expected

    for candidate in extract_root.iterdir():
        if candidate.is_dir() and is_model_ready(candidate):
            return candidate

    raise ModelDownloadError(
        f"Downloaded archive did not contain a valid Vosk model folder ({VOSK_MODEL_NAME})."
    )


def ensure_model(
    model_dir: Path | None = None,
    url: str = VOSK_MODEL_URL,
    progress_callback: ProgressCallback | None = None,
    stop_event: threading.Event | None = None,
) -> Path:
    """Ensure the Vosk model exists locally, downloading and extracting it if missing."""
    target_dir = model_dir or get_vosk_model_dir()
    if is_model_ready(target_dir):
        return target_dir

    with _DOWNLOAD_LOCK:
        # Re-check after acquiring lock in case another caller just finished
        if is_model_ready(target_dir):
            return target_dir

        models_root = target_dir.parent
        models_root.mkdir(parents=True, exist_ok=True)

        tmp_zip = models_root / f".{VOSK_MODEL_NAME}.download.zip.tmp"
        tmp_extract = models_root / f".{VOSK_MODEL_NAME}.extract.tmp"

        logger.info("Vosk model missing at %s. Downloading from %s", target_dir, url)
        try:
            if tmp_zip.exists():
                tmp_zip.unlink()
            if tmp_extract.exists():
                shutil.rmtree(tmp_extract, ignore_errors=True)

            request = urllib.request.Request(
                url,
                headers={"User-Agent": "hang-glider/1.0"},
            )
            with urllib.request.urlopen(request, timeout=30) as response:
                content_length = response.headers.get("Content-Length")
                total_bytes = int(content_length) if content_length and content_length.isdigit() else None
                downloaded = 0

                with tmp_zip.open("wb") as out_file:
                    while True:
                        if stop_event and stop_event.is_set():
                            raise DownloadCancelledError("Model download cancelled by user.")
                        chunk = response.read(_CHUNK_SIZE)
                        if not chunk:
                            break
                        out_file.write(chunk)
                        downloaded += len(chunk)
                        if progress_callback:
                            progress_callback(downloaded, total_bytes)

            if stop_event and stop_event.is_set():
                raise DownloadCancelledError("Model download cancelled before extraction.")

            logger.info("Extracting Vosk model archive to %s", target_dir)
            tmp_extract.mkdir(parents=True, exist_ok=True)
            _safe_extract_zip(tmp_zip, tmp_extract)

            extracted_dir = _locate_extracted_model_dir(tmp_extract)
            if target_dir.exists():
                shutil.rmtree(target_dir)
            shutil.move(str(extracted_dir), str(target_dir))

            if not is_model_ready(target_dir):
                raise ModelDownloadError(
                    f"Extracted model at {target_dir} is incomplete."
                )

            logger.info("Vosk model ready at %s", target_dir)
            return target_dir

        except DownloadCancelledError:
            logger.info("Vosk model download was cancelled.")
            raise
        except (urllib.error.URLError, OSError, zipfile.BadZipFile) as exc:
            logger.exception("Failed to download or extract Vosk model")
            raise ModelDownloadError(
                f"Failed to download Vosk model from {url}: {exc}"
            ) from exc
        finally:
            if tmp_zip.exists():
                try:
                    tmp_zip.unlink()
                except OSError:
                    pass
            if tmp_extract.exists():
                shutil.rmtree(tmp_extract, ignore_errors=True)


def render_cli_progress(downloaded: int, total: int | None) -> None:
    """Print an inline CLI progress bar to stdout."""
    mb_done = downloaded / (1024 * 1024)
    if total and total > 0:
        pct = min(100.0, (downloaded / total) * 100.0)
        mb_total = total / (1024 * 1024)
        bar_len = 28
        filled = int(bar_len * pct / 100.0)
        bar = "#" * filled + "-" * (bar_len - filled)
        sys.stdout.write(
            f"\rDownloading {VOSK_MODEL_NAME}: [{bar}] {pct:5.1f}% ({mb_done:.1f}/{mb_total:.1f} MB)"
        )
    else:
        sys.stdout.write(f"\rDownloading {VOSK_MODEL_NAME}: {mb_done:.1f} MB")
    sys.stdout.flush()


def ensure_model_cli(model_dir: Path | None = None) -> Path:
    """Ensure model exists locally, printing terminal progress if a download is needed."""
    target = model_dir or get_vosk_model_dir()
    if is_model_ready(target):
        return target

    print(f"Vosk model not found in '{get_models_dir()}'. Starting one-time download...")
    try:
        result = ensure_model(model_dir=target, progress_callback=render_cli_progress)
        print("\nModel downloaded and extracted successfully.")
        return result
    except Exception:
        print()
        raise


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    try:
        path = ensure_model_cli()
        print(f"Model ready at: {path}")
    except KeyboardInterrupt:
        print("\nCancelled.")
        sys.exit(130)
    except ModelDownloadError as err:
        print(f"Error: {err}", file=sys.stderr)
        sys.exit(1)
