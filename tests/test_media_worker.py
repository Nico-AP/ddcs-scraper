import hashlib
import json
import shutil
from collections import namedtuple
from pathlib import Path

import pytest
from tiktok_metadata_kit.scraper import (
    BlockedError,
    Caption,
    MediaError,
    MediaSource,
    PageStructureError,
    SavedFile,
    SavedMedia,
    Video,
    VideoUnavailableError,
)

from ddcs_scraper import media_worker
from ddcs_scraper.api import MediaClaim, MediaTarget
from ddcs_scraper.compress import SETTINGS_ID, Compressed, CompressError
from ddcs_scraper.media_worker import MIN_FREE_BYTES, MediaWorker
from ddcs_scraper.store import StoredFile, StoreError
from ddcs_scraper.worker import EXIT_API_ERROR, EXIT_OK

FFMPEG = "ffmpeg version 7.1 Copyright (c) 2000-2024 the FFmpeg developers"
SLIDESHOW = 7000000000000000002
LONG = 7000000000000000003


def target(video_id, *, need_caption=False, max_duration=600):
    shard = f"{video_id % 1000:03d}"
    return MediaTarget(
        id_tiktok=video_id,
        need_caption=need_caption,
        max_duration=max_duration,
        video_path=f"videos/{shard}/{video_id}_360p_1fps.mp4",
        slideshow_dir=f"slideshows/{shard}/{video_id}/",
    )


class FakeApi:
    scraper_id = "worker-1"

    def __init__(self, *claims, lease_seconds=3600.0):
        self.claims = list(claims)
        self.lease_seconds = lease_seconds
        self.requests = []

    def claim_media(self, limit):
        targets = self.claims.pop(0) if self.claims else []
        if isinstance(targets, Exception):
            raise targets
        return MediaClaim(targets=targets[:limit], lease_seconds=self.lease_seconds)

    def submit_media(self, results):
        self.requests.append(results)
        return [
            {"id_tiktok": r["id_tiktok"], "status": "stored", "detail": ""}
            for r in results
        ]

    @property
    def submitted(self):
        return {r["id_tiktok"]: r for request in self.requests for r in request}


class FakeScraper:
    """Pages and downloads per video ID: what to return, or an exception to raise."""

    delay = 0.0

    def __init__(self, pages=None, downloads=None, caption=None):
        self.pages = pages or {}
        self.downloads = downloads or {}
        self.caption = caption
        self.downloaded = []
        self.closed = False

    def get_video(self, video_id):
        page = self.pages.get(
            video_id, {"id": str(video_id), "video": {"duration": 12}}
        )
        if isinstance(page, Exception):
            raise page
        if video_id == SLIDESHOW:
            page = {**page, "imagePost": {"images": [{}, {}]}}
        if video_id == LONG:
            page = {**page, "video": {"duration": 601}}
        if self.caption is not None:
            page = {**page, "video": {**page.get("video", {}), "claInfo": _CLA_INFO}}
        return Video.from_raw(page)

    def get_caption(self, video):
        return self.caption

    def download_media(self, video, folder, *, watermark, max_bytes):
        problem = self.downloads.get(int(video.id))
        if isinstance(problem, Exception):
            raise problem
        self.downloaded.append(int(video.id))
        folder = Path(folder)
        if video.is_slideshow:
            folder /= video.id
            names = [
                (f"{video.id}_01.jpg", "image"),
                (f"{video.id}_02.jpg", "image"),
                (f"{video.id}_audio.mp3", "audio"),
            ]
        else:
            names = [(f"{video.id}.mp4", "video")]
        folder.mkdir(parents=True, exist_ok=True)
        files = []
        for name, kind in names:
            path = folder / name
            path.write_bytes(b"x" * 100)
            source = MediaSource(
                kind=kind, url="https://v.test", name="play", codec="h264"
            )
            files.append(SavedFile(path=path, kind=kind, size_bytes=100, source=source))
        return SavedMedia(
            video_id=video.id, is_slideshow=video.is_slideshow, files=files
        )

    def close(self):
        self.closed = True


_CLA_INFO = {
    "captionInfos": [
        {
            "isOriginalCaption": True,
            "captionFormat": "webvtt",
            "url": "https://example.com/caption.vtt",
        }
    ]
}


class FakeStore:
    def __init__(self, fail_on=None):
        self.uploads = {}
        self.fail_on = fail_on
        self.closed = False

    def upload(self, local_path, path):
        if self.fail_on is not None and len(self.uploads) >= self.fail_on:
            msg = "connection lost"
            raise StoreError(msg)
        data = Path(local_path).read_bytes()
        self.uploads[path] = data
        return StoredFile(
            path=path, size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest()
        )

    def close(self):
        self.closed = True


@pytest.fixture
def fake_compress(monkeypatch):
    """Replaces ffmpeg: writes a small file, or raises what ``failures`` holds."""
    failures = {}

    def compress(source, target, *, threads):
        video_id = int(source.stem)
        if video_id in failures:
            raise failures[video_id]
        target.write_bytes(b"compressed")
        return Compressed(
            path=target,
            size_bytes=10,
            width=360,
            height=640,
            fps=1.0,
            duration=12.0,
            audio_mode="copy",
            audio_codec="aac",
            settings_id=SETTINGS_ID,
            x264_version="164 r3108 31e19f9",
        )

    monkeypatch.setattr(media_worker, "compress", compress)
    return failures


def make_worker(api, scraper, store, tmp_path, **kwargs):
    stores = [store] if not isinstance(store, list) else store

    def connect():
        next_store = stores.pop(0)
        if isinstance(next_store, Exception):
            raise next_store
        return next_store

    return MediaWorker(
        api,
        lambda: scraper,
        connect,
        tmp_dir=tmp_path,
        encoder_version=FFMPEG,
        idle_seconds=0,
        **kwargs,
    )


def outcomes(api):
    return {video_id: r["outcome"] for video_id, r in api.submitted.items()}


def test_video_is_compressed_stored_and_reported(tmp_path, fake_compress):
    video = target(7000000000000000001)
    api, store = FakeApi([video]), FakeStore()
    worker = make_worker(api, FakeScraper(), store, tmp_path)

    stats = worker.run_round(20)

    result = api.submitted[video.id_tiktok]
    assert result["outcome"] == "success"
    assert result["data"]["id"] == str(video.id_tiktok)
    assert "caption" not in result
    assert store.uploads == {video.video_path: b"compressed"}
    assert result["media"] == {
        "kind": "video",
        "files": [
            {
                "path": video.video_path,
                "role": "video",
                "size_bytes": 10,
                "sha256": hashlib.sha256(b"compressed").hexdigest(),
                "width": 360,
                "height": 640,
                "fps": 1.0,
                "duration": 12.0,
                "audio_mode": "copied",
                "audio_codec": "aac",
            }
        ],
        "source": {"variant": "play", "codec": "h264", "size_bytes": 100},
        "encoder": {
            "ffmpeg_version": "ffmpeg version 7.1; libx264 164 r3108 31e19f9",
            "settings_id": SETTINGS_ID,
        },
    }
    assert (stats.scraped, stats.stored_bytes, stats.released) == (1, 10, 0)
    assert store.closed
    # Nothing is left behind in the temporary folder.
    assert list(tmp_path.iterdir()) == []


def test_caption_is_fetched_only_when_the_app_needs_it(tmp_path, fake_compress):
    needed, known = target(11, need_caption=True), target(12)
    caption = Caption(language="eng-US", is_auto_generated=True, vtt="WEBVTT\n")
    api = FakeApi([needed, known])
    worker = make_worker(api, FakeScraper(caption=caption), FakeStore(), tmp_path)

    worker.run_round(20)

    assert api.submitted[11]["caption"]["status"] == "fetched"
    assert "caption" not in api.submitted[12]


def test_slideshow_files_are_stored_as_downloaded(tmp_path, fake_compress):
    slideshow = target(SLIDESHOW)
    fake_compress[SLIDESHOW] = AssertionError("slideshows are not compressed")
    api, store = FakeApi([slideshow]), FakeStore()
    worker = make_worker(api, FakeScraper(), store, tmp_path)

    worker.run_round(20)

    media = api.submitted[SLIDESHOW]["media"]
    folder = slideshow.slideshow_dir
    assert media["kind"] == "slideshow"
    assert [(f["path"], f["role"]) for f in media["files"]] == [
        (f"{folder}{SLIDESHOW}_01.jpg", "image"),
        (f"{folder}{SLIDESHOW}_02.jpg", "image"),
        (f"{folder}{SLIDESHOW}_audio.mp3", "audio"),
    ]
    assert sorted(store.uploads) == [f["path"] for f in media["files"]]


def test_too_long_video_is_reported_with_its_page_and_not_downloaded(
    tmp_path, fake_compress
):
    scraper = FakeScraper()
    api = FakeApi([target(LONG), target(LONG + 10, max_duration=None)])
    worker = make_worker(api, scraper, FakeStore(), tmp_path)

    stats = worker.run_round(20)

    assert api.submitted[LONG]["outcome"] == "too_long"
    assert api.submitted[LONG]["data"]["id"] == str(LONG)
    assert scraper.downloaded == [LONG + 10]
    assert stats.too_long == 1


def test_failures_are_reported_with_their_stage(tmp_path, fake_compress):
    scraper = FakeScraper(
        pages={
            1: VideoUnavailableError(10204, "item doesn't exist"),
            2: PageStructureError("no data"),
        },
        downloads={3: MediaError("file too large")},
    )
    fake_compress[4] = CompressError("short side is 240")
    api = FakeApi([target(i) for i in (1, 2, 3, 4, 5)])
    worker = make_worker(api, scraper, FakeStore(), tmp_path)

    stats = worker.run_round(20)

    submitted = api.submitted
    assert submitted[1]["outcome"] == "unavailable"
    assert submitted[1]["tiktok_status_code"] == 10204
    assert [submitted[i].get("error_stage") for i in (2, 3, 4)] == [
        "page",
        "download",
        "compress",
    ]
    assert submitted[4]["error_type"] == "CompressError"
    assert submitted[5]["outcome"] == "success"
    assert (stats.failed, stats.download_failed, stats.compress_failed) == (3, 1, 1)
    assert list(tmp_path.iterdir()) == []


def test_refused_downloads_count_as_blocks_and_release_the_rest(
    tmp_path, fake_compress
):
    refused = BlockedError("403 Forbidden")
    scraper = FakeScraper(downloads=dict.fromkeys((2, 3, 4), refused))
    api = FakeApi([target(i) for i in (1, 2, 3, 4, 5)])
    worker = make_worker(api, scraper, FakeStore(), tmp_path)

    stats = worker.run_round(20)

    assert outcomes(api) == {
        1: "success",
        2: "released",
        3: "released",
        4: "released",
        5: "released",
    }
    assert stats.aborted
    assert stats.abort_reason == "blocked"


def test_store_failure_releases_what_was_not_stored(tmp_path, fake_compress):
    api = FakeApi([target(i) for i in (1, 2, 3)])
    worker = make_worker(
        api, FakeScraper(), FakeStore(fail_on=1), tmp_path, compress_workers=1
    )

    with pytest.raises(StoreError):
        worker.run_round(20)

    assert outcomes(api) == {1: "success", 2: "released", 3: "released"}
    assert list(tmp_path.iterdir()) == []


def test_store_unreachable_releases_the_claim(tmp_path, fake_compress):
    api = FakeApi([target(1), target(2)])
    scraper = FakeScraper()
    worker = make_worker(api, scraper, StoreError("no route"), tmp_path)

    with pytest.raises(StoreError):
        worker.run_round(20)

    assert outcomes(api) == {1: "released", 2: "released"}
    assert scraper.downloaded == []


def test_run_waits_and_tries_again_after_a_store_failure(tmp_path, fake_compress):
    api = FakeApi([target(1)], [target(1)])
    worker = make_worker(
        api, FakeScraper(), [StoreError("no route"), FakeStore()], tmp_path
    )

    assert worker.run(max_videos=2) == EXIT_OK
    assert [r["outcome"] for request in api.requests for r in request] == [
        "released",
        "success",
    ]


def test_run_once_exits_on_store_failure(tmp_path, fake_compress):
    worker = make_worker(FakeApi([target(1)]), FakeScraper(), StoreError("x"), tmp_path)

    assert worker.run(once=True) == EXIT_API_ERROR


def test_no_round_without_free_disk_space(monkeypatch, tmp_path, fake_compress):
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(
        media_worker.shutil, "disk_usage", lambda path: usage(0, 0, MIN_FREE_BYTES - 1)
    )
    api = FakeApi([target(1)])
    worker = make_worker(api, FakeScraper(), FakeStore(), tmp_path)

    stats = worker.run_round(20)

    assert stats.aborted
    assert stats.abort_reason == "disk"
    assert api.claims  # nothing was claimed


def test_expiring_lease_leaves_time_for_queued_work(tmp_path, fake_compress):
    api = FakeApi(
        [target(1), target(2)], lease_seconds=MediaWorker.LEASE_MARGIN_SECONDS
    )
    worker = make_worker(api, FakeScraper(), FakeStore(), tmp_path)

    stats = worker.run_round(20)

    assert outcomes(api) == {1: "released", 2: "released"}
    assert stats.requested == 0


def test_stop_finishes_downloaded_videos_and_releases_the_rest(tmp_path, fake_compress):
    api = FakeApi([target(1), target(2), target(3)])
    scraper = FakeScraper()
    worker = make_worker(api, scraper, FakeStore(), tmp_path)
    original = scraper.download_media

    def download_then_stop(*args, **kwargs):
        worker.stop.set()
        return original(*args, **kwargs)

    scraper.download_media = download_then_stop

    worker.run_round(20)

    assert outcomes(api) == {1: "success", 2: "released", 3: "released"}


def test_unexpected_error_fails_only_that_video(tmp_path, fake_compress):
    api = FakeApi([target(1), target(2), target(3)])
    scraper = FakeScraper(
        pages={1: RuntimeError("bug")},
        downloads={2: UnicodeEncodeError("ascii", "\u2013", 0, 1, "bad header")},
    )
    worker = make_worker(api, scraper, FakeStore(), tmp_path)

    stats = worker.run_round(20)

    submitted = api.submitted
    assert [submitted[i].get("error_stage") for i in (1, 2)] == ["page", "download"]
    assert submitted[2]["error_type"] == "UnicodeEncodeError"
    assert submitted[3]["outcome"] == "success"
    assert (stats.failed, stats.download_failed) == (2, 1)
    assert list(tmp_path.iterdir()) == []


needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg is not installed",
)


@needs_ffmpeg
def test_real_compression_end_to_end(tmp_path, monkeypatch):
    """Downloads replaced by a generated clip; ffmpeg and the worker are real."""
    import subprocess  # noqa: PLC0415

    clip = tmp_path / "clip.mp4"
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=720x1280:rate=30:duration=3",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=3",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            "-shortest",
            str(clip),
        ],
        check=True,
    )
    scraper = FakeScraper()
    original = scraper.download_media

    def download(*args, **kwargs):
        saved = original(*args, **kwargs)
        shutil.copy(clip, saved.files[0].path)
        return saved

    scraper.download_media = download
    work = tmp_path / "work"
    work.mkdir()
    api, store = FakeApi([target(1)]), FakeStore()
    worker = make_worker(api, scraper, store, work)

    worker.run_round(20)

    file = api.submitted[1]["media"]["files"][0]
    assert (file["width"], file["height"], file["audio_mode"]) == (360, 640, "copied")
    assert file["sha256"] == hashlib.sha256(store.uploads[file["path"]]).hexdigest()
    assert "libx264" in api.submitted[1]["media"]["encoder"]["ffmpeg_version"]


def test_media_rounds_record_the_time_per_stage(tmp_path, fake_compress):
    stats_file = tmp_path / "rounds.jsonl"
    work = tmp_path / "work"
    work.mkdir()
    api = FakeApi([target(1), target(SLIDESHOW)])
    worker = make_worker(api, FakeScraper(), FakeStore(), work, stats_file=stats_file)

    worker.run(once=True)

    record = json.loads(stats_file.read_text())
    assert record["mode"] == "media"
    assert (record["scraped"], record["stored_bytes"]) == (2, 10 + 300)
    for stage in ("page", "caption", "download", "compress", "upload"):
        assert record[f"{stage}_seconds"] >= 0


def test_disk_aborts_are_recorded(monkeypatch, tmp_path, fake_compress):
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(media_worker.shutil, "disk_usage", lambda path: usage(0, 0, 0))
    stats_file = tmp_path / "rounds.jsonl"
    worker = make_worker(
        FakeApi(), FakeScraper(), FakeStore(), tmp_path, stats_file=stats_file
    )

    worker.run(once=True)

    record = json.loads(stats_file.read_text())
    assert (record["claimed"], record["abort_reason"]) == (0, "disk")


def test_results_are_sent_at_most_ten_per_request(tmp_path, fake_compress):
    api = FakeApi([target(i) for i in range(1, 13)])
    worker = make_worker(
        api, FakeScraper(), FakeStore(), tmp_path, submit_batch_size=50
    )

    worker.run_round(20)

    assert [len(request) for request in api.requests] == [10, 2]
