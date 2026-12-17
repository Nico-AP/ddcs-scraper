import json
import shutil
import subprocess

import pytest

from ddcs_scraper import compress
from ddcs_scraper.compress import (
    CompressError,
    FfmpegMissingError,
    parse_rate,
    require_ffmpeg,
    verify,
)

# The command line of compact_videos.py, which the classification pipeline
# was tested on. Must not change without a new SETTINGS_ID.
EXPECTED_ARGS = [
    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
    "-threads", "1",
    "-i", "in.mp4",
    "-map", "0:v:0",
    "-vf", "fps=1,scale='if(gt(iw,ih),-2,360)':'if(gt(iw,ih),360,-2)'",
    "-c:v", "libx264", "-preset", "veryfast", "-crf", "28", "-pix_fmt", "yuv420p",
    "-threads", "1",
    "-map", "0:a:0", "-c:a", "copy",
    "-movflags", "+faststart", "out.mp4",
]  # fmt: skip


def test_ffmpeg_args_match_compact_videos():
    assert compress.ffmpeg_args("in.mp4", "out.mp4", "copy", threads=1) == EXPECTED_ARGS
    assert compress.SETTINGS_ID == "360p-1fps-crf28-v1"


def test_ffmpeg_args_audio_modes_and_threads():
    aac = compress.ffmpeg_args("in.mp4", "out.mp4", "aac")
    silent = compress.ffmpeg_args("in.mp4", "out.mp4", "none")

    assert "-threads" not in aac
    assert aac[-9:-3] == ["-map", "0:a:0", "-c:a", "aac", "-b:a", "128k"]
    assert silent[-4] == "-an"
    assert "0:a:0" not in silent


def stream(kind, **fields):
    return {"codec_type": kind, **fields}


def video(width=360, height=640, rate="1/1"):
    return stream("video", width=width, height=height, avg_frame_rate=rate)


AAC = stream("audio", codec_name="aac")


@pytest.mark.parametrize(
    ("result", "audio_mode", "problem"),
    [
        ({"streams": [video(), AAC]}, "copy", ""),
        ({"streams": [video(640, 360), AAC]}, "copy", ""),
        ({"streams": [AAC]}, "copy", "no video stream"),
        ({"streams": [video(480, 640), AAC]}, "copy", "short side is 480"),
        ({"streams": [video(rate="2/1"), AAC]}, "copy", "fps is 2/1"),
        ({"streams": [video(rate="0/0"), AAC]}, "copy", "fps is 0/0"),
        ({"streams": [video()]}, "copy", "source has audio but the result does not"),
        (
            {"streams": [video(), stream("audio", codec_name="mp3")]},
            "copy",
            "audio codec changed",
        ),
        ({"streams": [video(), stream("audio", codec_name="mp3")]}, "aac", ""),
    ],
)
def test_verify(result, audio_mode, problem):
    source = {"streams": [video(1080, 1920, "30/1"), AAC]}
    found = verify(source, result, audio_mode)
    assert (problem in found) if problem else found == ""


def test_parse_rate():
    assert parse_rate("1/1") == 1.0
    assert parse_rate("30000/1001") == pytest.approx(29.97, abs=0.01)
    assert parse_rate("25") == 25.0
    for value in (None, "", "0/0", "N/A", "1/0", "x/y"):
        assert parse_rate(value) is None


# --- compress() with a stand-in for ffmpeg and ffprobe ---


class FakeTools:
    """Answers ffprobe from ``infos`` and lets ffmpeg fail for some audio modes."""

    def __init__(
        self, infos, failing_modes=(), write=b"\x00\x00x264 - core 164 r3108 31e19f9"
    ):
        self.infos = infos
        self.failing_modes = failing_modes
        self.write = write
        self.calls = []

    def __call__(self, args, timeout):
        self.calls.append(args)
        if args[0] == "ffprobe":
            return 0, json.dumps(self.infos[args[-1].rsplit("/", 1)[-1]]), ""
        mode = "copy" if "copy" in args else "aac" if "aac" in args else "none"
        target = args[-1]
        if mode in self.failing_modes:
            with open(target, "wb") as handle:  # noqa: PTH123
                handle.write(b"half")
            return 1, "", f"{mode} not possible"
        with open(target, "wb") as handle:  # noqa: PTH123
            handle.write(self.write)
        return 0, "", ""


SOURCE_INFO = {
    "streams": [video(1080, 1920, "30/1"), stream("audio", codec_name="opus")]
}
GOOD_RESULT = {
    "streams": [video(), stream("audio", codec_name="aac")],
    "format": {"duration": "12.0"},
}


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "in.mp4"
    path.write_bytes(b"original")
    return path


def test_compress_falls_back_to_aac(monkeypatch, source, tmp_path):
    tools = FakeTools(
        {"in.mp4": SOURCE_INFO, "out.mp4": GOOD_RESULT}, failing_modes=("copy",)
    )
    monkeypatch.setattr(compress, "_run", tools)

    result = compress.compress(source, tmp_path / "out" / "out.mp4", threads=1)

    assert result.audio_mode == "aac"
    assert (result.width, result.height, result.fps) == (360, 640, 1.0)
    assert result.duration == 12.0
    assert result.audio_codec == "aac"
    assert result.settings_id == compress.SETTINGS_ID
    assert result.x264_version == "164 r3108 31e19f9"
    assert result.size_bytes == result.path.stat().st_size
    assert [call[0] for call in tools.calls] == [
        "ffprobe",
        "ffmpeg",
        "ffmpeg",
        "ffprobe",
    ]


def test_compress_without_audio(monkeypatch, source, tmp_path):
    silent = {"streams": [video(1080, 1920, "30/1")]}
    result_info = {"streams": [video()], "format": {}}
    tools = FakeTools({"in.mp4": silent, "out.mp4": result_info})
    monkeypatch.setattr(compress, "_run", tools)

    result = compress.compress(source, tmp_path / "out.mp4")

    assert result.audio_mode == "none"
    assert "-an" in tools.calls[1]
    assert result.duration is None


def test_failed_encoding_leaves_no_file(monkeypatch, source, tmp_path):
    tools = FakeTools({"in.mp4": SOURCE_INFO}, failing_modes=("copy", "aac"))
    monkeypatch.setattr(compress, "_run", tools)
    target = tmp_path / "out.mp4"

    both_failed = r"copy: copy not possible \| aac: aac not possible"
    with pytest.raises(CompressError, match=both_failed):
        compress.compress(source, target)
    assert not target.exists()


def test_result_failing_its_check_is_removed(monkeypatch, source, tmp_path):
    wrong = {"streams": [video(rate="30/1"), stream("audio", codec_name="opus")]}
    monkeypatch.setattr(
        compress, "_run", FakeTools({"in.mp4": SOURCE_INFO, "out.mp4": wrong})
    )
    target = tmp_path / "out.mp4"

    with pytest.raises(CompressError, match="fps is 30/1"):
        compress.compress(source, target)
    assert not target.exists()


def test_source_without_video_is_refused(monkeypatch, source, tmp_path):
    monkeypatch.setattr(compress, "_run", FakeTools({"in.mp4": {"streams": [AAC]}}))
    with pytest.raises(CompressError, match="no video stream"):
        compress.compress(source, tmp_path / "out.mp4")


def test_timeout_is_a_compress_error(monkeypatch, source, tmp_path):
    def slow(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="ffprobe", timeout=60)

    monkeypatch.setattr(compress.subprocess, "run", slow)
    with pytest.raises(CompressError, match="took longer"):
        compress.probe(source)


# --- require_ffmpeg ---


@pytest.fixture
def tools_present(monkeypatch):
    monkeypatch.setattr(compress.shutil, "which", lambda name: f"/usr/bin/{name}")

    def answer(version, encoders=" V..... libx264  libx264 H.264 encoder"):
        def run(args, timeout):
            return 0, (encoders if "-encoders" in args else version), ""

        monkeypatch.setattr(compress, "_run", run)

    return answer


def test_require_ffmpeg_accepts_recent_versions(tools_present):
    tools_present("ffmpeg version 6.1.1-3ubuntu5 Copyright (c) 2000-2023")
    assert require_ffmpeg().startswith("ffmpeg version 6.1.1")
    tools_present("ffmpeg version n7.0 Copyright")
    require_ffmpeg()
    tools_present("ffmpeg version N-112345-gabcdef Copyright")
    require_ffmpeg()


def test_require_ffmpeg_refuses_old_versions(tools_present):
    tools_present("ffmpeg version 4.3.6 Copyright")
    with pytest.raises(FfmpegMissingError, match=r"4\.3 is too old"):
        require_ffmpeg()


def test_require_ffmpeg_needs_libx264(tools_present):
    tools_present("ffmpeg version 6.1 Copyright", encoders=" V..... libopenh264")
    with pytest.raises(FfmpegMissingError, match="libx264"):
        require_ffmpeg()


def test_require_ffmpeg_reports_missing_tools(monkeypatch):
    monkeypatch.setattr(compress.shutil, "which", lambda name: None)
    with pytest.raises(FfmpegMissingError, match="ffmpeg is not installed"):
        require_ffmpeg()


# --- With the real ffmpeg ---

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg is not installed",
)


@needs_ffmpeg
def test_real_compression_of_a_generated_clip(tmp_path):
    require_ffmpeg()
    source = tmp_path / "clip.mp4"
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc=size=720x1280:rate=30:duration=4",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
            "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest",
            str(source),
        ],
        check=True,
        timeout=120,
    )  # fmt: skip

    result = compress.compress(source, tmp_path / "out" / "clip_360p_1fps.mp4")

    assert (result.width, result.height) == (360, 640)
    assert result.fps == pytest.approx(1.0, abs=0.05)
    assert result.audio_mode == "copy"
    assert result.audio_codec == "aac"
    assert result.duration == pytest.approx(4, abs=1)
    assert result.x264_version
    assert 0 < result.size_bytes < source.stat().st_size
