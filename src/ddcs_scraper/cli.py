import argparse
import logging
import signal
import sys
import threading
from types import FrameType

from ddcs_scraper import __version__
from ddcs_scraper.api import DDCSClient
from ddcs_scraper.config import (
    ConfigError,
    Settings,
    scraper_id_from_env,
    sftp_settings_from_env,
)
from ddcs_scraper.store import MediaStore, StoreError
from ddcs_scraper.worker import EXIT_API_ERROR, Worker, make_scraper

logger = logging.getLogger(__name__)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ddcs-scraper",
        usage="%(prog)s [-h] [--once] [--max-videos N] [--version] [check-store]",
        description=(
            "Claim videos from a ddcs-app instance, scrape their metadata from "
            "tiktok.com and post the results back. Configured through the "
            "environment or a .env file, see .env.example."
        ),
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="do a single round (one claim) and exit",
    )
    parser.add_argument(
        "--max-videos",
        type=_positive_int,
        metavar="N",
        help=(
            "exit after N videos were claimed or when the queue is empty "
            "(for a first test, e.g. 10)"
        ),
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    commands = parser.add_subparsers(dest="command", metavar="command")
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

    stop = threading.Event()
    _stop_on_signals(stop)

    worker = Worker(
        api=DDCSClient(
            settings.api_url,
            settings.api_token,
            scraper_id=settings.scraper_id,
            sleep=stop.wait,
        ),
        new_scraper=make_scraper(settings.rate_delay, settings.rate_jitter),
        claim_limit=settings.claim_limit,
        submit_batch_size=settings.submit_batch_size,
        idle_seconds=settings.idle_seconds,
        fetch_captions=settings.fetch_captions,
        caption_delay=settings.caption_delay,
        stop=stop,
    )
    logger.info("Scraper '%s' working for %s.", settings.scraper_id, settings.api_url)
    return worker.run(once=args.once, max_videos=args.max_videos)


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


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        msg = "must be at least 1"
        raise argparse.ArgumentTypeError(msg)
    return number
