"""Output modes shared by the desktop tabs and the download workers."""
from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
import os
import tempfile

from . import converter as cv

ORIGINAL = "Original"
PREMIERE = "MP4 · Premiere Pro"
AUDIO = "MP3 · Audio only"
PHONE_3GP = "3GP · Keypad phone"
PHONE_3G2 = "3G2 · Keypad phone"
ALL = "All four formats"

MODES = {
    PREMIERE: ("mp4",),
    AUDIO: ("mp3",),
    PHONE_3GP: ("3gp",),
    PHONE_3G2: ("3g2",),
    ALL: ("mp4", "mp3", "3gp", "3g2"),
    ORIGINAL: (),
}
PHONE_MODES = {PHONE_3GP, PHONE_3G2}


def saved_mode(data: dict, tab: str) -> str:
    mode = data.get(f"{tab}_output")
    if mode in MODES:
        return mode
    if not data.get("convert_enabled", True):
        return ORIGINAL
    return PHONE_3G2 if data.get("convert_3gp", False) else PREMIERE


def source_label(mode: str, audio: bool, height: int | None) -> str:
    if audio:
        return "audio"
    if mode in PHONE_MODES:
        return "mobile"
    label = f"{height}p" if height else "best"
    return f"original-{label}" if mode == ORIGINAL else label


def validate_formats(formats: tuple[str, ...]) -> None:
    if {"3gp", "3g2"}.intersection(formats) and not cv.mobile_conversion_available():
        raise RuntimeError("FFmpeg needs the MPEG-4 and libopencore_amrnb encoders for 3GP/3G2.")


def export_outputs(source, formats, preset, delete_original, progress, cancelled,
                   *, source_compatible=None, conversion_slot=nullcontext):
    """Create all requested derivatives from one source before removing it."""
    source = Path(source)
    if not source.is_file():
        raise RuntimeError("Final downloaded file was not found.")

    # Reuse a compatible source; use FFprobe to verify the container,
    # pixel format and audio codec as well as the video codec.
    use_source = "mp4" in formats and (
        cv.is_premiere_mp4(source) if source_compatible is None else source_compatible)
    if formats == ("mp4",) and use_source:
        return [str(source)]
    outputs = []
    created = []
    with tempfile.TemporaryDirectory(prefix=".exports-", dir=source.parent) as stage:
        prepared = []
        for index, ext in enumerate(formats):
            if cancelled.is_set():
                raise RuntimeError("Conversion cancelled")
            if ext == "mp4" and use_source:
                prepared.append((ext, source))
                continue

            def report(fraction, speed, info, index=index, ext=ext):
                progress((index + fraction) / len(formats), speed,
                         f"{ext.upper()} ({index + 1}/{len(formats)}) · {info}")

            staged = Path(stage) / f"output.{ext}"
            if ext == "mp4":
                cv.encode_premiere(str(source), str(staged), report, cancelled, preset,
                                   conversion_slot=conversion_slot)
                if not cv.is_premiere_mp4(staged):
                    raise RuntimeError("FFmpeg did not produce a Premiere-compatible MP4.")
            else:
                if ext == "mp3":
                    cmd = [cv.get_ffmpeg_path(), "-y", "-nostdin", "-progress",
                           "pipe:1", "-i", str(source), "-vn", "-c:a", "libmp3lame",
                           *(["-b:a", "192k"] if formats == ("mp3",) else ["-q:a", "2"]),
                           str(staged)]
                else:
                    cmd = cv._build_mobile_ffmpeg_command(str(source), str(staged))
                duration = cv.probe_duration(str(source)) or 0
                with conversion_slot("CPU"):
                    cv._run_ffmpeg(cmd, str(staged), duration, report, cancelled)
                if not cv.probe_duration(str(staged)):
                    raise RuntimeError(f"FFmpeg produced an invalid {ext.upper()} file.")
            prepared.append((ext, staged))

        if cancelled.is_set():
            raise RuntimeError("Conversion cancelled")
        try:
            for ext, staged in prepared:
                if staged == source:
                    outputs.append(str(source))
                    continue
                destination = Path(cv._unique_output_path(str(source.with_suffix(f".{ext}"))))
                # Reserve the name without clobbering another concurrent download.
                while True:
                    try:
                        with destination.open("xb"):
                            pass
                        break
                    except FileExistsError:
                        destination = Path(cv._unique_output_path(str(source.with_suffix(f".{ext}"))))
                created.append(destination)
                os.replace(staged, destination)
                outputs.append(str(destination))
        except OSError:
            for destination in created:
                destination.unlink(missing_ok=True)
            raise

    if delete_original and not use_source:
        try:
            source.unlink()
        except OSError as exc:
            cv.logger.warning("Could not delete source %s: %s", source, exc)
    return outputs
