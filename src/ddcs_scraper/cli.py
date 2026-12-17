import argparse
import logging
import signal
import sys
import threading
from types import FrameType

from ddcs_scraper import __version__
from ddcs_scraper.api import DDCSClient
from ddcs_scraper.compress import FfmpegMissingError, require_ffmpeg
from ddcs_scraper.config import (
    ConfigError,
    MediaSettings,
    Settings,
    scraper_id_from_env,
    sftp_settings_from_env,
)
from ddcs_scraper.media_worker import MediaWorker
from ddcs_scraper.store import MediaStore, SftpSettings, StoreError
from ddcs_scraper.worker import EXIT_API_ERROR, Worker, make_scraper

logger = logging.getLogger(__name__)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ddcs-scraper",
        usage=(
            "%(prog)s [-h] [--once] [--max-videos N] [--version] [media | check-store]"
        ),
        description=(
            "Claim videos from a ddcs-app instance, scrape their metadata from "
            "tiktok.com and post the results back. Configured through the "
            "environment or a .env file, see .env.example."
        ),
    )
    _add_run_options(parser)
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    commands = parser.add_subparsers(dest="command", metavar="command")
    media = commands.add_parser(
        "media",
        help="store videos' media files on ddcs-store instead of scraping metadata",
        description=(
            "Claim videos from the app's media queue, download their video or "
            "slideshow files, compress videos to 360p at 1 fps, upload the "
            "files to ddcs-store and report back. Needs ffmpeg and the SFTP_* "
            "settings."
        ),
    )
    # Suppressed defaults, so options given before "media" are kept.
    _add_run_options(media, default=argparse.SUPPRESS)
    commands.add_parser(
        "check-store",
        help="check the connection to ddcs-store: upload and rename a test file",
        description=(
            "Connect to ddcs-store with the SFTP_* settings, upload a small test "
            "file and rename it, then exit. The file stays on the store, in "
            ".ddcs-scraper-check/, and is replaced by the next check."
        ),
    )
    args = parser.parse_args(argv)
    if args.command == "check-store":
        return check_store()

    try:
        settings = Settings.from_env()
    except ConfigError as e:
        sys.stderr.write(f"Configuration error: {e}\n")
        return EXIT_API_ERROR

    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # httpx logs every request at INFO, with the full (signed) URL.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    # paramiko logs every connection at INFO.
    logging.getLogger("paramiko").setLevel(logging.WARNING)

    stop = threading.Event()
    _stop_on_signals(stop)
    api = DDCSClient(
        settings.api_url,
        settings.api_token,
        scraper_id=settings.scraper_id,
        sleep=stop.wait,
    )
    if args.command == "media":
        return run_media(
            settings, api, stop, once=args.once, max_videos=args.max_videos
        )

    worker = Worker(
        api=api,
        new_scraper=make_scraper(settings.rate_delay, settings.rate_jitter),
        claim_limit=settings.claim_limit,
        submit_batch_size=settings.submit_batch_size,
        idle_seconds=settings.idle_seconds,
        fetch_captions=settings.fetch_captions,
        caption_delay=settings.caption_delay,
        stats_file=settings.stats_file,
        stop=stop,
    )
    logger.info("Scraper '%s' working for %s.", settings.scraper_id, settings.api_url)
    return worker.run(once=args.once, max_videos=args.max_videos)


def run_media(
    settings: Settings,
    api: DDCSClient,
    stop: threading.Event,
    *,
    once: bool,
    max_videos: int | None,
) -> int:
    """Check ffmpeg and ddcs-store, then work on the media queue."""
    try:
        media = MediaSettings.from_env()
        sftp = sftp_settings_from_env()
        ffmpeg = require_ffmpeg()
        with MediaStore.connect(sftp) as store:
            store.check(settings.scraper_id)
    except (ConfigError, FfmpegMissingError, StoreError) as e:
        logger.error("Cannot store media: %s", e)  # noqa: TRY400
        return EXIT_API_ERROR

    worker = MediaWorker(
        api=api,
        new_scraper=make_scraper(settings.rate_delay, settings.rate_jitter),
        connect_store=lambda: _connect(sftp),
        tmp_dir=media.tmp_dir,
        encoder_version=ffmpeg,
        compress_workers=media.compress_workers,
        ffmpeg_threads=media.ffmpeg_threads,
        max_download_bytes=media.max_download_bytes,
        watermark=media.watermark,
        claim_limit=media.claim_limit,
        submit_batch_size=settings.submit_batch_size,
        idle_seconds=settings.idle_seconds,
        caption_delay=settings.caption_delay,
        stats_file=settings.stats_file,
        stop=stop,
    )
    logger.info(
        "Media worker '%s' working for %s, storing on %s (%s).",
        settings.scraper_id,
        settings.api_url,
        sftp.host,
        ffmpeg.split(" Copyright", 1)[0],
    )
    return worker.run(once=once, max_videos=max_videos)


def _connect(settings: SftpSettings) -> MediaStore:
    return MediaStore.connect(settings)


def check_store() -> int:
    """Connect to ddcs-store and store a test file; report the outcome."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    try:
        settings = sftp_settings_from_env()
        with MediaStore.connect(settings) as store:
            stored = store.check(scraper_id_from_env())
    except (ConfigError, StoreError) as e:
        sys.stderr.write(f"ddcs-store is not usable: {e}\n")
        return EXIT_API_ERROR
    sys.stdout.write(
        f"ddcs-store works: stored {stored.path} ({stored.size_bytes} bytes) "
        f"at {settings.host}.\n"
    )
    return 0


def _stop_on_signals(stop: threading.Event) -> None:
    """First Ctrl+C / SIGTERM: finish the current video, report, exit."""

    def handle(signum: int, frame: FrameType | None) -> None:
        if stop.is_set():
            raise KeyboardInterrupt
        logger.info(
            "Stopping: submitting results and releasing the remaining videos. "
            "Press Ctrl+C again to quit at once."
        )
        stop.set()

    signal.signal(signal.SIGINT, handle)
    signal.signal(signal.SIGTERM, handle)


def _add_run_options(parser: argparse.ArgumentParser, default: object = None) -> None:
    parser.add_argument(
        "--once",
        action="store_true",
        default=False if default is None else default,
        help="do a single round (one claim) and exit",
    )
    parser.add_argument(
        "--max-videos",
        type=_positive_int,
        metavar="N",
        default=default,
        help=(
            "exit after N videos were claimed or when the queue is empty "
            "(for a first test, e.g. 10)"
        ),
    )


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        msg = "must be at least 1"
        raise argparse.ArgumentTypeError(msg)
    return number
