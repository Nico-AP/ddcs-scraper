"""Works on ddcs-app's media queue: store each video's media on ddcs-store.

Per claimed video:

1. **Fetch** (this thread, at the usual TikTok pace): load the page, check
   the length cap, download the video or the slideshow's files to a
   temporary folder, fetch the caption if the app still needs it.
2. **Compress and upload** (a few threads): compress a video to 360p at
   1 fps (:mod:`ddcs_scraper.compress`), then upload it, or a slideshow's
   files as downloaded, to the paths the app handed out. Uploads go one at
   a time over a single SFTP connection.
3. **Report**: the page data, the caption and what was stored go to the app
   in batches.

Blocks and page failures are handled as by the metadata worker
(:class:`ddcs_scraper.worker.Worker`); a refused download counts as a block.
A failure is reported with the stage it happened in (``page``, ``download``
or ``compress``), as the app counts the attempts of each stage separately.
Problems that say nothing about the video (a block, ddcs-store not being
reachable, a full disk) release it instead, so that no attempt is counted.
"""

import logging
import shutil
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tiktok_metadata_kit.scraper import (
    BlockedError,
    SavedMedia,
    ScraperError,
    TikTokScraper,
    Video,
    VideoUnavailableError,
)

from ddcs_scraper.api import DDCSApiError, DDCSClient, MediaClaim, MediaTarget
from ddcs_scraper.compress import (
    Compressed,
    CompressError,
    FfmpegMissingError,
    compress,
)
from ddcs_scraper.config import MAX_MEDIA_RESULTS_PER_REQUEST
from ddcs_scraper.store import MediaStore, StoreError
from ddcs_scraper.worker import (
    ABORT_REASON_BLOCKED,
    ABORT_REASON_CONSECUTIVE_FAILURES,
    RoundStats,
    Worker,
    _int_or_none,
    _Outbox,
)

logger = logging.getLogger(__name__)

ABORT_REASON_DISK = "disk"

# The temporary folder must have this much free space for a round to start.
MIN_FREE_BYTES = 2 * 1024**3
# Largest download accepted by default (500 MB).
DEFAULT_MAX_DOWNLOAD_BYTES = 500 * 1000**2

# The app's names for how the compression handled the audio.
_AUDIO_MODES = {"copy": "copied", "aac": "reencoded", "none": "none"}

STAGE_PAGE = "page"
STAGE_DOWNLOAD = "download"
STAGE_COMPRESS = "compress"


@dataclass
class MediaRoundStats(RoundStats):
    """``scraped`` counts the videos whose media was stored."""

    too_long: int = 0
    # Included in ``failed``.
    download_failed: int = 0
    compress_failed: int = 0
    stored_bytes: int = 0
    # Time spent per stage. Compressing and uploading run alongside the
    # downloads, in several threads, so the stages add up to more than the
    # round took.
    download_seconds: float = 0.0
    compress_seconds: float = 0.0
    upload_seconds: float = 0.0


@dataclass
class _Job:
    """A downloaded video, waiting to be compressed and uploaded."""

    target: MediaTarget
    # What goes to the app besides the outcome and the media: data, caption.
    result: dict[str, Any]
    saved: SavedMedia
    # Everything downloaded or written for the video; removed when done.
    folder: Path
    # Measured by the thread that stores the media.
    compress_seconds: float = 0.0
    upload_seconds: float = 0.0


class MediaWorker(Worker):
    """Claims videos from the media queue and stores their media files."""

    MODE = "media"

    # A first guess at how long compressing and uploading one video takes,
    # until the round has measured it.
    INITIAL_JOB_SECONDS = 10.0

    def __init__(  # noqa: PLR0913
        self,
        api: DDCSClient,
        new_scraper: Callable[[], TikTokScraper],
        connect_store: Callable[[], MediaStore],
        *,
        tmp_dir: Path,
        encoder_version: str,
        compress_workers: int = 2,
        ffmpeg_threads: int = 1,
        max_download_bytes: int | None = DEFAULT_MAX_DOWNLOAD_BYTES,
        watermark: bool = False,
        claim_limit: int = 50,
        submit_batch_size: int = 10,
        idle_seconds: float = 300.0,
        caption_delay: float = 0.0,
        stats_file: Path | None = None,
        stop: threading.Event | None = None,
    ) -> None:
        """Set up the worker; nothing is claimed before :meth:`run`.

        Args:
            api: The ddcs-app client.
            new_scraper: Creates a scraper; called again after a block.
            connect_store: Opens a connection to ddcs-store; called once per
                round that claimed videos.
            tmp_dir: Where downloads and compressed files are kept until
                they are uploaded.
            encoder_version: The ffmpeg (and libx264) version, recorded
                with every compressed video.
            compress_workers: ffmpeg processes running at the same time.
            ffmpeg_threads: Threads per ffmpeg process; 0 lets ffmpeg decide.
            max_download_bytes: Larger files are not downloaded; reported
                as a failed download.
            watermark: Download TikTok's watermarked file instead of the
                clean stream.
            claim_limit: Videos claimed per round.
            submit_batch_size: Results sent per request; at most
                :data:`~ddcs_scraper.config.MAX_MEDIA_RESULTS_PER_REQUEST`,
                which the app accepts.
            idle_seconds: Pause when the queue is empty or a service is
                unreachable.
            caption_delay: Seconds to wait before each caption download.
            stats_file: Append each round's statistics to this file.
            stop: Set to finish the current videos, report and return.
        """
        super().__init__(
            api,
            new_scraper,
            claim_limit=claim_limit,
            submit_batch_size=min(submit_batch_size, MAX_MEDIA_RESULTS_PER_REQUEST),
            idle_seconds=idle_seconds,
            fetch_captions=True,
            caption_delay=caption_delay,
            stats_file=stats_file,
            stop=stop,
        )
        self.connect_store = connect_store
        self.tmp_dir = tmp_dir
        self.encoder_version = encoder_version
        self.compress_workers = compress_workers
        self.ffmpeg_threads = ffmpeg_threads
        self.max_download_bytes = max_download_bytes
        self.watermark = watermark
        # Downloaded videos waiting for or in compression; more are not
        # downloaded, which caps the disk space used.
        self.max_pending = compress_workers * 2
        self.job_seconds = self.INITIAL_JOB_SECONDS

    def run_round(self, limit: int) -> MediaRoundStats:
        """Claim up to ``limit`` videos, store their media and report back.

        Raises:
            DDCSApiError: The app could not be reached; unsent results are
                lost and their videos return to the queue with the lease.
            StoreError: ddcs-store could not be used; the videos not stored
                were released.
        """
        stats = MediaRoundStats()
        free = shutil.disk_usage(self.tmp_dir).free
        if free < MIN_FREE_BYTES:
            logger.error(
                "Only %.1f GB free in %s; %.1f GB are needed to start a round.",
                free / 1e9,
                self.tmp_dir,
                MIN_FREE_BYTES / 1e9,
            )
            stats.aborted = True
            stats.abort_reason = ABORT_REASON_DISK
            return stats

        started = time.monotonic()
        claim = self.api.claim_media(limit)
        stats.claimed = len(claim.targets)
        if not claim.targets:
            return stats
        logger.info(
            "Claimed %s videos for their media, reserved for %.0f minutes.",
            stats.claimed,
            claim.lease_seconds / 60,
        )

        outbox = _Outbox(self.api.submit_media, self.submit_batch_size, stats)
        unreported = {target.id_tiktok: None for target in claim.targets}
        try:
            store = self.connect_store()
        except StoreError:
            self._release(unreported, outbox, stats)
            raise

        try:
            with tempfile.TemporaryDirectory(
                dir=self.tmp_dir, prefix="ddcs-media-"
            ) as folder:
                _Round(
                    worker=self,
                    claim=claim,
                    store=store,
                    folder=Path(folder),
                    outbox=outbox,
                    unreported=unreported,
                    stats=stats,
                ).run(started)
        except DDCSApiError:
            raise
        except BaseException:
            # Don't sit on the lease when something unexpected ends the round.
            self._release(unreported, outbox, stats, best_effort=True)
            raise
        finally:
            _close_quietly(store)

        self._release(unreported, outbox, stats)
        stats.seconds = round(time.monotonic() - started, 1)
        return stats

    def store_media(self, job: _Job, store: MediaStore, lock: threading.Lock) -> dict:
        """Compress (videos only) and upload a downloaded video's media.

        Runs in a worker thread. Returns the result's fields besides the
        video ID: a success, or a failure in the compress stage.

        Raises:
            StoreError: The upload failed.
            FfmpegMissingError: ffmpeg can no longer be run.
        """
        try:
            if job.saved.is_slideshow:
                media = self._upload_slideshow(job, store, lock)
            else:
                try:
                    compressed = self._compress(job)
                except FfmpegMissingError:
                    raise
                except CompressError as e:
                    return _failed(STAGE_COMPRESS, e)
                media = self._upload_video(job, compressed, store, lock)
            return {"outcome": "success", **job.result, "media": media}
        finally:
            shutil.rmtree(job.folder, ignore_errors=True)

    def _compress(self, job: _Job) -> Compressed:
        downloaded = job.saved.files[0].path
        started = time.monotonic()
        try:
            return compress(
                downloaded,
                job.folder / f"{job.target.id_tiktok}_360p_1fps.mp4",
                threads=self.ffmpeg_threads,
            )
        finally:
            job.compress_seconds = time.monotonic() - started
            # Only the compressed file is kept.
            downloaded.unlink(missing_ok=True)

    def _upload_video(
        self,
        job: _Job,
        compressed: Compressed,
        store: MediaStore,
        lock: threading.Lock,
    ) -> dict[str, Any]:
        with lock:
            started = time.monotonic()
            stored = store.upload(compressed.path, job.target.video_path)
            job.upload_seconds = time.monotonic() - started
        source = job.saved.files[0]
        return {
            "kind": "video",
            "files": [
                {
                    "path": stored.path,
                    "role": "video",
                    "size_bytes": stored.size_bytes,
                    "sha256": stored.sha256,
                    "width": compressed.width,
                    "height": compressed.height,
                    "fps": compressed.fps,
                    "duration": compressed.duration,
                    "audio_mode": _AUDIO_MODES[compressed.audio_mode],
                    "audio_codec": compressed.audio_codec[:32],
                }
            ],
            "source": {
                "variant": source.source.name,
                "codec": source.source.codec or "",
                "size_bytes": source.size_bytes,
            },
            "encoder": {
                "ffmpeg_version": _encoder(self.encoder_version, compressed),
                "settings_id": compressed.settings_id,
            },
        }

    @staticmethod
    def _upload_slideshow(
        job: _Job, store: MediaStore, lock: threading.Lock
    ) -> dict[str, Any]:
        files = []
        for saved in job.saved.files:
            # The kit names the files as the app expects: <id>_01.jpg, ...,
            # <id>_audio.mp3.
            path = job.target.slideshow_dir + saved.path.name
            with lock:
                started = time.monotonic()
                stored = store.upload(saved.path, path)
                job.upload_seconds += time.monotonic() - started
            files.append(
                {
                    "path": stored.path,
                    "role": "audio" if saved.kind == "audio" else "image",
                    "size_bytes": stored.size_bytes,
                    "sha256": stored.sha256,
                }
            )
        return {"kind": "slideshow", "files": files}

    @staticmethod
    def _log_round(stats: RoundStats) -> None:
        assert isinstance(stats, MediaRoundStats)
        logger.info(
            "Round done in %.0f s (%.1f videos/min): %s stored (%.1f MB), "
            "%s too long, %s unavailable, %s failed (%s download, %s compress), "
            "%s blocked, %s released; captions: %s fetched, %s failed; "
            "%s not accepted by the server.",
            stats.seconds,
            stats.videos_per_minute,
            stats.scraped,
            stats.stored_bytes / 1e6,
            stats.too_long,
            stats.unavailable,
            stats.failed,
            stats.download_failed,
            stats.compress_failed,
            stats.blocked,
            stats.released,
            stats.captions_fetched,
            stats.captions_failed,
            stats.rejected,
        )
        if stats.aborted:
            logger.error("Round aborted (%s).", stats.abort_reason)


class _Round:
    """One round of :class:`MediaWorker`: fetch on this thread, store in others."""

    def __init__(  # noqa: PLR0913
        self,
        *,
        worker: MediaWorker,
        claim: MediaClaim,
        store: MediaStore,
        folder: Path,
        outbox: _Outbox,
        unreported: dict[int, None],
        stats: MediaRoundStats,
    ) -> None:
        self.worker = worker
        self.claim = claim
        self.store = store
        self.folder = folder
        self.outbox = outbox
        self.unreported = unreported
        self.stats = stats
        self.store_lock = threading.Lock()
        self.pending: dict[Future, _Job] = {}
        self.store_error: StoreError | None = None
        self.consecutive_blocks = 0
        # Page failures held back until it is clear whether they are single
        # ones or a streak (see Worker._scrape).
        self.failure_streak: list[tuple[int, ScraperError]] = []

    def run(self, started: float) -> None:
        executor = ThreadPoolExecutor(
            max_workers=self.worker.compress_workers, thread_name_prefix="media"
        )
        try:
            self._fetch_all(executor, started)
            self._report_failures()
            # Finish what was downloaded, also when stopping.
            while self.pending:
                self._collect(block=True)
        finally:
            executor.shutdown(wait=False, cancel_futures=True)
        if self.store_error is not None:
            # MediaWorker.run_round releases what was not stored.
            raise self.store_error

    def _fetch_all(self, executor: ThreadPoolExecutor, started: float) -> None:
        worker = self.worker
        for target in self.claim.targets:
            self._collect(block=False)
            while len(self.pending) >= worker.max_pending:
                self._collect(block=True)
            if self._should_stop(started):
                return

            self.stats.requested += 1
            job = self._fetch(target)
            if self.stats.aborted:
                return
            if job is not None:
                future = executor.submit(
                    self._timed, worker.store_media, job, self.store, self.store_lock
                )
                self.pending[future] = job

    def _should_stop(self, started: float) -> bool:
        if self.worker.stop.is_set():
            return True
        if self.store_error is not None:
            return True
        # Leave time for the videos still to be compressed and uploaded.
        backlog = (
            len(self.pending) * self.worker.job_seconds / self.worker.compress_workers
        )
        deadline = (
            started
            + self.claim.lease_seconds
            - self.worker.LEASE_MARGIN_SECONDS
            - backlog
        )
        if time.monotonic() > deadline:
            logger.warning("The lease is about to run out; ending the round.")
            return True
        return False

    def _fetch(self, target: MediaTarget) -> _Job | None:  # noqa: PLR0911
        """Load the page and download the media; report what ends here."""
        worker = self.worker
        video_id = target.id_tiktok
        try:
            video = worker._get_video(video_id, self.stats)  # noqa: SLF001
        except BlockedError:
            self._blocked()
            return None
        except VideoUnavailableError as error:
            self._served()
            self.consecutive_blocks = 0
            self._report(
                video_id,
                "unavailable",
                tiktok_status_code=_int_or_none(error.status_code),
                error_msg=error.status_msg or "",
            )
            self.stats.unavailable += 1
            return None
        except ScraperError as error:
            self.failure_streak.append((video_id, error))
            if len(self.failure_streak) >= worker.CONSECUTIVE_FAILURES_BEFORE_ABORT:
                # Probably not the videos: released, so no attempt counts.
                self.failure_streak.clear()
                self._abort(ABORT_REASON_CONSECUTIVE_FAILURES)
            return None
        except Exception as error:
            # A bug, but only this video's: reported, so it isn't handed out again.
            logger.exception("Unexpected error loading video %s.", video_id)
            self._report_failed(target, STAGE_PAGE, error)
            return None

        self._served()
        result: dict[str, Any] = {"data": video.raw}

        if _too_long(video, target):
            # The page is still worth storing, as a new scrape.
            if target.need_caption:
                result["caption"] = worker._fetch_caption(video, self.stats)  # noqa: SLF001
            self._report(video_id, "too_long", **result)
            self.stats.too_long += 1
            self.consecutive_blocks = 0
            return None

        folder = self.folder / str(video_id)
        saved = self._download(target, video, folder)
        if saved is None:
            return None
        self.consecutive_blocks = 0
        if target.need_caption:
            result["caption"] = worker._fetch_caption(video, self.stats)  # noqa: SLF001
        return _Job(target=target, result=result, saved=saved, folder=folder)

    def _download(
        self, target: MediaTarget, video: Video, folder: Path
    ) -> SavedMedia | None:
        """Download the media to ``folder``; report and clean up if that fails."""
        worker = self.worker
        started = time.monotonic()
        try:
            return worker.scraper.download_media(
                video,
                folder,
                watermark=worker.watermark,
                max_bytes=worker.max_download_bytes,
            )
        except BlockedError:
            shutil.rmtree(folder, ignore_errors=True)
            self._blocked()
        except OSError:
            shutil.rmtree(folder, ignore_errors=True)
            logger.exception("Could not save the media of video %s.", video.id)
            self._abort(ABORT_REASON_DISK)
        except Exception as error:
            # ScraperError, or a bug that concerns only this video.
            shutil.rmtree(folder, ignore_errors=True)
            if isinstance(error, ScraperError):
                self.consecutive_blocks = 0
            else:
                logger.exception("Unexpected error downloading video %s.", video.id)
            self._report_failed(target, STAGE_DOWNLOAD, error)
            self.stats.download_failed += 1
        finally:
            self.stats.download_seconds += time.monotonic() - started
        return None

    def _timed(
        self,
        function: Callable[..., dict[str, Any]],
        *args: Any,  # noqa: ANN401
    ) -> tuple[dict[str, Any], float]:
        if self.store_error is not None:
            # No point in compressing what can't be uploaded.
            raise self.store_error
        started = time.monotonic()
        result = function(*args)
        return result, time.monotonic() - started

    def _collect(self, *, block: bool) -> None:
        """Report the videos whose storing finished."""
        if not self.pending:
            return
        done, _ = wait(
            self.pending, timeout=None if block else 0, return_when=FIRST_COMPLETED
        )
        for future in done:
            job = self.pending.pop(future)
            video_id = job.target.id_tiktok
            # Also for jobs that failed: the time was spent.
            self.stats.compress_seconds += job.compress_seconds
            self.stats.upload_seconds += job.upload_seconds
            try:
                result, seconds = future.result()
            except StoreError as e:
                if self.store_error is None:
                    self.store_error = e
                    logger.error(  # noqa: TRY400
                        "ddcs-store failed; releasing the videos not stored: %s", e
                    )
                continue
            except FfmpegMissingError:
                raise
            except Exception:
                # Released at the end of the round: says nothing about the video.
                logger.exception("Could not store the media of video %s.", video_id)
                continue

            # Smoothed, so a single long video doesn't dominate.
            self.worker.job_seconds = 0.7 * self.worker.job_seconds + 0.3 * seconds
            if result["outcome"] == "success":
                self.stats.scraped += 1
                self.stats.stored_bytes += sum(
                    file["size_bytes"] for file in result["media"]["files"]
                )
            else:
                self.stats.failed += 1
                self.stats.compress_failed += 1
            self._report(video_id, **result)

    def _report(self, video_id: int, outcome: str, **fields: Any) -> None:  # noqa: ANN401
        """Queue a video's result for the app."""
        del self.unreported[video_id]
        self.outbox.add({"id_tiktok": video_id, "outcome": outcome, **fields})

    def _report_failed(self, target: MediaTarget, stage: str, error: Exception) -> None:
        self._report(target.id_tiktok, **_failed(stage, error))
        self.stats.failed += 1

    def _report_failures(self) -> None:
        """Report held-back page failures as ordinary failures."""
        for video_id, error in self.failure_streak:
            self._report(
                video_id,
                "failed",
                error_stage=STAGE_PAGE,
                error_type=type(error).__name__,
                error_msg=str(error),
            )
            self.stats.failed += 1
        self.failure_streak.clear()

    def _served(self) -> None:
        """TikTok served a page: the failures before were not a streak.

        Doesn't end a streak of blocks; a refused download continues it.
        """
        self._report_failures()

    def _blocked(self) -> None:
        """A refused page or download; the video goes back to the queue."""
        self.stats.blocked += 1
        self.consecutive_blocks += 1
        if self.consecutive_blocks >= self.worker.CONSECUTIVE_BLOCKS_BEFORE_ABORT:
            self._abort(ABORT_REASON_BLOCKED)

    def _abort(self, reason: str) -> None:
        self.stats.aborted = True
        self.stats.abort_reason = reason


def _too_long(video: Video, target: MediaTarget) -> bool:
    """Whether a video is longer than the app collects; slideshows never are."""
    return (
        not video.is_slideshow
        and target.max_duration is not None
        and video.duration is not None
        and video.duration > target.max_duration
    )


def _failed(stage: str, error: Exception) -> dict[str, Any]:
    return {
        "outcome": "failed",
        "error_stage": stage,
        "error_type": type(error).__name__,
        "error_msg": str(error),
    }


def _encoder(ffmpeg: str, compressed: Compressed) -> str:
    """The versions that made a file, e.g. "ffmpeg version 7.1; libx264 164 r3108"."""
    version = ffmpeg.split(" Copyright", 1)[0].strip()
    if compressed.x264_version:
        version += f"; libx264 {compressed.x264_version}"
    return version[:255]


def _close_quietly(store: MediaStore) -> None:
    try:
        store.close()
    except Exception:
        logger.debug("Closing the connection to ddcs-store failed.", exc_info=True)
