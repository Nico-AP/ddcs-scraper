"""Compressing videos to 360p at 1 fps with ffmpeg.

* 1 frame per second, the short side scaled to 360 pixels;
* H.264 (libx264, preset veryfast, CRF 28, yuv420p);
* the first audio track copied unchanged; if the container rejects the
  copy, re-encoded to AAC 128k instead of dropped;
* ``+faststart``, so players can start before the file is complete.

Every result is checked with ffprobe before it counts. :data:`SETTINGS_ID`
names these settings and is stored with every file, so a later change stays
traceable. The same settings with another ffmpeg version need not give
byte-identical files; the versions are recorded for that reason.

Needs ``ffmpeg`` and ``ffprobe`` with libx264 on the ``PATH``; see
:func:`require_ffmpeg`.
"""

import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

# Changing anything below means a new SETTINGS_ID.
SETTINGS_ID = "360p-1fps-crf28-v1"
SHORT_SIDE = 360
FPS = 1
SCALE = "scale='if(gt(iw,ih),-2,360)':'if(gt(iw,ih),360,-2)'"
VIDEO_FILTER = f"fps=1,{SCALE}"

# Oldest ffmpeg accepted (Ubuntu 22.04 and Debian 12 ship 4.4 and 5.1).
MIN_FFMPEG_VERSION = (4, 4)
ENCODE_TIMEOUT_SECONDS = 900
PROBE_TIMEOUT_SECONDS = 60
# How far the frame rate of the result may be from 1 fps.
FPS_TOLERANCE = 0.05

AudioMode = Literal["copy", "aac", "none"]

_VERSION_RE = re.compile(r"ffmpeg version n?(\d+)\.(\d+)")
# libx264 writes its version into the stream, e.g. "x264 - core 164 r3108 31e19f9".
_X264_RE = re.compile(rb"x264 - core (\d+(?: r\d+)?(?: [0-9a-f]{7})?)")


class CompressError(Exception):
    """A video could not be compressed, or the result failed its check."""


class FfmpegMissingError(CompressError):
    """ffmpeg or ffprobe is missing, too old, or lacks libx264."""


@dataclass(frozen=True)
class Compressed:
    """A compressed video, checked with ffprobe.

    Attributes:
        path: Where it was written.
        size_bytes: Its size.
        width: Width in pixels.
        height: Height in pixels.
        fps: Frame rate, about 1.
        duration: Length in seconds, as ffprobe reports it.
        audio_mode: How the audio was handled: ``"copy"`` (unchanged),
            ``"aac"`` (re-encoded) or ``"none"`` (the source had none).
        audio_codec: The audio codec of the result, ``""`` without audio.
        settings_id: :data:`SETTINGS_ID` at the time of compression.
        x264_version: The libx264 version that encoded it, e.g.
            ``"164 r3108 31e19f9"``, ``""`` if not found in the file.
    """

    path: Path
    size_bytes: int
    width: int
    height: int
    fps: float
    duration: float | None
    audio_mode: AudioMode
    audio_codec: str
    settings_id: str
    x264_version: str


def compress(source: Path, target: Path, *, threads: int = 0) -> Compressed:
    """Compress ``source`` to ``target`` and check the result.

    Args:
        source: The downloaded video.
        target: Where to write the compressed video, an ``.mp4`` file.
            Replaced if it exists; removed again if compression fails.
        threads: Threads per ffmpeg process (decoding and encoding); ``0``
            lets ffmpeg decide. Use 1 when several run at once.

    Raises:
        CompressError: ffmpeg failed, or the result is not 360p at 1 fps
            with the source's audio.
    """
    source_info = probe(source)
    if stream_of(source_info, "video") is None:
        msg = f"{source.name} has no video stream"
        raise CompressError(msg)

    keep_audio = stream_of(source_info, "audio") is not None
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        audio_mode = _encode(source, target, keep_audio=keep_audio, threads=threads)
        info = probe(target)
        problem = verify(source_info, info, audio_mode)
    except BaseException:
        target.unlink(missing_ok=True)
        raise

    if problem:
        target.unlink(missing_ok=True)
        msg = f"{target.name}: {problem}"
        raise CompressError(msg)

    video = stream_of(info, "video") or {}
    audio = stream_of(info, "audio") or {}
    return Compressed(
        path=target,
        size_bytes=target.stat().st_size,
        width=int(video.get("width") or 0),
        height=int(video.get("height") or 0),
        fps=parse_rate(video.get("avg_frame_rate")) or 0.0,
        duration=_float((info.get("format") or {}).get("duration")),
        audio_mode=audio_mode,
        audio_codec=str(audio.get("codec_name") or ""),
        settings_id=SETTINGS_ID,
        x264_version=x264_version(target),
    )


def ffmpeg_args(
    src: str, dst: str, audio_mode: AudioMode, threads: int = 0
) -> list[str]:
    """The ffmpeg command line, exactly as in the provided compression example."""
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    if threads > 0:
        cmd += ["-threads", str(threads)]
    cmd += [
        "-i",
        src,
        "-map",
        "0:v:0",
        "-vf",
        VIDEO_FILTER,
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "28",
        "-pix_fmt",
        "yuv420p",
    ]
    if threads > 0:
        cmd += ["-threads", str(threads)]
    if audio_mode == "copy":
        cmd += ["-map", "0:a:0", "-c:a", "copy"]
    elif audio_mode == "aac":
        cmd += ["-map", "0:a:0", "-c:a", "aac", "-b:a", "128k"]
    else:
        cmd += ["-an"]
    cmd += ["-movflags", "+faststart", dst]
    return cmd


def probe(path: Path) -> dict[str, Any]:
    """What ffprobe reports about a file's streams and duration.

    Raises:
        CompressError: ffprobe failed, e.g. for a file that is no video.
    """
    code, out, err = _run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            (
                "format=duration:stream=codec_type,codec_name,width,height,"
                "avg_frame_rate,duration"
            ),
            "-of",
            "json",
            str(path),
        ],
        PROBE_TIMEOUT_SECONDS,
    )
    if code != 0:
        msg = err.strip() or out.strip() or f"ffprobe failed for {path.name}"
        raise CompressError(msg)
    try:
        return json.loads(out)
    except json.JSONDecodeError as e:
        msg = f"ffprobe gave no readable answer for {path.name}: {e}"
        raise CompressError(msg) from e


def verify(
    source_info: dict[str, Any], info: dict[str, Any], audio_mode: AudioMode
) -> str:
    """Reports why a compressed video is not as intended; ``""`` if it is.

    Checks the short side (360), the frame rate (about 1), that the audio
    is kept when the source had some, and that copied audio kept its codec.
    """
    video = stream_of(info, "video")
    if video is None:
        return "result has no video stream"

    width = int(video.get("width") or 0)
    height = int(video.get("height") or 0)
    if min(width, height) != SHORT_SIDE:
        short = min(width, height)
        return f"short side is {short}, expected {SHORT_SIDE} ({width}x{height})"

    fps = parse_rate(video.get("avg_frame_rate"))
    if fps is None or abs(fps - FPS) > FPS_TOLERANCE:
        return f"fps is {video.get('avg_frame_rate')}, expected {FPS}"

    source_audio = stream_of(source_info, "audio")
    audio = stream_of(info, "audio")
    if source_audio and audio_mode != "none":
        if audio is None:
            return "source has audio but the result does not"

        if audio_mode == "copy" and audio.get("codec_name") != source_audio.get(
            "codec_name"
        ):
            return (
                f"audio codec changed from {source_audio.get('codec_name')} "
                f"to {audio.get('codec_name')}"
            )

    return ""


def stream_of(info: dict[str, Any], kind: str) -> dict[str, Any] | None:
    """The first stream of a kind (``"video"``, ``"audio"``) in ffprobe's answer."""
    for stream in info.get("streams") or []:
        if stream.get("codec_type") == kind:
            return stream
    return None


def parse_rate(value: str | None) -> float | None:
    """A frame rate as ffprobe writes it, e.g. ``"1/1"`` or ``"30000/1001"``."""
    if not value or value in {"0/0", "N/A"}:
        return None

    num, _, den = value.partition("/")
    try:
        denom = float(den) if den else 1.0
        if denom == 0:
            return None
        return float(num) / denom
    except ValueError:
        return None


def x264_version(path: Path) -> str:
    """The libx264 version written into an encoded file, ``""`` if none."""
    match = _X264_RE.search(path.read_bytes())
    return match.group(1).decode() if match else ""


def ffmpeg_version() -> str:
    """ffmpeg's version line, e.g. ``"ffmpeg version 6.1.1 ..."``.

    Raises:
        FfmpegMissingError: ffmpeg is not installed.
    """
    if shutil.which("ffmpeg") is None:
        msg = "ffmpeg is not installed (or not on the PATH)."
        raise FfmpegMissingError(msg)

    code, out, err = _run(["ffmpeg", "-hide_banner", "-version"], 20)
    if code != 0 or not out:
        msg = err.strip() or "ffmpeg -version failed"
        raise FfmpegMissingError(msg)

    return out.splitlines()[0]


def require_ffmpeg(min_version: tuple[int, int] = MIN_FFMPEG_VERSION) -> str:
    """Check that ffmpeg and ffprobe can compress videos; return the version line.

    Development builds without a version number (e.g. ``N-112345-g...``)
    are accepted.

    Raises:
        FfmpegMissingError: ffmpeg or ffprobe is missing, older than
            ``min_version``, or built without libx264.
    """
    version = ffmpeg_version()
    if shutil.which("ffprobe") is None:
        msg = "ffprobe is not installed (or not on the PATH); it comes with ffmpeg."
        raise FfmpegMissingError(msg)

    match = _VERSION_RE.match(version)
    if match and (int(match[1]), int(match[2])) < min_version:
        wanted = ".".join(map(str, min_version))
        msg = f"ffmpeg {match[1]}.{match[2]} is too old; {wanted} or newer is needed."
        raise FfmpegMissingError(msg)

    _code, encoders, _err = _run(["ffmpeg", "-hide_banner", "-encoders"], 20)
    if not re.search(r"\blibx264\b", encoders):
        msg = "ffmpeg was built without libx264, which the compression needs."
        raise FfmpegMissingError(msg)

    return version


def _encode(source: Path, target: Path, *, keep_audio: bool, threads: int) -> AudioMode:
    """Run ffmpeg; return the audio mode that produced a non-empty file."""
    modes: list[AudioMode] = ["copy", "aac"] if keep_audio else ["none"]
    errors: list[str] = []
    for mode in modes:
        code, _out, err = _run(
            ffmpeg_args(str(source), str(target), mode, threads), ENCODE_TIMEOUT_SECONDS
        )
        if code == 0 and target.is_file() and target.stat().st_size > 0:
            return mode
        errors.append(f"{mode}: {(err or 'ffmpeg failed').strip()[:500]}")
        target.unlink(missing_ok=True)
    raise CompressError(" | ".join(errors))


def _run(args: list[str], timeout: float) -> tuple[int, str, str]:
    """Run a command; never reads from the terminal."""
    try:
        process = subprocess.run(  # noqa: S603 (fixed commands, no shell)
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except subprocess.TimeoutExpired as e:
        msg = f"{args[0]} took longer than {timeout:g} s"
        raise CompressError(msg) from e
    except FileNotFoundError as e:
        msg = f"{args[0]} is not installed (or not on the PATH)."
        raise FfmpegMissingError(msg) from e
    return process.returncode, process.stdout, process.stderr


def _float(value: Any) -> float | None:  # noqa: ANN401
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
