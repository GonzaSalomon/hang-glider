"""Interactive microphone calibration and live wake/stop word tester for hang-glider.

Usage:
    python test_mic.py                 # Interactive mic selection + RMS meter + Vosk test
    python test_mic.py --list          # List available input microphones and exit
    python test_mic.py --rms-only      # Measure RMS levels without loading Vosk
    python test_mic.py --device 1      # Use device index 1 directly
"""

from __future__ import annotations

import argparse
import queue
import sys
import time
from datetime import datetime
from typing import Any

from src.audio_engine import resolve_input_device
from src.config import load_config
from src.constants import (
    ALLOWED_STOP_WORDS,
    ALLOWED_WAKE_WORDS,
    AUDIO_FRAME_DURATION_SECONDS,
)
from src.model_downloader import ensure_model_cli
from src.paths import get_config_path
from src.recognizer import KeywordRecognizer
from src.vad import calculate_rms


def list_input_devices(sd_module: Any) -> list[tuple[int, dict[str, Any]]]:
    """Return all PortAudio devices with at least one input channel."""
    devices = sd_module.query_devices()
    return [
        (idx, dev)
        for idx, dev in enumerate(devices)
        if dev.get("max_input_channels", 0) > 0
    ]


def print_input_devices(sd_module: Any) -> list[tuple[int, dict[str, Any]]]:
    """Display available Windows input devices."""
    input_devices = list_input_devices(sd_module)
    default_in = sd_module.default.device[0]

    print("\nAvailable input microphones:")
    if not input_devices:
        print("  (No input devices found)")
        return []

    for idx, dev in input_devices:
        marker = " [Windows Default]" if idx == default_in else ""
        channels = dev["max_input_channels"]
        rate = int(dev.get("default_samplerate", 0))
        print(f"  [{idx:>2}] {dev['name']} (ch={channels}, default_rate={rate} Hz){marker}")
    return input_devices


def select_device_interactively(
    sd_module: Any, configured_device: int | str | None
) -> int:
    """Prompt the user to pick a microphone or accept the configured/default device."""
    input_devices = print_input_devices(sd_module)
    if not input_devices:
        raise RuntimeError("No audio input microphones detected.")

    valid_indices = {idx for idx, _ in input_devices}
    default_label = (
        f"config value {configured_device!r}"
        if configured_device is not None
        else "Windows default"
    )
    prompt = f"\nSelect microphone index (or press Enter for {default_label}): "

    while True:
        try:
            choice = input(prompt).strip()
        except EOFError:
            choice = ""

        if not choice:
            resolved = resolve_input_device(sd_module, configured_device)
            assert resolved is not None
            return resolved

        if choice.isdigit() and int(choice) in valid_indices:
            return int(choice)

        print(f"Invalid selection {choice!r}. Enter one of: {sorted(valid_indices)}")


def format_rms_meter(rms: float, threshold: float, peak: float) -> str:
    """Format a compact single-line real-time RMS level bar."""
    bar_width = 24
    scale_max = max(threshold * 3.0, 1500.0)
    filled = min(bar_width, int((rms / scale_max) * bar_width))
    bar = "#" * filled + "-" * (bar_width - filled)
    activity = "SPEECH " if rms >= threshold else "SILENT "
    return (
        f"RMS: {rms:7.1f} [{bar}] {activity} "
        f"| threshold: {threshold:6.1f} | peak: {peak:7.1f}"
    )


def summarize_calibration(rms_samples: list[float], current_threshold: float) -> None:
    """Print observed ambient/speech statistics and a suggested threshold."""
    print("\n\n--- Calibration Summary ---")
    if not rms_samples:
        print("No audio frames captured.")
        return

    ordered = sorted(rms_samples)
    count = len(ordered)
    p25 = ordered[int(count * 0.25)]
    median = ordered[int(count * 0.50)]
    p95 = ordered[min(count - 1, int(count * 0.95))]
    peak = ordered[-1]

    print(f"Frames analyzed : {count}")
    print(f"Quiet floor P25 : {p25:.1f}")
    print(f"Median RMS      : {median:.1f}")
    print(f"Speech P95      : {p95:.1f}")
    print(f"Peak RMS        : {peak:.1f}")
    print(f"Current config  : silence_rms_threshold = {current_threshold:.1f}")

    # Suggest a midpoint safely above the ambient floor while below typical speech
    if p95 > p25 * 2.0:
        suggested = max(50.0, round(p25 + (p95 - p25) * 0.30, 1))
        print(f"Suggested value : silence_rms_threshold = {suggested:.1f}")
        print(
            "Tip: Keep the threshold roughly 2x-3x above your quiet room RMS "
            "and comfortably below normal speaking RMS."
        )
    else:
        print(
            "Tip: Try staying silent for 5 seconds and then speaking normally "
            "for 5 seconds to get a clearer noise-floor vs. speech separation."
        )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="hang-glider microphone calibration and wake/stop word test tool."
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="List available Windows input microphones and exit.",
    )
    parser.add_argument(
        "--device",
        type=str,
        default=None,
        help="Microphone device index or name substring (skips interactive prompt).",
    )
    parser.add_argument(
        "--rms-only",
        action="store_true",
        help="Only measure real-time RMS levels without loading the Vosk speech model.",
    )
    parser.add_argument(
        "--wake-word",
        type=str,
        default=None,
        choices=ALLOWED_WAKE_WORDS,
        help="Override wake word for this test session (closed allowlist).",
    )
    parser.add_argument(
        "--stop-word",
        type=str,
        default=None,
        choices=ALLOWED_STOP_WORDS,
        help="Override stop word for this test session (closed allowlist).",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()

    try:
        import sounddevice as sd
    except ImportError:
        print(
            "Error: 'sounddevice' is not installed. Run: pip install -r requirements.txt",
            file=sys.stderr,
        )
        return 1

    if args.list:
        print_input_devices(sd)
        return 0

    cfg = load_config(get_config_path(), create_if_missing=True)
    wake_word = args.wake_word or cfg.wake_word
    stop_word = args.stop_word or cfg.stop_word

    print("=== hang-glider Microphone Calibration & Keyword Test ===")
    print(f"Config file   : {get_config_path()}")
    print(f"Wake word     : '{wake_word}'")
    print(f"Stop word     : '{stop_word}'")
    print(f"Stop mode     : '{cfg.stop_mode}'")
    print(f"RMS threshold : {cfg.silence_rms_threshold:.1f}")
    print(f"Sample rate   : {cfg.sample_rate} Hz")

    if args.device is not None:
        requested: int | str = int(args.device) if args.device.isdigit() else args.device
        device_index = resolve_input_device(sd, requested)
    else:
        device_index = select_device_interactively(sd, cfg.audio_device)

    device_info = sd.query_devices(device_index)
    print(f"\nUsing microphone [{device_index}]: {device_info['name']}")

    recognizer: KeywordRecognizer | None = None
    if not args.rms_only:
        try:
            model_dir = ensure_model_cli()
            print("Loading Vosk restricted-grammar recognizer...")
            recognizer = KeywordRecognizer(
                model_dir=model_dir,
                sample_rate=cfg.sample_rate,
                wake_word=wake_word,
                stop_word=stop_word,
            )
            print("Recognizer ready.")
        except ImportError:
            print(
                "Error: 'vosk' is not installed. Run: pip install -r requirements.txt",
                file=sys.stderr,
            )
            return 1
        except Exception as exc:
            print(f"Error initializing Vosk recognizer: {exc}", file=sys.stderr)
            return 1

    print("\nCalibration tips:")
    print("  1. Stay silent for a few seconds and observe the quiet room RMS.")
    print("  2. Speak normally and ensure RMS rises clearly above the threshold.")
    if recognizer is not None:
        print(
            f"  3. Say '{wake_word}' or '{stop_word}' to test live keyword detection."
        )
    print("  4. Press Ctrl+C to stop and view a recommended silence_rms_threshold.\n")

    audio_queue: queue.Queue[bytes] = queue.Queue(maxsize=40)
    blocksize = max(160, int(cfg.sample_rate * AUDIO_FRAME_DURATION_SECONDS))

    def _callback(indata: bytes, frames: int, time_info: Any, status: Any) -> None:
        raw = bytes(indata)
        try:
            audio_queue.put_nowait(raw)
        except queue.Full:
            try:
                audio_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                audio_queue.put_nowait(raw)
            except queue.Full:
                pass

    rms_samples: list[float] = []
    peak_rms = 0.0
    last_wake_log = 0.0
    last_stop_log = 0.0

    try:
        with sd.RawInputStream(
            samplerate=cfg.sample_rate,
            blocksize=blocksize,
            device=device_index,
            channels=1,
            dtype="int16",
            callback=_callback,
        ):
            while True:
                try:
                    pcm = audio_queue.get(timeout=0.5)
                except queue.Empty:
                    continue

                rms = calculate_rms(pcm)
                rms_samples.append(rms)
                if rms > peak_rms:
                    peak_rms = rms

                meter_line = format_rms_meter(rms, cfg.silence_rms_threshold, peak_rms)
                sys.stdout.write(f"\r{meter_line}   ")
                sys.stdout.flush()

                if recognizer is not None:
                    now = time.monotonic()
                    if recognizer.process_wake_frame(pcm) and (now - last_wake_log) >= 1.0:
                        last_wake_log = now
                        ts = datetime.now().strftime("%H:%M:%S")
                        sys.stdout.write(
                            f"\r[{ts}] >>> WAKE WORD DETECTED: '{wake_word}' (RMS: {rms:.1f})\n"
                        )
                        sys.stdout.flush()

                    if recognizer.process_stop_frame(pcm) and (now - last_stop_log) >= 1.0:
                        last_stop_log = now
                        ts = datetime.now().strftime("%H:%M:%S")
                        sys.stdout.write(
                            f"\r[{ts}] >>> STOP WORD DETECTED: '{stop_word}' (RMS: {rms:.1f})\n"
                        )
                        sys.stdout.flush()

    except KeyboardInterrupt:
        summarize_calibration(rms_samples, cfg.silence_rms_threshold)
        return 0
    except Exception as exc:
        print(f"\nMicrophone stream error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
