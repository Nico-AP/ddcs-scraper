import base64
import hashlib
from pathlib import Path

import paramiko
import pytest

from ddcs_scraper import cli, store
from ddcs_scraper.config import (
    ConfigError,
    MediaSettings,
    Settings,
    sftp_settings_from_env,
)
from ddcs_scraper.store import (
    DEFAULT_KEY_PATH,
    DEFAULT_KNOWN_HOSTS,
    MediaStore,
    SftpSettings,
    StoredFile,
    StoreError,
    TrustOnFirstUse,
    fingerprint,
)


class FakeRemoteFile:
    def __init__(self, path, *, fail_after=None, error=None, drop=False):
        self.path = path
        self.fail_after = fail_after
        self.error = error or paramiko.SSHException("connection lost")
        self.drop = drop
        self.handle = path.open("wb")
        self.written = 0

    def set_pipelined(self, pipelined):
        pass

    def write(self, data):
        if self.fail_after is not None and self.written >= self.fail_after:
            raise self.error
        self.written += len(data)
        if not self.drop:
            self.handle.write(data)

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.handle.close()


class FakeSftp:
    """The SFTP calls the store makes, on a local folder."""

    def __init__(self, root, **file_options):
        self.root = Path(root)
        self.file_options = file_options
        self.mkdirs = []
        self.closed = False

    def _local(self, path):
        return self.root / path

    def stat(self, path):
        local = self._local(path)
        if not local.exists():
            raise FileNotFoundError(path)
        attributes = paramiko.SFTPAttributes()
        attributes.st_size = local.stat().st_size
        return attributes

    def mkdir(self, path):
        self.mkdirs.append(path)
        self._local(path).mkdir()

    def open(self, filename, mode="r"):
        assert mode == "wb"
        return FakeRemoteFile(self._local(filename), **self.file_options)

    def posix_rename(self, oldpath, newpath):
        self._local(oldpath).replace(self._local(newpath))

    def close(self):
        self.closed = True


def files_in(folder):
    return sorted(
        str(path.relative_to(folder)) for path in folder.rglob("*") if path.is_file()
    )


@pytest.fixture
def remote(tmp_path):
    folder = tmp_path / "store"
    folder.mkdir()
    return folder


@pytest.fixture
def video(tmp_path):
    path = tmp_path / "1234.mp4"
    path.write_bytes(b"x" * (store.CHUNK_BYTES + 10))
    return path


def test_upload_stores_the_file_under_the_given_path(remote, video):
    sftp = FakeSftp(remote)
    media_store = MediaStore(sftp)

    stored = media_store.upload(video, "videos/234/1234_360p_1fps.mp4")

    content = video.read_bytes()
    assert stored == StoredFile(
        path="videos/234/1234_360p_1fps.mp4",
        size_bytes=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
    )
    assert files_in(remote) == ["videos/234/1234_360p_1fps.mp4"]
    assert (remote / stored.path).read_bytes() == content


def test_folders_are_created_once(remote, video):
    sftp = FakeSftp(remote)
    media_store = MediaStore(sftp)

    media_store.upload(video, "slideshows/234/1234/01.jpg")
    media_store.upload(video, "slideshows/234/1234/02.jpg")

    assert sftp.mkdirs == ["./slideshows", "./slideshows/234", "./slideshows/234/1234"]


def test_upload_replaces_an_existing_file(remote, video):
    (remote / "videos").mkdir()
    (remote / "videos" / "1234.mp4").write_bytes(b"old")

    MediaStore(FakeSftp(remote)).upload(video, "videos/1234.mp4")

    assert (remote / "videos" / "1234.mp4").read_bytes() == video.read_bytes()


def test_root_is_put_in_front(remote, video):
    (remote / "media").mkdir()
    MediaStore(FakeSftp(remote), root="media").upload(video, "videos/1234.mp4")
    assert files_in(remote) == ["media/videos/1234.mp4"]


@pytest.mark.parametrize(
    "path", ["", "/etc/passwd", "../outside.mp4", "videos/../../x", "videos//x", "./x"]
)
def test_paths_outside_the_root_are_refused(remote, video, path):
    with pytest.raises(ValueError, match="Not a path below"):
        MediaStore(FakeSftp(remote)).upload(video, path)
    assert files_in(remote) == []


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (paramiko.SSHException("connection lost"), "connection lost"),
        (EOFError(), "the connection was closed"),
    ],
)
def test_interrupted_upload_leaves_no_file_under_the_final_name(
    remote, video, error, message
):
    sftp = FakeSftp(remote, fail_after=store.CHUNK_BYTES, error=error)

    with pytest.raises(StoreError, match=message):
        MediaStore(sftp).upload(video, "videos/1234.mp4")

    assert files_in(remote) == ["videos/1234.mp4.part"]


def test_incomplete_file_is_not_renamed(remote, video):
    sftp = FakeSftp(remote, drop=True)

    with pytest.raises(StoreError, match="bytes on the store"):
        MediaStore(sftp).upload(video, "videos/1234.mp4")

    assert files_in(remote) == ["videos/1234.mp4.part"]


def test_missing_local_file_is_a_store_error(remote, tmp_path):
    with pytest.raises(StoreError, match="Could not store"):
        MediaStore(FakeSftp(remote)).upload(tmp_path / "missing.mp4", "videos/x.mp4")


def test_check_writes_a_named_file(remote):
    stored = MediaStore(FakeSftp(remote)).check("worker 1/a")

    assert stored.path == ".ddcs-scraper-check/worker_1_a.txt"
    assert files_in(remote) == [".ddcs-scraper-check/worker_1_a.txt"]


def test_close_closes_the_session_and_the_connection(remote):
    closed = []
    sftp = FakeSftp(remote)
    with MediaStore(sftp, on_close=lambda: closed.append(True)):
        pass
    assert sftp.closed
    assert closed == [True]


# --- Connecting ---


class FakeSSHClient:
    """Records how the connection is set up; raises ``error`` on connect."""

    instances: list = []  # noqa: RUF012 (reset by the ``ssh`` fixture)
    error = None

    def __init__(self):
        self.host_keys_file = None
        self.added_keys = paramiko.HostKeys()
        self.policy = None
        self.connect_kwargs = None
        self.closed = False
        FakeSSHClient.instances.append(self)

    def load_system_host_keys(self, filename):
        self.host_keys_file = filename

    def get_host_keys(self):
        return self.added_keys

    def set_missing_host_key_policy(self, policy):
        self.policy = policy

    def connect(self, hostname, **kwargs):
        if self.error:
            raise self.error
        self.connect_kwargs = {"hostname": hostname, **kwargs}

    def open_sftp(self):
        return FakeSftp(".")

    def close(self):
        self.closed = True


@pytest.fixture
def ssh(monkeypatch):
    FakeSSHClient.instances = []
    FakeSSHClient.error = None
    monkeypatch.setattr(store.paramiko, "SSHClient", FakeSSHClient)
    return FakeSSHClient


@pytest.fixture
def settings(tmp_path):
    key = tmp_path / "id_ed25519"
    key.write_text("key")
    known_hosts = tmp_path / "known_hosts"
    known_hosts.write_text("store ssh-ed25519 AAAA")
    return SftpSettings(
        host="192.0.2.10", user="worker1", key_path=key, known_hosts=known_hosts
    )


def test_connect_checks_the_host_key_and_uses_only_the_key_file(ssh, settings):
    with MediaStore.connect(settings) as media_store:
        assert media_store.root == "."

    client = ssh.instances[0]
    assert client.host_keys_file == str(settings.known_hosts)
    assert isinstance(client.policy, TrustOnFirstUse)
    assert client.policy.known_hosts == settings.known_hosts
    assert client.connect_kwargs["hostname"] == "192.0.2.10"
    assert client.connect_kwargs["username"] == "worker1"
    assert client.connect_kwargs["key_filename"] == str(settings.key_path)
    assert client.connect_kwargs["allow_agent"] is False
    assert client.connect_kwargs["look_for_keys"] is False
    assert client.closed


def test_changed_host_key_stops_the_connection(ssh, settings):
    class Key:
        def get_base64(self):
            return "AAAA"

    ssh.error = paramiko.BadHostKeyException("192.0.2.10", Key(), Key())
    with pytest.raises(StoreError, match="does not match"):
        MediaStore.connect(settings)
    assert ssh.instances[0].closed


def test_unknown_host_or_refused_key_is_a_store_error(ssh, settings):
    ssh.error = paramiko.SSHException("Server '192.0.2.10' not found in known_hosts")
    with pytest.raises(StoreError, match="not found in known_hosts"):
        MediaStore.connect(settings)


def test_key_with_passphrase_is_explained(ssh, settings):
    ssh.error = paramiko.PasswordRequiredException("private key file is encrypted")
    with pytest.raises(StoreError, match="passphrase"):
        MediaStore.connect(settings)


def test_unreachable_host_is_a_store_error(ssh, settings):
    ssh.error = TimeoutError("timed out")
    with pytest.raises(StoreError, match="Could not reach"):
        MediaStore.connect(settings)


def test_first_connection_needs_no_known_hosts_file(ssh, settings, tmp_path):
    first = SftpSettings(
        host="h", user="u", key_path=settings.key_path, known_hosts=tmp_path / "new"
    )
    MediaStore.connect(first).close()
    assert ssh.instances[0].host_keys_file is None


def test_missing_key_is_reported_before_connecting(ssh, settings, tmp_path):
    missing = SftpSettings(
        host="h", user="u", key_path=tmp_path / "nope", known_hosts=tmp_path / "kh"
    )
    with pytest.raises(StoreError, match="SFTP key not found"):
        MediaStore.connect(missing)
    assert ssh.instances == []


class FakeAgentKey:
    def __init__(self, data):
        self.data = data

    def get_base64(self):
        return self.data


class FakeAgent:
    keys: tuple = ()
    closed = False

    def get_keys(self):
        return self.keys

    def close(self):
        FakeAgent.closed = True


@pytest.fixture
def agent(monkeypatch, settings):
    settings.key_path.with_name("id_ed25519.pub").write_text(
        "ssh-ed25519 AAAAworker nico@laptop\n"
    )
    FakeAgent.keys = (FakeAgentKey("AAAAother"), FakeAgentKey("AAAAworker"))
    FakeAgent.closed = False
    monkeypatch.setattr(store.paramiko, "Agent", FakeAgent)
    monkeypatch.setenv("SSH_AUTH_SOCK", "agent.sock")
    return FakeAgent


def with_agent(settings):
    return SftpSettings(
        host=settings.host,
        user=settings.user,
        key_path=settings.key_path,
        known_hosts=settings.known_hosts,
        use_agent=True,
    )


def test_agent_signs_in_with_the_configured_key_only(ssh, settings, agent):
    MediaStore.connect(with_agent(settings)).close()

    kwargs = ssh.instances[0].connect_kwargs
    assert kwargs["pkey"].get_base64() == "AAAAworker"
    assert "key_filename" not in kwargs
    assert kwargs["allow_agent"] is False
    assert kwargs["look_for_keys"] is False
    assert agent.closed


def test_agent_without_the_key_is_explained(ssh, settings, agent):
    agent.keys = (FakeAgentKey("AAAAother"),)

    with pytest.raises(StoreError, match="ssh-add"):
        MediaStore.connect(with_agent(settings))
    assert ssh.instances == []
    assert agent.closed


def test_missing_agent_is_explained(ssh, settings, agent, monkeypatch):
    agent.keys = ()
    monkeypatch.delenv("SSH_AUTH_SOCK")

    with pytest.raises(StoreError, match="no ssh agent is running"):
        MediaStore.connect(with_agent(settings))


def test_agent_needs_the_public_key_file(ssh, settings, agent):
    settings.key_path.with_name("id_ed25519.pub").unlink()

    with pytest.raises(StoreError, match="Public key not found"):
        MediaStore.connect(with_agent(settings))


def test_agent_is_closed_when_the_login_fails(ssh, settings, agent):
    ssh.error = paramiko.SSHException("Authentication failed.")

    with pytest.raises(StoreError, match="Authentication failed"):
        MediaStore.connect(with_agent(settings))
    assert agent.closed


# --- Trust on first use ---


@pytest.fixture(scope="module")
def host_key():
    return paramiko.RSAKey.generate(1024)


def test_first_use_saves_the_key(tmp_path, host_key, caplog):
    known_hosts = tmp_path / "ssh" / "known_hosts"
    client = FakeSSHClient()

    TrustOnFirstUse(known_hosts).missing_host_key(client, "192.0.2.10", host_key)

    saved = paramiko.HostKeys(str(known_hosts))
    assert saved.check("192.0.2.10", host_key)
    assert client.added_keys.check("192.0.2.10", host_key)
    assert fingerprint(host_key) in caplog.text


def test_saved_key_is_checked_on_later_connections(tmp_path, host_key):
    known_hosts = tmp_path / "known_hosts"
    TrustOnFirstUse(known_hosts).missing_host_key(
        FakeSSHClient(), "[192.0.2.10]:2222", host_key
    )

    # What paramiko does on the next connection: it loads the file and
    # compares; a different key leads to BadHostKeyException.
    client = paramiko.SSHClient()
    client.load_system_host_keys(str(known_hosts))
    keys = client.get_host_keys()
    system_keys = client._system_host_keys
    assert keys.lookup("[192.0.2.10]:2222") is None
    assert system_keys.check("[192.0.2.10]:2222", host_key)
    assert not system_keys.check("[192.0.2.10]:2222", paramiko.RSAKey.generate(1024))


def test_other_hosts_keep_their_lines(tmp_path, host_key):
    known_hosts = tmp_path / "known_hosts"
    known_hosts.write_text("# from the admin\n")
    TrustOnFirstUse(known_hosts).missing_host_key(FakeSSHClient(), "store", host_key)
    assert known_hosts.read_text().startswith("# from the admin\n")


def test_fingerprint_matches_openssh(host_key):
    digest = hashlib.sha256(host_key.asbytes()).digest()
    expected = "SHA256:" + base64.b64encode(digest).decode().rstrip("=")
    assert fingerprint(host_key) == expected


# --- Settings and command ---


SFTP_ENV = ("SFTP_HOST", "SFTP_PORT", "SFTP_USER", "SFTP_KEY_PATH")


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)  # no .env file from the project
    for name in (
        *SFTP_ENV,
        "SFTP_KNOWN_HOSTS",
        "SFTP_ROOT",
        "SFTP_USE_AGENT",
        "DDCS_SCRAPER_ID",
    ):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_settings_from_env(env):
    env.setenv("SFTP_HOST", "192.0.2.10")
    env.setenv("SFTP_USER", "worker1")

    settings = sftp_settings_from_env()

    assert settings.host == "192.0.2.10"
    assert settings.port == 22
    assert settings.key_path == DEFAULT_KEY_PATH == Path.home() / ".ssh/id_ed25519"
    assert (
        settings.known_hosts == DEFAULT_KNOWN_HOSTS == Path.home() / ".ssh/known_hosts"
    )
    assert settings.root == "."

    assert settings.use_agent is False

    env.setenv("SFTP_USE_AGENT", "true")
    assert sftp_settings_from_env().use_agent is True

    env.setenv("SFTP_KEY_PATH", "~/.ssh/worker_key")
    env.setenv("SFTP_KNOWN_HOSTS", "/etc/ddcs/known_hosts")
    settings = sftp_settings_from_env()
    assert settings.key_path == Path("~/.ssh/worker_key").expanduser()
    assert settings.known_hosts == Path("/etc/ddcs/known_hosts")


def test_settings_name_what_is_missing(env):
    env.setenv("SFTP_HOST", "192.0.2.10")
    with pytest.raises(ConfigError, match="ddcs-store: SFTP_USER\\."):
        sftp_settings_from_env()


def test_check_store_command(env, ssh, settings, capsys):
    env.setenv("SFTP_HOST", settings.host)
    env.setenv("SFTP_USER", settings.user)
    env.setenv("SFTP_KEY_PATH", str(settings.key_path))
    env.setenv("SFTP_KNOWN_HOSTS", str(settings.known_hosts))
    env.setenv("DDCS_SCRAPER_ID", "worker-1")
    stored = StoredFile(".ddcs-scraper-check/worker-1.txt", 10, "abc")
    env.setattr(MediaStore, "check", lambda self, name: stored)

    assert cli.main(["check-store"]) == 0
    assert "ddcs-store works" in capsys.readouterr().out


def test_check_store_command_reports_problems(env, capsys):
    assert cli.main(["check-store"]) == cli.EXIT_API_ERROR
    assert "SFTP_HOST" in capsys.readouterr().err


MEDIA_ENV = (
    "DDCS_MEDIA_CLAIM_LIMIT",
    "MEDIA_COMPRESS_WORKERS",
    "FFMPEG_THREADS",
    "MEDIA_TMP_DIR",
    "MEDIA_MAX_DOWNLOAD_MB",
    "MEDIA_SOURCE",
)


def test_media_settings_from_env(env, tmp_path):
    for name in MEDIA_ENV:
        env.delenv(name, raising=False)
    assert MediaSettings.from_env() == MediaSettings()

    env.setenv("MEDIA_TMP_DIR", str(tmp_path / "media"))
    env.setenv("MEDIA_MAX_DOWNLOAD_MB", "50")
    env.setenv("MEDIA_SOURCE", "Watermarked")
    settings = MediaSettings.from_env()
    assert settings.tmp_dir == tmp_path / "media"
    assert settings.tmp_dir.is_dir()
    assert settings.max_download_bytes == 50_000_000
    assert settings.watermark

    env.setenv("MEDIA_SOURCE", "original")
    with pytest.raises(ConfigError, match="MEDIA_SOURCE"):
        MediaSettings.from_env()


@pytest.mark.parametrize(
    "argv",
    [["media", "--once"], ["--once", "media"], ["media", "--max-videos", "3"]],
)
def test_media_command_takes_the_run_options(env, argv):
    env.setenv("DDCS_API_URL", "https://ddcs.test")
    env.setenv("DDCS_API_TOKEN", "secret")
    calls = []
    env.setattr(
        cli,
        "run_media",
        lambda settings, api, stop, **options: calls.append(options) or 0,
    )

    assert cli.main(argv) == 0
    assert calls == [
        {"once": "--once" in argv, "max_videos": 3 if "3" in argv else None}
    ]


def test_media_command_stops_without_store_settings(env, monkeypatch):
    env.setenv("DDCS_API_URL", "https://ddcs.test")
    env.setenv("DDCS_API_TOKEN", "secret")

    assert cli.main(["media", "--once"]) == cli.EXIT_API_ERROR


def test_stats_file_setting(env, tmp_path):
    env.setenv("DDCS_API_URL", "https://ddcs.test")
    env.setenv("DDCS_API_TOKEN", "secret")
    env.delenv("STATS_FILE", raising=False)
    assert Settings.from_env().stats_file is None

    env.setenv("STATS_FILE", str(tmp_path / "logs" / "rounds.jsonl"))
    assert Settings.from_env().stats_file == tmp_path / "logs" / "rounds.jsonl"
    assert (tmp_path / "logs").is_dir()
