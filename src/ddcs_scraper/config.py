import os
import socket
import tempfile
from dataclasses import dataclass
from pathlib import Path

from dotenv import find_dotenv, load_dotenv

from ddcs_scraper.store import DEFAULT_KEY_PATH, DEFAULT_KNOWN_HOSTS, SftpSettings

# Limits the server enforces (ddcs.metadata.scraper.serializers in ddcs-app).
MAX_CLAIM_LIMIT = 500
MAX_RESULTS_PER_REQUEST = 50
# ddcs.metadata.media.serializers in ddcs-app. Media results are capped lower
# so that a request stays below Django's upload limit (2.5 MB).
MAX_MEDIA_CLAIM_LIMIT = 100
MAX_MEDIA_RESULTS_PER_REQUEST = 10
MAX_SCRAPER_ID_LENGTH = 100

_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})


class ConfigError(Exception):
    """Raised when the configuration is missing or unusable."""


@dataclass(frozen=True)
class Settings:
    api_url: str
    api_token: str
    scraper_id: str
    claim_limit: int = 100
    submit_batch_size: int = 10
    idle_seconds: float = 300.0
    rate_delay: float = 1.0
    rate_jitter: float = 0.3
    caption_delay: float = 0.0
    fetch_captions: bool = True
    log_level: str = "INFO"
    # Each round's statistics are appended here as a JSON line, if set.
    stats_file: Path | None = None

    @classmethod
    def from_env(cls) -> "Settings":
        """Read the settings from the environment and a ``.env`` file.

        The ``.env`` file is looked for in the working directory and its
        parents. Variables already set in the environment win.
        """
        load_dotenv(find_dotenv(usecwd=True))

        api_url = os.environ.get("DDCS_API_URL", "").strip().rstrip("/")
        if not api_url.startswith(("http://", "https://")):
            msg = "DDCS_API_URL must be set to the base URL of the ddcs-app instance."
            raise ConfigError(msg)
        api_token = os.environ.get("DDCS_API_TOKEN", "").strip()
        if not api_token:
            msg = "DDCS_API_TOKEN must be set."
            raise ConfigError(msg)

        return cls(
            api_url=api_url,
            api_token=api_token,
            scraper_id=scraper_id_from_env(),
            claim_limit=_int("DDCS_CLAIM_LIMIT", 100, 1, MAX_CLAIM_LIMIT),
            submit_batch_size=_int(
                "DDCS_SUBMIT_BATCH_SIZE", 10, 1, MAX_RESULTS_PER_REQUEST
            ),
            idle_seconds=_float("DDCS_IDLE_SECONDS", 300.0),
            rate_delay=_float("TIKTOK_RATE_DELAY", 1.0),
            rate_jitter=_float("TIKTOK_RATE_JITTER", 0.3, below=1.0),
            caption_delay=_float("TIKTOK_CAPTION_DELAY", 0.0),
            fetch_captions=_bool("TIKTOK_FETCH_CAPTIONS", default=True),
            log_level=os.environ.get("LOG_LEVEL", "").strip().upper() or "INFO",
            stats_file=_stats_file(),
        )


@dataclass(frozen=True)
class MediaSettings:
    """Settings of the media worker (``ddcs-scraper media``) only."""

    claim_limit: int = 50
    compress_workers: int = 2
    ffmpeg_threads: int = 1
    tmp_dir: Path = Path(tempfile.gettempdir())
    max_download_bytes: int = 500 * 1000**2
    watermark: bool = False

    @classmethod
    def from_env(cls) -> "MediaSettings":
        """Read the media settings from the environment and a ``.env`` file."""
        load_dotenv(find_dotenv(usecwd=True))
        source = (_raw("MEDIA_SOURCE") or "clean").lower()
        if source not in ("clean", "watermarked"):
            msg = "MEDIA_SOURCE must be clean or watermarked."
            raise ConfigError(msg)
        tmp_dir = Path(_raw("MEDIA_TMP_DIR") or tempfile.gettempdir()).expanduser()
        try:
            tmp_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            msg = f"MEDIA_TMP_DIR {tmp_dir} can't be created: {e}"
            raise ConfigError(msg) from e
        return cls(
            claim_limit=_int("DDCS_MEDIA_CLAIM_LIMIT", 50, 1, MAX_MEDIA_CLAIM_LIMIT),
            compress_workers=_int("MEDIA_COMPRESS_WORKERS", 2, 1, 64),
            ffmpeg_threads=_int("FFMPEG_THREADS", 1, 0, 64),
            tmp_dir=tmp_dir,
            max_download_bytes=_int("MEDIA_MAX_DOWNLOAD_MB", 500, 1, 100_000) * 1000**2,
            watermark=source == "watermarked",
        )


def _stats_file() -> Path | None:
    raw = _raw("STATS_FILE")
    if raw is None:
        return None
    path = Path(raw).expanduser()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        msg = f"The folder for STATS_FILE {path} can't be created: {e}"
        raise ConfigError(msg) from e
    return path


def scraper_id_from_env() -> str:
    """This instance's name: ``DDCS_SCRAPER_ID``, or the host name."""
    scraper_id = os.environ.get("DDCS_SCRAPER_ID", "").strip()
    return (scraper_id or socket.gethostname())[:MAX_SCRAPER_ID_LENGTH]


def sftp_settings_from_env() -> SftpSettings:
    """Read how to reach ddcs-store from the environment and a ``.env`` file.

    Only needed for uploading media, so the metadata worker runs without
    these variables.
    """
    load_dotenv(find_dotenv(usecwd=True))
    missing = [name for name in ("SFTP_HOST", "SFTP_USER") if _raw(name) is None]
    if missing:
        msg = f"Set these to reach ddcs-store: {', '.join(missing)}."
        raise ConfigError(msg)
    return SftpSettings(
        host=os.environ["SFTP_HOST"].strip(),
        port=_int("SFTP_PORT", 22, 1, 65535),
        user=os.environ["SFTP_USER"].strip(),
        key_path=Path(_raw("SFTP_KEY_PATH") or DEFAULT_KEY_PATH).expanduser(),
        known_hosts=Path(_raw("SFTP_KNOWN_HOSTS") or DEFAULT_KNOWN_HOSTS).expanduser(),
        root=_raw("SFTP_ROOT") or ".",
        use_agent=_bool("SFTP_USE_AGENT", default=False),
    )


def _raw(name: str) -> str | None:
    value = os.environ.get(name, "").strip()
    return value or None


def _int(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = _raw(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = None
    if value is None or not minimum <= value <= maximum:
        msg = f"{name} must be a whole number from {minimum} to {maximum}."
        raise ConfigError(msg)
    return value


def _float(name: str, default: float, below: float | None = None) -> float:
    raw = _raw(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = None
    if value is None or value < 0 or (below is not None and value >= below):
        upper = "" if below is None else f" and less than {below:g}"
        msg = f"{name} must be a number, at least 0{upper}."
        raise ConfigError(msg)
    return value


def _bool(name: str, *, default: bool) -> bool:
    raw = _raw(name)
    if raw is None:
        return default
    if raw.lower() in _TRUE:
        return True
    if raw.lower() in _FALSE:
        return False
    msg = f"{name} must be true or false."
    raise ConfigError(msg)
