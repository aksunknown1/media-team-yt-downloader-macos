"""
Premiere Pro / 3GP format converter
===================================

Handles conversion of downloaded YouTube videos to formats that Adobe
Premiere Pro can import natively, and to the 3GP2 (keypad-phone) profile
used by the UI's "Convert to 3GP" option.

The problem
-----------
YouTube serves high-resolution videos (1440p, 4K) in codecs that
Premiere Pro doesn't support well:
- VP9 (usually in .webm containers)
- AV1 (in .webm or .mp4 containers)

For resolutions ≤1080p, YouTube almost always offers H.264 in MP4,
which Premiere imports natively — no conversion needed.

The solution
------------
1. **Smart format selection at download time:**
   - For ≤1080p: force yt-dlp to prefer ``avc1`` (H.264) in ``mp4``.
     This almost always succeeds, so no conversion is needed.
   - For >1080p: prefer H.264 if available, but fall back to VP9/AV1
     (which is the only option for most 4K content).

2. **Post-download codec probe:**
   After downloading, we check the file's actual video codec using
   ``ffprobe``. If it's H.264, we're done. If it's VP9 or AV1, we
   convert.

3. **FFmpeg conversion with progress:**
   Run FFmpeg as a subprocess with ``-progress pipe:1`` to get
   structured progress output. Parse ``out_time`` and compare to the
   video's duration to compute a percentage.

Playlist handling
-----------------
Each video is handled independently. The chosen quality acts as a
*ceiling* (``height<=2160`` for 4K), so if a video only offers 1080p,
yt-dlp naturally picks 1080p H.264 — no conversion needed for that
video. Videos with 4K VP9 get converted; videos with 1080p H.264
don't. The two can be mixed freely in the same playlist download.
"""

from __future__ import annotations

from contextlib import nullcontext
import json
import logging
import os
import re
import subprocess
import threading
from typing import Callable, Optional

from .platform_utils import get_subprocess_kwargs
from .ffmpeg_installer import get_ffmpeg_path, get_ffprobe_path

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Conversion targets — the user picks one of these in the UI.
TARGET_PREMIERE = "premiere"   # H.264 MP4 for Premiere Pro
# "Mobile" is labelled 3GP in the UI. Internally it produces a 3GP2-style
# file: MPEG-4 Part 2 (Simple Profile) video + AMR-NB audio in a .3g2
# container, QVGA 320x240 at 24 fps. This matches the profile produced by
# common 3GP2 converters (major brand "mp42") that feature phones accept.
TARGET_MOBILE = "mobile"

# Codecs that Premiere Pro supports natively (no conversion needed).
PREMIERE_READY_CODECS = {"h264", "avc1", "mpeg4", "hevc"}

# Codecs that need conversion.
CODECS_NEEDING_CONVERSION = {"vp9", "av1", "vp8", "theora"}


# ---------------------------------------------------------------------------
# Quality presets
# ---------------------------------------------------------------------------

class QualityPreset:
    """A conversion quality preset.

    Maps a user-friendly name to the specific FFmpeg parameters for both
    VideoToolbox (GPU) and libx264 (CPU) encoders.
    """

    def __init__(
        self,
        label: str,
        hardware_bitrate: str,
        x264_preset: str,
        x264_crf: int,
    ) -> None:
        self.label = label
        self.hardware_bitrate = hardware_bitrate
        self.x264_preset = x264_preset
        self.x264_crf = x264_crf


# The three quality presets offered in the UI.
# - "fast": prioritizes speed, slightly lower quality
# - "balanced": good speed/quality tradeoff (default)
# - "hq": best quality, slower encoding
QUALITY_PRESETS: list[QualityPreset] = [
    QualityPreset(
        label="Fast (lower quality)",
        hardware_bitrate="16M",
        x264_preset="fast",
        x264_crf=23,
    ),
    QualityPreset(
        label="Balanced (recommended)",
        hardware_bitrate="32M",
        x264_preset="medium",
        x264_crf=20,
    ),
    QualityPreset(
        label="High Quality (slower)",
        hardware_bitrate="48M",
        x264_preset="slow",
        x264_crf=18,
    ),
]

# Default preset index (Balanced).
DEFAULT_PRESET_INDEX = 1


def get_preset_by_label(label: str) -> QualityPreset:
    """Return the :class:`QualityPreset` matching *label*.

    Falls back to the default (Balanced) if the label isn't found.
    """
    for preset in QUALITY_PRESETS:
        if preset.label == label:
            return preset
    return QUALITY_PRESETS[DEFAULT_PRESET_INDEX]


# ---------------------------------------------------------------------------
# VideoToolbox detection
# ---------------------------------------------------------------------------

# Cache the VideoToolbox availability check so we only run `ffmpeg -encoders` once.
_videotoolbox_available: Optional[bool] = None
_mobile_encoder_available: Optional[bool] = None


def is_videotoolbox_available() -> bool:
    """Check whether FFmpeg exposes the macOS H.264 hardware encoder."""
    global _videotoolbox_available
    if _videotoolbox_available is not None:
        return _videotoolbox_available
    try:
        result = subprocess.run(
            [get_ffmpeg_path(), "-hide_banner", "-encoders"],
            **get_subprocess_kwargs(capture_output=True, text=True, timeout=10),
        )
        _videotoolbox_available = "h264_videotoolbox" in result.stdout
    except Exception:  # noqa: BLE001
        _videotoolbox_available = False
    logger.info("VideoToolbox available: %s", _videotoolbox_available)
    return _videotoolbox_available


def reset_capability_cache() -> None:
    """Forget cached encoder capability probes.

    Called after FFmpeg is installed/updated mid-session so VideoToolbox/AMR
    support is detected without restarting the app.
    """
    global _videotoolbox_available, _mobile_encoder_available
    _videotoolbox_available = None
    _mobile_encoder_available = None


def mobile_conversion_available() -> bool:
    """Return whether the configured FFmpeg can produce the 3GP2 output.

    The video encoder (``mpeg4``) is built into FFmpeg, but the audio
    encoder (``libopencore_amrnb``) is an external library that some
    minimal builds omit. We only cache a positive result: if FFmpeg is
    still being auto-installed when this is first called, the next call
    re-probes instead of being stuck on a cached ``False`` for the whole
    session.
    """
    global _mobile_encoder_available
    if _mobile_encoder_available:
        return True
    try:
        result = subprocess.run(
            [get_ffmpeg_path(), "-hide_banner", "-encoders"],
            **get_subprocess_kwargs(capture_output=True, text=True, timeout=10),
        )
        encoders = result.stdout
        _mobile_encoder_available = (
            result.returncode == 0
            and "mpeg4" in encoders
            and "libopencore_amrnb" in encoders
        )
    except Exception:  # noqa: BLE001
        _mobile_encoder_available = False
    return _mobile_encoder_available


# ---------------------------------------------------------------------------
# Format selection
# ---------------------------------------------------------------------------

def needs_conversion(height: Optional[int]) -> bool:
    """Return True if videos at *height* likely need conversion.

    For ≤1080p, YouTube usually offers H.264 MP4, so we can force that
    and skip conversion. For >1080p, the best quality is often VP9 or
    AV1, so conversion is likely.

    This is a *hint* — the actual decision is made after download by
    probing the file's real codec.
    """
    if height is None:
        return False
    return height > 1080


def build_premiere_format_selector(height: Optional[int]) -> str:
    """Build a yt-dlp format selector for Premiere-ready downloads.

    Strategy by resolution:

    **≤1080p**: Force H.264 (avc1) in MP4. YouTube almost always has
    this, so no conversion is needed.

    **>1080p (1440p, 4K)**: Get the highest-resolution stream at or below
    the target height, in ANY codec. We do NOT prefer H.264 here because
    YouTube rarely offers H.264 above 1080p — preferring it would cause
    yt-dlp to pick a 1080p H.264 stream instead of the 4K VP9/AV1 stream
    the user actually wants. The VP9/AV1 file is converted to H.264 by
    :func:`convert_to_premiere_format` after download.

    To avoid unnecessary conversion when the target height isn't available
    (e.g. user picks 4K but the video only has 1080p), we pair the
    selector with ``format_sort`` in the downloader opts, which makes
    yt-dlp prefer H.264 among streams of the same resolution. So if 4K
    isn't available, yt-dlp picks 1080p H.264 (no conversion) rather
    than 1080p VP9 (would need conversion).

    Parameters
    ----------
    height:
        The target video height (e.g. 1080, 2160). ``None`` means
        "best available" with no height cap.
    """
    if height is None:
        # Best available — get the highest quality in ANY codec.
        # We have GPU conversion (VideoToolbox), so we prefer the actual best
        # resolution over a lower-res H.264 file. The conversion step
        # will handle VP9/AV1 → H.264 if needed.
        return ("bestvideo+bestaudio/best")

    if height <= 1080:
        # Force H.264 MP4. Almost always available on YouTube for ≤1080p.
        h = height  # local alias for f-string clarity
        return (
            f"bestvideo[height<={h}][vcodec^=avc1][ext=mp4]"
            f"+bestaudio[ext=m4a]/"
            f"bestvideo[height<={h}][vcodec^=avc1]+bestaudio/"
            f"best[height<={h}][ext=mp4]/"
            f"best[height<={h}]"
        )

    # >1080p: get the BEST video at the target height, ANY codec.
    # Do NOT put H.264 branches first — they would match lower-resolution
    # H.264 streams (e.g. 1080p) and prevent yt-dlp from picking the 4K
    # VP9/AV1 stream the user wants. The conversion step handles VP9/AV1.
    #
    # The format_sort option (set in _base_opts_with_format) ensures that
    # among streams of the SAME resolution, H.264 is preferred — so if 4K
    # isn't available and we fall back to 1080p, we get H.264 1080p (no
    # conversion) rather than VP9 1080p (would need conversion).
    h = height
    return (
        f"bestvideo[height<={h}]+bestaudio/"
        f"best[height<={h}]"
    )


# ---------------------------------------------------------------------------
# Codec probing
# ---------------------------------------------------------------------------

def _probe_output(filepath: str, *args: str) -> str:
    """Run FFprobe without inheriting the desktop application's console."""
    try:
        result = subprocess.run(
            [get_ffprobe_path(), "-v", "error", *args, str(filepath)],
            **get_subprocess_kwargs(
                stdin=subprocess.DEVNULL, capture_output=True,
                encoding="utf-8", errors="replace", timeout=30),
        )
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        logger.warning("FFprobe failed for %s: %s", filepath, exc)
        return ""

    output = (result.stdout or "").strip()
    if result.returncode != 0 or not output:
        logger.warning("FFprobe returned no usable output for %s (exit %s): %s",
                       filepath, result.returncode,
                       (result.stderr or "").strip() or "no diagnostics")
        return ""
    return output


def probe_video_codec(filepath: str) -> Optional[str]:
    """Return the lowercase video codec name, or None on error."""
    return _probe_output(filepath, "-select_streams", "v:0", "-show_entries",
                         "stream=codec_name", "-of", "csv=p=0").lower() or None


def probe_duration(filepath: str) -> Optional[float]:
    """Return the duration in seconds, or None on error."""
    output = _probe_output(filepath, "-show_entries", "format=duration", "-of", "csv=p=0")
    try:
        duration = float(output)
    except ValueError:
        return None
    return duration if duration > 0 else None


def probe_major_brand(filepath: str) -> Optional[str]:
    """Return the lowercase ISO-BMFF major brand, or None on error."""
    return _probe_output(filepath, "-show_entries", "format_tags=major_brand",
                         "-of", "default=nw=1:nk=1").lower() or None


def is_premiere_mp4(filepath) -> bool:
    if os.path.splitext(filepath)[1].lower() != ".mp4":
        return False
    output = _probe_output(filepath, "-show_streams", "-show_format", "-of", "json")
    if not output:
        return False
    try:
        data = json.loads(output)
        streams = data.get("streams", [])
        video = next((s for s in streams if s.get("codec_type") == "video"), {})
        audio = [s for s in streams if s.get("codec_type") == "audio"]
        brand = data.get("format", {}).get("tags", {}).get("major_brand", "")
        return (brand.startswith(("isom", "iso", "mp4", "avc"))
                and video.get("codec_name") == "h264"
                and video.get("pix_fmt") == "yuv420p"
                and all(s.get("codec_name") == "aac" for s in audio))
    except (ValueError, AttributeError, TypeError):
        return False


def file_needs_conversion(filepath: str, target: str = TARGET_PREMIERE) -> bool:
    """Return True if *filepath* needs conversion for the given target.

    For :data:`TARGET_PREMIERE`, only VP9/AV1/VP8/Theora files need
    conversion (H.264 is Premiere-ready).

    For :data:`TARGET_MOBILE`, **every** file needs conversion because
    3GP2 (MPEG-4 SP + AMR-NB at QVGA 320x240) is never what YouTube
    serves.
    """
    if target == TARGET_MOBILE:
        # 3GP2 is a completely different format — always convert.
        return True

    # Premiere target: only convert if the codec is unsupported.
    codec = probe_video_codec(filepath)
    if codec is None:
        # Can't probe — assume no conversion needed to avoid breaking.
        logger.warning("Could not probe codec of %s, skipping conversion",
                       filepath)
        return False
    logger.info("Probed codec for %s: %s", filepath, codec)
    return codec in CODECS_NEEDING_CONVERSION


# ---------------------------------------------------------------------------
# FFmpeg conversion
# ---------------------------------------------------------------------------

# Type alias for the progress callback.
# Receives (progress: float 0..1, speed: str, info: str).
ConversionProgressCallback = Callable[[float, str, str], None]


def _build_ffmpeg_command(
    input_path: str,
    output_path: str,
    use_hardware: bool,
    preset: Optional[QualityPreset] = None,
) -> list[str]:
    """Encode Premiere-compatible video using Apple hardware or libx264."""
    if preset is None:
        preset = QUALITY_PRESETS[DEFAULT_PRESET_INDEX]
    if use_hardware:
        video = ["-c:v", "h264_videotoolbox", "-allow_sw", "0",
                 "-b:v", preset.hardware_bitrate]
    else:
        video = ["-c:v", "libx264", "-preset", preset.x264_preset,
                 "-crf", str(preset.x264_crf)]
    return [
        get_ffmpeg_path(), "-y", "-stats_period", "0.5", "-progress", "pipe:1",
        "-nostdin", "-i", input_path, *video, "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", output_path,
    ]


def _build_mobile_ffmpeg_command(
    input_path: str,
    output_path: str,
) -> list[str]:
    """Build the FFmpeg command for 3GP2 (keypad-phone) conversion.

    Produces a ``.3g2`` file matching the profile that common 3GP2
    converters generate and that feature phones accept:

    - Container: 3G2 muxer with ``mp42`` major brand
    - Video: MPEG-4 Part 2 Simple Profile, level 3, QVGA 320x240, 24 fps,
      ~384 kbps (plenty for a 320x240 feature-phone screen and keeps
      file sizes small)
    - Audio: AMR-NB, mono, 8 kHz, 12.2 kbps

    GPU acceleration is deliberately NOT used. The encode is cheap and
    software decode is reliable for any input codec (VP9/AV1/HDR, etc.).

    The UI still calls this "3GP" - the 3GP2/MPEG-4 details are internal.
    """
    container = "3gp" if output_path.lower().endswith(".3gp") else "3g2"
    container_args = ["-f", container]
    if container == "3g2":
        container_args += ["-brand", "mp42"]
    cmd = [
        get_ffmpeg_path(), "-y",
        "-stats_period", "0.5", "-progress", "pipe:1",
        "-nostdin",
        "-i", input_path,
        # 3G2 container with the MP4 brand that phones accept. ffmpeg's
        # MP4 muxer cannot store AMR-NB, so we use the 3G2 muxer and set
        # the brand explicitly.
        *container_args,
        # MPEG-4 Part 2 Simple Profile, level 3, QVGA 320x240 at 24 fps.
        "-c:v", "mpeg4",
        "-vtag", "mp4v",
        "-level", "3",
        "-b:v", "384k",
        "-maxrate", "460k",
        "-bufsize", "920k",
        "-vf", "scale=320:240:force_original_aspect_ratio=decrease,"
               "pad=320:240:(ow-iw)/2:(oh-ih)/2,setsar=1",
        "-r", "24",
        "-g", "48",
        # AMR-NB audio: mono, 8 kHz, 12.2 kbps (mode 7, highest quality).
        # AMR-NB is mandatory in the 3GPP specs — AAC is not supported on
        # the cheapest phones.
        "-c:a", "libopencore_amrnb",
        "-ac", "1",
        "-ar", "8000",
        "-b:a", "12.2k",
        output_path,
    ]
    return cmd


def _run_ffmpeg(
    cmd: list[str],
    output_path: str,
    duration: float,
    progress_callback: Optional[ConversionProgressCallback],
    cancel_event: Optional[threading.Event],
) -> None:
    """Run an FFmpeg command and parse its progress output.

    Reads BOTH stdout (``-progress pipe:1`` structured output) AND
    stderr (the ``frame= ... time=00:01:23`` status line). The stderr
    line is essential for short/fast conversions where FFmpeg only
    emits one stdout progress block at the very end — without stderr,
    the progress bar would stay at 0% the whole time.

    Raises RuntimeError if FFmpeg exits with a non-zero status or the
    output file is not created.
    """
    logger.debug("FFmpeg command: %s", " ".join(cmd))

    process = subprocess.Popen(
        cmd,
        **get_subprocess_kwargs(
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
        ),
    )

    # Read stderr in a background thread. FFmpeg writes continuous
    # ``frame= ... time=HH:MM:SS.ff`` status lines to stderr (overwriting
    # the same line with \\r). We parse the ``time=`` field for
    # real-time progress.
    # Preserve useful diagnostics without retaining a full long conversion log.
    from collections import deque
    stderr_lines: deque[str] = deque(maxlen=200)

    def _read_stderr() -> None:
        try:
            for line in process.stderr:
                stderr_lines.append(line)
                # Parse the ``time=HH:MM:SS`` field from the status line.
                # FFmpeg's stderr status line looks like:
                #   frame=  150 fps=0.0 q=-1.0 Lsize=   28KiB time=00:00:04.93 ...
                if progress_callback and duration > 0:
                    time_match = re.search(
                        r"time=(\d+:\d{2}:\d{2}(?:\.\d+)?)", line)
                    if time_match:
                        out_seconds = _parse_time(time_match.group(1))
                        if out_seconds is not None:
                            progress = min(out_seconds / duration, 1.0)
                            progress_callback(
                                progress, "",
                                f"{out_seconds:.1f}s / {duration:.1f}s")
        except Exception:  # noqa: BLE001
            pass  # thread exits silently; main thread checks return code

    stderr_thread = threading.Thread(target=_read_stderr, daemon=True)
    stderr_thread.start()

    # Also read stdout for the structured -progress output (as a
    # secondary progress source). This is more reliable for long
    # conversions but sparse for short ones.
    #
    # Cancel is checked here AND from a watchdog thread, because FFmpeg
    # writes its status line with a carriage return and can go quiet for
    # seconds on a long frame - if this loop is starved of input, the
    # cancel flag would otherwise not be noticed until the encode ends.
    finished = threading.Event()

    def _cancel_watchdog() -> None:
        while not finished.wait(timeout=0.5):
            if cancel_event is not None and cancel_event.is_set():
                process.terminate()
                return

    watchdog = threading.Thread(target=_cancel_watchdog, daemon=True)
    watchdog.start()

    try:
        for line in process.stdout:
            line = line.strip()
            if not line:
                continue

            if cancel_event is not None and cancel_event.is_set():
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=3)
                if os.path.exists(output_path):
                    os.remove(output_path)
                raise RuntimeError("Conversion cancelled by user")

            if "=" not in line:
                continue
            key, _, value = line.partition("=")
            value = value.strip()

            # FFmpeg outputs "N/A" for out_time_us / out_time before the
            # first frame is processed. Skip those — int("N/A") would crash.
            if value in ("N/A", "", "n/a"):
                continue

            if key == "out_time_us" and duration > 0 and progress_callback:
                try:
                    out_seconds = int(value) / 1_000_000
                except ValueError:
                    continue
                progress = min(out_seconds / duration, 1.0)
                progress_callback(progress, "", f"{out_seconds:.1f}s / {duration:.1f}s")

            elif key == "out_time" and duration > 0 and progress_callback:
                out_seconds = _parse_time(value)
                if out_seconds is not None:
                    progress = min(out_seconds / duration, 1.0)
                    progress_callback(progress, "", f"{out_seconds:.1f}s / {duration:.1f}s")
    finally:
        finished.set()

    return_code = process.wait()
    stderr_thread.join(timeout=2)

    if return_code != 0:
        stderr_output = "".join(stderr_lines)
        raise RuntimeError(
            f"FFmpeg exited with code {return_code}: "
            f"{stderr_output[-1000:] if stderr_output else 'no stderr'}")

    if not os.path.exists(output_path):
        raise RuntimeError(
            f"FFmpeg completed but output file not found: {output_path}")


def _unique_output_path(output_path: str) -> str:
    """Return a non-existing sibling path without overwriting prior output."""
    if not os.path.exists(output_path):
        return output_path
    base, ext = os.path.splitext(output_path)
    number = 1
    while True:
        candidate = f"{base}_{number}{ext}"
        if not os.path.exists(candidate):
            return candidate
        number += 1


def convert_to_premiere_format(
    input_path: str,
    progress_callback: Optional[ConversionProgressCallback] = None,
    cancel_event: Optional[threading.Event] = None,
    preset: Optional[QualityPreset] = None,
    delete_original: bool = False,
    convert_to_3gp: bool = False,
) -> str:
    """Convert *input_path* to H.264 MP4 (default) or 3GP (for keypad phones).

    When ``convert_to_3gp`` is True, produces a 3GP2-style ``.3g2`` file:
    MPEG-4 Part 2 Simple Profile video at QVGA 320x240 / 24 fps plus
    AMR-NB audio. This skips the H.264 conversion entirely.

    When ``convert_to_3gp`` is False (default), converts VP9/AV1 to
    H.264 MP4 using VideoToolbox when available, with CPU fallback.

    Parameters
    ----------
    input_path:
        Path to the downloaded video file (e.g. ``video.webm``).
    progress_callback:
        Optional callback invoked with ``(progress, speed, info)``
        during conversion. ``progress`` is 0.0–1.0.
    cancel_event:
        Optional threading.Event. If set, the conversion is aborted.
    preset:
        :class:`QualityPreset` controlling encoder quality (H.264 only).
        Defaults to "Balanced" if None.
    delete_original:
        If True, delete the input file after successful conversion.
    convert_to_3gp:
        If True, convert to 3GP2 (MPEG-4 + AMR-NB) instead of H.264 MP4.

    Returns
    -------
    str
        Path to the converted file (.mp4 or .3g2).
    """
    if not os.path.exists(input_path):
        raise FileNotFoundError(f"Input file not found: {input_path}")

    # === 3GP / 3GP2 (mobile) conversion ===
    if convert_to_3gp:
        base, ext = os.path.splitext(input_path)
        if ext.lower() in (".3gp", ".3g2"):
            raise RuntimeError("Input is already a 3GP file")
        output_path = _unique_output_path(f"{base}.3g2")
        temp_output_path = f"{output_path}.part.3g2"
        duration = probe_duration(input_path) or 0.0
        logger.info("Starting 3GP (3GP2 profile) conversion: %s -> %s",
                    input_path, output_path)
        try:
            cmd = _build_mobile_ffmpeg_command(input_path, temp_output_path)
            _run_ffmpeg(cmd, temp_output_path, duration,
                        progress_callback, cancel_event)
            codec = probe_video_codec(temp_output_path)
            brand = probe_major_brand(temp_output_path)
            if codec != "mpeg4" or not probe_duration(temp_output_path):
                raise RuntimeError(
                    f"3GP output validation failed (codec={codec!r})")
            # The phone profile uses the mp42 brand. Accept the native
            # 3g2a brand too in case an older FFmpeg ignores -brand.
            if brand not in ("mp42", "3g2a"):
                logger.warning("Unexpected 3GP major brand: %s", brand)
            os.replace(temp_output_path, output_path)
        finally:
            # Never leave a partial file behind on failure/cancel.
            if os.path.exists(temp_output_path):
                try:
                    os.remove(temp_output_path)
                except OSError as exc:
                    logger.warning("Could not remove temp file %s: %s",
                                   temp_output_path, exc)

        logger.info("3GP conversion complete: %s", output_path)
        if delete_original and os.path.exists(output_path):
            output_size = os.path.getsize(output_path)
            if output_size > 0:
                try:
                    os.remove(input_path)
                except OSError as exc:
                    logger.warning("Could not delete original %s: %s",
                                   input_path, exc)
        return output_path

    # === H.264 MP4 (Premiere) conversion ===
    if preset is None:
        preset = QUALITY_PRESETS[DEFAULT_PRESET_INDEX]

    base, ext = os.path.splitext(input_path)
    if ext.lower() == ".mp4":
        output_path = _unique_output_path(f"{base}_premiere.mp4")
    else:
        output_path = _unique_output_path(f"{base}.mp4")

    encode_premiere(input_path, output_path, progress_callback, cancel_event, preset)

    logger.info("Conversion complete: %s", output_path)

    # Delete the original file if requested AND the output is verified.
    # We only delete if the output file exists and has a non-zero size,
    # so we never lose data due to a silent conversion failure.
    if delete_original and os.path.exists(output_path):
        output_size = os.path.getsize(output_path)
        if output_size > 0:
            try:
                os.remove(input_path)
                logger.info("Deleted original (after conversion): %s",
                            input_path)
            except OSError as exc:
                logger.warning("Could not delete original %s: %s",
                               input_path, exc)
        else:
            logger.warning(
                "Output file is empty, keeping original: %s", input_path)

    return output_path


def encode_premiere(input_path, output_path, progress_callback, cancel_event,
                    preset=None, conversion_slot=nullcontext):
    """Encode an MP4 using VideoToolbox when available, with CPU fallback."""
    if preset is None:
        preset = QUALITY_PRESETS[DEFAULT_PRESET_INDEX]
    duration = probe_duration(input_path) or 0.0

    # Try VideoToolbox first if available.
    use_hardware = is_videotoolbox_available()
    encoder_name = "h264_videotoolbox (Apple hardware encoder)" if use_hardware else "libx264 (CPU)"
    logger.info("Starting conversion: %s -> %s (encoder: %s, preset: %s)",
                input_path, output_path, encoder_name, preset.label)

    cmd = _build_ffmpeg_command(input_path, output_path, use_hardware, preset)

    try:
        try:
            with conversion_slot("GPU" if use_hardware else "CPU"):
                _run_ffmpeg(cmd, output_path, duration,
                            progress_callback, cancel_event)
        except RuntimeError as exc:
            # Some Macs expose the encoder but cannot encode the requested size.
            if use_hardware and "cancelled" not in str(exc).lower():
                logger.warning(
                    "VideoToolbox conversion failed, falling back to CPU: %s", exc)
                # Notify the UI with the actual error message so the user
                # can diagnose the VideoToolbox issue.
                if progress_callback:
                    progress_callback(0.0, "",
                                      f"VideoToolbox failed: {str(exc)[:150]}")
                    progress_callback(0.0, "",
                                      "Retrying with CPU (libx264)...")
                # Clean up partial VideoToolbox output.
                if os.path.exists(output_path):
                    os.remove(output_path)
                # Retry with CPU.
                cpu_cmd = _build_ffmpeg_command(
                    input_path, output_path, use_hardware=False, preset=preset)
                with conversion_slot("CPU"):
                    _run_ffmpeg(cpu_cmd, output_path, duration,
                                progress_callback, cancel_event)
            else:
                raise
    except Exception:
        # Never leave a partial/corrupt .mp4 next to the original.
        if os.path.exists(output_path):
            try:
                os.remove(output_path)
            except OSError as cleanup_exc:
                logger.warning("Could not remove partial output %s: %s",
                               output_path, cleanup_exc)
        raise

def _parse_time(time_str: str) -> Optional[float]:
    """Parse an FFmpeg time string like ``00:01:23.456`` into seconds.

    >>> _parse_time("00:00:00.000")
    0.0
    >>> _parse_time("00:01:23.456")
    83.456
    >>> _parse_time("invalid")
    None
    """
    match = re.match(
        r"(\d+):(\d{2}):(\d{2})(?:\.(\d+))?", time_str.strip())
    if not match:
        return None
    hours = int(match.group(1))
    minutes = int(match.group(2))
    seconds = int(match.group(3))
    fraction_str = match.group(4) or "0"
    # Pad or truncate to 3 decimal places.
    fraction = int(fraction_str.ljust(3, "0")[:3]) / 1000.0
    return hours * 3600 + minutes * 60 + seconds + fraction
