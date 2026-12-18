"""Uploading media files to ddcs-store over SFTP.

ddcs-store only accepts SFTP: one restricted account shared by all workers,
each logging in with its own ssh key, locked into the media folder, allowed to
create and rename files but not to delete them.
The app decides where each file goes; this module puts it there:

* The server's host key is trusted on first use, and every later connection refuses
  a different key. The store is only reachable through WI's VPN.
* The worker logs in with its key file, which must not have a passphrase,
  or, with ``use_agent``, with the same key held by a running ssh agent.
* A file is written as ``<path>.part`` and renamed once complete, so a
  file under its final name is always whole. The rename replaces an
  existing file, e.g. when a video is scraped again.
* Its sha256 is computed while it is sent and returned with its size, for
  ddcs-app to store.
"""

import base64
import hashlib
import io
import logging
import os
import posixpath
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Protocol, Self

import paramiko

logger = logging.getLogger(__name__)

CHUNK_BYTES = 1024 * 1024
CONNECT_TIMEOUT_SECONDS = 20.0
PART_SUFFIX = ".part"

DEFAULT_KEY_PATH = Path("~/.ssh/id_ed25519").expanduser()
DEFAULT_KNOWN_HOSTS = Path("~/.ssh/known_hosts").expanduser()

# Written and renamed by ``check``; replaced on every check, never deleted.
CHECK_FOLDER = ".ddcs-scraper-check"


class StoreError(Exception):
    """ddcs-store could not be reached, or a file could not be stored."""


@dataclass(frozen=True)
class SftpSettings:
    """How to reach ddcs-store.

    Attributes:
        host: Host name or IP address of ddcs-store.
        port: SSH port.
        user: The SFTP account the workers share.
        key_path: This worker's private key; its public key is registered
            with the account.
        use_agent: Sign in with the key held by the ssh agent instead of
            reading ``key_path``: for a key with a passphrase, unlocked with
            ``ssh-add``. The agent's key is found by ``<key_path>.pub``.
        known_hosts: Where ddcs-store's host key is kept; written on the
            first connection if the key isn't in it yet.
        root: Folder the app's paths are relative to; ``.`` is the folder
            the account starts in (the media root, as the account is locked
            into it).
    """

    host: str
    user: str
    key_path: Path = DEFAULT_KEY_PATH
    known_hosts: Path = DEFAULT_KNOWN_HOSTS
    port: int = 22
    root: str = "."
    use_agent: bool = False


@dataclass(frozen=True)
class StoredFile:
    """A file as it arrived on ddcs-store.

    Attributes:
        path: The path the app asked for, relative to the store's root.
        size_bytes: Size of the stored file.
        sha256: SHA-256 of the content sent, as hex.
    """

    path: str
    size_bytes: int
    sha256: str


class TrustOnFirstUse(paramiko.MissingHostKeyPolicy):
    """Accept the host key of a server seen for the first time and save it.

    paramiko asks this policy only about servers that have no key in the
    ``known_hosts`` file yet. A server whose saved key differs never gets
    here: paramiko refuses it with :class:`paramiko.BadHostKeyException`.
    """

    def __init__(self, known_hosts: Path) -> None:
        self.known_hosts = known_hosts

    def missing_host_key(
        self, client: paramiko.SSHClient, hostname: str, key: paramiko.PKey
    ) -> None:
        """Save the key, so later connections are checked against it."""
        line = paramiko.hostkeys.HostKeyEntry([hostname], key).to_line()
        try:
            self.known_hosts.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with self.known_hosts.open("a", encoding="utf-8") as handle:
                handle.write(line)
        except OSError as e:
            msg = f"Could not save the host key to {self.known_hosts}: {e}"
            raise paramiko.SSHException(msg) from e

        client.get_host_keys().add(hostname, key.get_name(), key)
        logger.warning(
            "First connection to %s: trusting its host key %s %s and saving it "
            "to %s. Later connections are refused if the key changes.",
            hostname,
            key.get_name(),
            fingerprint(key),
            self.known_hosts,
        )


def _agent_key(key_path: Path) -> tuple[paramiko.Agent, paramiko.AgentKey]:
    """The ssh agent's copy of the key at ``key_path``, found by its public key.

    Only that key is used, never others the agent holds. The agent must stay
    open until the login is done.

    Raises:
        StoreError: The public key file is missing, or the agent doesn't
            hold that key.
    """
    public_path = key_path.with_name(key_path.name + ".pub")
    try:
        wanted = public_path.read_text().split()[1]
    except (OSError, IndexError) as e:
        msg = (
            f"Public key not found: {public_path}; it says which key in the "
            "ssh agent to use."
        )
        raise StoreError(msg) from e

    agent = paramiko.Agent()
    for key in agent.get_keys():
        if key.get_base64() == wanted:
            return agent, key
    agent.close()
    if not os.environ.get("SSH_AUTH_SOCK"):
        msg = (
            "SFTP_USE_AGENT is set, but no ssh agent is running "
            "(SSH_AUTH_SOCK is not set)."
        )
    else:
        msg = (
            f"The ssh agent doesn't hold the key {key_path}. Add it with: "
            f"ssh-add --apple-use-keychain {key_path} (macOS) or ssh-add {key_path}"
        )
    raise StoreError(msg)


def fingerprint(key: paramiko.PKey) -> str:
    """The key's fingerprint as OpenSSH shows it, e.g. ``SHA256:nThbg6k...``."""
    digest = hashlib.sha256(key.asbytes()).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


class SftpClient(Protocol):
    """The part of :class:`paramiko.SFTPClient` the store uses."""

    def stat(self, path: str) -> paramiko.SFTPAttributes: ...
    def mkdir(self, path: str) -> None: ...
    def open(self, filename: str, mode: str = "r") -> paramiko.SFTPFile: ...
    def posix_rename(self, oldpath: str, newpath: str) -> None: ...
    def close(self) -> None: ...


class MediaStore:
    """A connection to ddcs-store for uploading media files.

    Example::

        with MediaStore.connect(settings) as store:
            stored = store.upload(Path("1234.mp4"), "videos/234/1234_360p_1fps.mp4")

    One connection is meant to be used by one thread at a time.
    """

    def __init__(
        self,
        sftp: SftpClient,
        root: str = ".",
        on_close: Callable[[], None] | None = None,
    ) -> None:
        """Use an open SFTP session; :meth:`connect` creates one.

        Args:
            sftp: The SFTP session.
            root: Folder the app's paths are relative to.
            on_close: Called by :meth:`close` after the session was closed,
                e.g. to close the SSH connection underneath.
        """
        self._sftp = sftp
        self.root = root
        self._on_close = on_close
        # Folders known to exist, so each is checked or created only once.
        self._folders: set[str] = set()

    @classmethod
    def connect(cls, settings: SftpSettings) -> Self:
        """Connect to ddcs-store, checking its host key.

        On the first connection the host key is saved to
        ``settings.known_hosts``; after that, a different key is refused.

        Raises:
            StoreError: The connection failed, the host key changed, or the
                key was refused.
        """
        agent: paramiko.Agent | None = None
        if settings.use_agent:
            agent, agent_key = _agent_key(settings.key_path)
            login: dict[str, Any] = {"pkey": agent_key}
        elif settings.key_path.is_file():
            login = {"key_filename": str(settings.key_path)}
        else:
            msg = f"SFTP key not found: {settings.key_path}"
            raise StoreError(msg)

        client = paramiko.SSHClient()
        if settings.known_hosts.is_file():
            # Loaded as system keys, so paramiko itself never rewrites the file.
            client.load_system_host_keys(str(settings.known_hosts))

        client.set_missing_host_key_policy(TrustOnFirstUse(settings.known_hosts))
        try:
            client.connect(
                settings.host,
                port=settings.port,
                username=settings.user,
                **login,
                allow_agent=False,
                look_for_keys=False,
                timeout=CONNECT_TIMEOUT_SECONDS,
                banner_timeout=CONNECT_TIMEOUT_SECONDS,
                auth_timeout=CONNECT_TIMEOUT_SECONDS,
            )
            sftp = client.open_sftp()
        except paramiko.BadHostKeyException as e:
            client.close()
            msg = (
                f"The host key of {settings.host} does not match the one saved "
                f"in {settings.known_hosts}. Do not connect until it is clear "
                "why it changed. If ddcs-store's key was replaced on purpose, "
                "remove its line from that file; the next connection saves "
                "the new key."
            )
            raise StoreError(msg) from e
        except paramiko.PasswordRequiredException as e:
            client.close()
            msg = (
                f"The key {settings.key_path} is protected by a passphrase, which "
                "the worker cannot enter. Create a key without one for the "
                "worker and set SFTP_KEY_PATH to it, or unlock the key with "
                "ssh-add and set SFTP_USE_AGENT=true."
            )
            raise StoreError(msg) from e
        except paramiko.SSHException as e:
            client.close()
            msg = f"Could not connect to {settings.host}:{settings.port}: {e}"
            raise StoreError(msg) from e
        except OSError as e:
            client.close()
            msg = f"Could not reach {settings.host}:{settings.port}: {e}"
            raise StoreError(msg) from e
        finally:
            # The agent is only needed to sign in.
            if agent is not None:
                agent.close()

        logger.info(
            "Connected to ddcs-store at %s as %s.", settings.host, settings.user
        )
        return cls(sftp, settings.root, on_close=client.close)

    def upload(self, local_path: Path, path: str) -> StoredFile:
        """Store a local file under ``path``.

        Creates missing folders, writes ``<path>.part`` and renames it to
        ``path`` once complete, replacing a file already there.

        Args:
            local_path: The file to upload.
            path: Where to store it, relative to the store's root, as the
                app handed it out, e.g. ``"videos/234/1234_360p_1fps.mp4"``.

        Raises:
            ValueError: ``path`` leaves the store's root or is empty.
            StoreError: The file could not be stored.
        """
        target = self._remote_path(path)
        try:
            with local_path.open("rb") as source:
                return self._store(source, path, target)
        except OSError as e:
            msg = f"Could not store {path}: {e}"
            raise StoreError(msg) from e

    def check(self, name: str) -> StoredFile:
        """Check that files can be stored: upload and rename a small file.

        The file is ``.ddcs-scraper-check/<name>.txt``; each check replaces
        it, as the account may not delete files.

        Args:
            name: Which worker checks, e.g. its scraper ID.

        Raises:
            StoreError: The file could not be stored.
        """
        safe_name = "".join(c if c.isalnum() or c in "-_." else "_" for c in name)
        path = f"{CHECK_FOLDER}/{safe_name or 'worker'}.txt"
        content = f"Written by ddcs-scraper {name!r} to check its access.\n"
        try:
            return self._store(
                io.BytesIO(content.encode()), path, self._remote_path(path)
            )
        except OSError as e:
            msg = f"Could not store {path}: {e}"
            raise StoreError(msg) from e

    def _store(self, source: BinaryIO, path: str, target: str) -> StoredFile:
        """Send ``source`` to ``<target>.part``, check it, rename it to ``target``."""
        part = target + PART_SUFFIX
        digest = hashlib.sha256()
        size = 0
        try:
            self._make_folders(posixpath.dirname(target))

            with self._sftp.open(part, "wb") as remote:
                remote.set_pipelined(True)
                while chunk := source.read(CHUNK_BYTES):
                    remote.write(chunk)
                    digest.update(chunk)
                    size += len(chunk)

            stored_size = self._sftp.stat(part).st_size
            if stored_size != size:
                msg = f"{part} has {stored_size} bytes on the store, {size} were sent."
                raise StoreError(msg)

            self._sftp.posix_rename(part, target)

        except (paramiko.SSHException, EOFError) as e:
            # EOFError: the connection was closed, e.g. by the network.
            msg = f"Could not store {path}: {str(e) or 'the connection was closed'}"
            raise StoreError(msg) from e

        return StoredFile(path=path, size_bytes=size, sha256=digest.hexdigest())

    def close(self) -> None:
        """Close the connection."""
        try:
            self._sftp.close()
        finally:
            if self._on_close is not None:
                self._on_close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _remote_path(self, path: str) -> str:
        """``path`` below the root; refuses anything that would leave it."""
        parts = path.split("/")
        if not path or path.startswith("/") or any(p in ("", ".", "..") for p in parts):
            msg = f"Not a path below the store's root: {path!r}"
            raise ValueError(msg)
        return posixpath.join(self.root, path)

    def _make_folders(self, folder: str) -> None:
        """Create ``folder`` and missing parents below the root."""
        if not folder or folder in self._folders or folder == self.root:
            return
        try:
            self._sftp.stat(folder)
        except FileNotFoundError:
            self._make_folders(posixpath.dirname(folder))
            try:
                self._sftp.mkdir(folder)
            except OSError:
                # Another worker may have created it in the meantime.
                self._sftp.stat(folder)
        self._folders.add(folder)
