"""Transport boundaries, local policy, HTTP compatibility and process ownership."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import errno
import hashlib
from pathlib import Path
import signal
import subprocess
import sys
import time
from types import SimpleNamespace
from urllib.parse import quote

import pytest
import requests
import yaml

from hallmark import Repo
from hallmark.remote.plan import DownloadItem, DownloadPlan
from hallmark.remote.download import execute_download_plan
from hallmark.repo.objects import Objects
from conftest import download_selection
from hallmark.remote.discovery import discover_remote_files
from hallmark.repo.config import normalize_remotes
from hallmark.transport import OperationContext, RemoteSpec
from hallmark.transport.auth import resolve_ssh_settings
from hallmark.transport.base import (
    CapabilityError,
    DownloadError,
    RemoteConfigurationError,
    TransferCancelled,
    validate_remote_path,
)
from hallmark.transport.ssh import SshBackend, quote_sftp_path


@pytest.fixture(autouse=True)
def isolated_auth(monkeypatch, tmp_path):
    """Isolate local authentication settings from the user environment."""
    monkeypatch.delenv("HALLMARK_AUTH_FILE", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))


@pytest.mark.parametrize("scheme", ["ssh", "sftp"])
@pytest.mark.parametrize(
    "name",
    [
        "has space#tag.h5",
        "a?b%+ü.h5",
        "quotes'\"[]*.h5",
        "-weird.fits",
        "literal%20.h5",
        " leading ",
    ],
)
def test_literal_url_round_trip(scheme, name):
    remote = RemoteSpec.from_url(f"{scheme}://user@campus:2222/srv/a%20b/")
    url = remote.file_url(name)
    assert RemoteSpec.from_url(url).root == "/srv/a b/" + name
    assert remote.file_path(name) == "/srv/a b/" + name
    assert quote(name, safe="/") in url


@pytest.mark.parametrize(
    "url",
    [
        "campus:/data",
        "file:///etc/passwd",
        "ssh:///data",
        "ssh://-o/data",
        "ssh://u:secret@campus/data",
        "ssh://campus/data?secret",
        "ssh://campus/data#x",
        "ssh://campus/../data",
        "ssh://campus/%2e%2e/data",
        "ssh://campus",
        "ssh://campus:0/data",
        "ssh://campus:65536/data",
        "ssh://campus:/data",
        "ssh://campus/%0adata",
        "ssh://campus/d\nata",
        "\tssh://campus/data",
        "ssh://u%24%28id%29@campus/data",
        "ssh://campus$(id)/data",
        "ssh://[::1/data",
        "ssh://campus/%xx",
        "ssh://campus/%ff",
        "ssh://campus//data",
        "ssh://campus/data\\file",
    ],
)
def test_bad_remote_fails_without_echoing_secrets(url):
    with pytest.raises(RemoteConfigurationError) as error:
        RemoteSpec.from_url(url)
    assert "secret" not in str(error.value)


@pytest.mark.parametrize("host", ["campus_alias", "a.b-c", "[::1]", "[2001:db8::1]"])
def test_hosts_and_aliases(host):
    assert RemoteSpec.from_url(f"ssh://{host}/").host == host.strip("[]")


@pytest.mark.parametrize("path", ["bad\nget /secret /tmp/leak", "a\tb", "a\rb", "a\0b"])
def test_controls_rejected_at_all_path_boundaries(path, tmp_path):
    with pytest.raises(RemoteConfigurationError):
        validate_remote_path(path)
    with pytest.raises(RemoteConfigurationError):
        quote_sftp_path("/" + path)
    with pytest.raises(RemoteConfigurationError):
        RemoteSpec.from_url("ssh://campus/" + path)


def write_auth(monkeypatch, tmp_path, profiles, defaults=None):
    """Write a local authentication file for a transport test."""
    path = tmp_path / "auth.yml"
    path.write_text(
        yaml.safe_dump({"version": 1, "profiles": profiles, "defaults": defaults or {}})
    )
    monkeypatch.setenv("HALLMARK_AUTH_FILE", str(path))
    return path


def test_profile_precedence_binding_and_isolation(monkeypatch, tmp_path):
    write_auth(
        monkeypatch,
        tmp_path,
        {
            "one": {
                "hosts": ["campus"],
                "user": "alice",
                "port": 2200,
                "identity_file": "~/key-one",
            },
            "two": {
                "hosts": ["campus"],
                "user": "bob",
                "port": 2201,
                "identity_file": "~/key-two",
            },
        },
        {"transfer_timeout": 77},
    )
    first = resolve_ssh_settings(
        RemoteSpec.from_url("ssh://carol@campus:2222/data", "one")
    )
    second = resolve_ssh_settings(RemoteSpec.from_url("sftp://campus/data", "two"))
    assert (first.user, first.port, first.transfer_timeout) == ("carol", 2222, 77)
    assert (second.user, second.port) == ("bob", 2201)
    assert first.identity_file != second.identity_file
    with pytest.raises(RemoteConfigurationError, match="not bound"):
        resolve_ssh_settings(RemoteSpec.from_url("ssh://other/data", "one"))
    with pytest.raises(RemoteConfigurationError, match="Unresolved"):
        resolve_ssh_settings(RemoteSpec.from_url("ssh://campus/data", "missing"))


@pytest.mark.parametrize(
    "profile",
    [
        {"hosts": ["campus"], "password": "secret"},
        {"hosts": ["campus"], "ssh_options": {"ProxyCommand": "anything"}},
        {"hosts": ["campus"], "port": True},
        {"hosts": ["campus"], "host_key_policy": "no"},
        {"hosts": ["campus"], "identity_file": "%d/key"},
        {"hosts": []},
        {"hosts": ["$(id)"]},
    ],
)
def test_invalid_profiles_fail_preflight(monkeypatch, tmp_path, profile):
    write_auth(monkeypatch, tmp_path, {"campus": profile})
    with pytest.raises(RemoteConfigurationError):
        OperationContext(RemoteSpec.from_url("ssh://campus/data", "campus"))


def test_profile_tunes_keepalives_compression_and_sessions(monkeypatch, tmp_path):
    write_auth(
        monkeypatch,
        tmp_path,
        {"hpc": {"hosts": ["campus"], "server_alive_interval": 60,
                 "server_alive_count_max": 5, "compression": True,
                 "max_sessions": 10}},
        {"server_alive_interval": 30},
    )
    with OperationContext(RemoteSpec.from_url("ssh://campus/data", "hpc")) as context:
        options = context.transport._ssh_options()
        assert context.settings.max_sessions == 10
    assert "ServerAliveInterval=60" in options
    assert "ServerAliveCountMax=5" in options
    assert "Compression=yes" in options
    with OperationContext(RemoteSpec.from_url("ssh://other/data")) as context:
        options = context.transport._ssh_options()
    # Global defaults apply without a profile; unset compression defers to SSH config.
    assert "ServerAliveInterval=30" in options
    assert "ServerAliveCountMax=2" in options
    assert not any(option.startswith("Compression=") for option in options)


@pytest.mark.parametrize("profile", [
    {"hosts": ["campus"], "max_sessions": 11},
    {"hosts": ["campus"], "server_alive_interval": 0},
    {"hosts": ["campus"], "server_alive_count_max": "2"},
    {"hosts": ["campus"], "compression": "yes"},
])
def test_invalid_ssh_tuning_fails_preflight(monkeypatch, tmp_path, profile):
    write_auth(monkeypatch, tmp_path, {"campus": profile})
    with pytest.raises(RemoteConfigurationError):
        OperationContext(RemoteSpec.from_url("ssh://campus/data", "campus"))


def test_profile_xdg_and_removal(monkeypatch, tmp_path):
    folder = tmp_path / "config" / "hallmark"
    folder.mkdir(parents=True)
    (folder / "auth.yml").write_text(
        "version: 1\nprofiles:\n  lab:\n    hosts: [campus]\n    user: alice\n"
    )
    assert (
        resolve_ssh_settings(RemoteSpec.from_url("ssh://campus/data", "lab")).user
        == "alice"
    )
    repo = Repo.init(tmp_path / "repo")
    repo.set_config(remote_url="ssh://campus/data", remote_auth="lab")
    assert repo.state.config["remote"]["auth"] == "lab"
    repo.set_config(remote_auth="")
    assert "auth" not in Repo(repo.worktree).state.config["remote"]
    before = repo.state.config.copy()
    with pytest.raises(ValueError):
        repo.set_config(remote_auth="invalid.name", fmt="changed-{x}")
    assert repo.state.config == before


@pytest.mark.parametrize(
    "entry",
    [
        {"url": "ssh://campus/data", "token": "secret"},
        {"url": "ssh://campus/data", "auth": 3},
    ],
)
def test_remote_schema(entry):
    with pytest.raises(ValueError):
        normalize_remotes(entry)


def test_netrc_is_preserved(monkeypatch, tmp_path):
    netrc = tmp_path / "netrc"
    netrc.write_text("machine example.test login scientist password test-value\n")
    monkeypatch.setenv("NETRC", str(netrc))
    with OperationContext(RemoteSpec.from_url("https://example.test/data")) as context:
        prepared = context.session().prepare_request(
            requests.Request("GET", "https://example.test/data/file")
        )
        assert prepared.headers["Authorization"].startswith("Basic ")
        assert context.session() is context.session()


def test_http_error_redacts_exception_and_cause(monkeypatch, tmp_path):
    def fail(*args, **kwargs):
        raise requests.ConnectionError("https://user:secret@example.test/?token=secret")

    monkeypatch.setattr(requests.Session, "get", fail)
    repo = SimpleNamespace(objects=Objects(tmp_path / ".hm"))
    # A URL carrying credentials is refused before any request, without echoing it.
    plan = DownloadPlan([DownloadItem("file")], "https://user:secret@example.test/data/",
                        tmp_path)
    with pytest.raises(RemoteConfigurationError, match="credentials") as error:
        execute_download_plan(repo, plan, approved=True)
    assert "secret" not in str(error.value)
    # A request that fails reports neither the URL nor the exception's text.
    plan = DownloadPlan([DownloadItem("file")], "https://example.test/data/", tmp_path)
    result = execute_download_plan(repo, plan, approved=True)
    assert result["failed"] == 1
    assert "secret" not in "".join(result["errors"])


@pytest.mark.parametrize("location", [
    "https://other.test/data/", "https://example.test/outside/",
    "http://example.test/data/", "/data/%2e%2e/outside/",
    "https://new:secret@example.test/data/", "https://example.test:444/data/",
])
def test_metadata_redirect_never_requests_outside_root(monkeypatch, location):
    calls = []
    closed = []
    with OperationContext(RemoteSpec.from_url("https://example.test/data/")) as context:
        response = requests.Response()
        response.status_code = 302
        response.headers["Location"] = location
        response.close = lambda: closed.append(True)

        def get(url, **kwargs):
            calls.append(url)
            assert kwargs["allow_redirects"] is False
            return response

        monkeypatch.setattr(context.session(), "get", get)
        with pytest.raises(DownloadError, match="source root"):
            context.read_text("")
    assert calls == ["https://example.test/data/"]
    assert closed == [True]


def test_metadata_redirect_within_root_and_default_port_is_supported(monkeypatch):
    calls = []
    with OperationContext(RemoteSpec.from_url("https://example.test/data/")) as context:
        first = requests.Response()
        first.status_code = 301
        first.headers["Location"] = "https://example.test:443/data/listing/"
        first.close = lambda: None
        second = requests.Response()
        second.status_code = 200
        second.encoding = "utf-8"
        second._content = b"<h1>Index of data</h1>"
        second._content_consumed = True

        def get(url, **kwargs):
            calls.append(url)
            assert kwargs["allow_redirects"] is False
            return first if len(calls) == 1 else second

        monkeypatch.setattr(context.session(), "get", get)
        assert context.read_text("") == "<h1>Index of data</h1>"
        assert context.transport.text_urls[""] == (
            "https://example.test:443/data/listing/")
    assert calls == ["https://example.test/data/",
                     "https://example.test:443/data/listing/"]


def test_metadata_redirect_loop_is_bounded(monkeypatch):
    calls = []
    with OperationContext(RemoteSpec.from_url("https://example.test/data/")) as context:
        response = requests.Response()
        response.status_code = 307
        response.headers["Location"] = "/data/"
        response.close = lambda: None

        def get(url, **kwargs):
            calls.append(url)
            return response

        monkeypatch.setattr(context.session(), "get", get)
        with pytest.raises(DownloadError, match="redirect limit"):
            context.read_text("")
    assert len(calls) == 11


def test_symlink_swap_after_planning(monkeypatch, tmp_path):
    repo = Repo.init(tmp_path / "repo")
    repo.set_config(remote_url="https://example.test/")
    folder = repo.worktree / "sub"
    folder.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    def swap(self):
        folder.rmdir()
        folder.symlink_to(outside, target_is_directory=True)

    monkeypatch.setattr("hallmark.transport.http.HttpBackend.prepare", swap)
    result = download_selection(repo, repo.worktree, [(Path('sub/data'), None)])
    assert result["failed"] == 1
    assert list(outside.iterdir()) == []


@pytest.mark.ssh_client
@pytest.mark.parametrize(
    "name",
    ["a b#?%+ü.h5", "quotes'\"[x]*?.h5", "-leading.h5", " tail  ", "literal%20.h5"],
)
def test_real_sftp_parser_without_network(tmp_path, name):
    import shutil

    server = next(
        (
            p
            for p in ["/usr/lib/openssh/sftp-server", "/usr/libexec/sftp-server"]
            if Path(p).exists()
        ),
        None,
    )
    if not server or not shutil.which("sftp"):
        pytest.skip("OpenSSH client and local SFTP server binary required")
    source = tmp_path / name
    source.write_text(name)
    output = tmp_path / ("output-" + name)
    # A glob collision must never produce two matches or replace another file.
    (tmp_path / "a b#X%+ü.h5").write_text("decoy")
    batch = f"get {quote_sftp_path(source)} {quote_sftp_path(output)}\n"
    result = subprocess.run(
        ["sftp", "-D", server, "-b", "-"],
        input=batch.encode(),
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert output.read_bytes() == source.read_bytes()


@pytest.fixture
def fake_process(tmp_path):
    """Create a local command for testing SSH process failures."""
    script = tmp_path / "fake.py"
    script.write_text("""import os, signal, subprocess, sys, time
mode = sys.argv[1]
if mode == "fail":
    os.write(2, b"secret-invalid-utf8-\\xff")
    sys.exit(1)
elif mode == "flood":
    os.write(2, b"x" * 100000)
elif mode == "partial":
    open(sys.argv[2], "wb").write(b"partial")
    sys.exit(1)
elif mode == "sleep":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    open(sys.argv[2], "w").write(str(os.getpid()) + " " + str(child.pid))
    time.sleep(60)
else:
    raise RuntimeError("Unexpected fake request")
""")
    return [sys.executable, str(script)]


@pytest.mark.parametrize(
    "mode, message", [("fail", "SSH operation failed"), ("flood", "size limit")]
)
def test_bounded_process_errors(fake_process, mode, message):
    with OperationContext(RemoteSpec.from_url("ssh://unused/data")) as context:
        transport = context.transport
        with pytest.raises(DownloadError, match=message) as error:
            transport._run_ssh_command(fake_process + [mode], timeout=5)
        assert "secret" not in str(error.value)
        assert not transport._processes


def test_process_start_failure():
    with OperationContext(RemoteSpec.from_url("ssh://unused/data")) as context:
        with pytest.raises(DownloadError, match="Unable to start"):
            context.transport._run_ssh_command(
                ["/nonexistent/hallmark-test"], timeout=1
            )


@pytest.mark.parametrize("reaping_in_progress", [False, True])
def test_cleanup_exited_process_group_permission_error(
    monkeypatch, reaping_in_progress
):
    with OperationContext(RemoteSpec.from_url("ssh://unused/data")) as context:
        transport = context.transport
        process = transport._start_process([sys.executable, "-c", "pass"])
        process.wait(timeout=5)
        signals = []

        def zombie_group(pid, signum):
            assert pid == process.pid
            signals.append(signum)
            raise PermissionError(errno.EPERM, "Operation not permitted")

        with monkeypatch.context() as patch:
            patch.setattr("hallmark.transport.ssh.os.killpg", zombie_group)
            if reaping_in_progress:
                # Popen.poll() cannot acquire its wait lock while another
                # thread reaps the child and can temporarily report None.
                patch.setattr(process, "poll", lambda: None)
            transport._stop_process(process)
        # Exited leaders may still have proxy children: attempt both signals.
        assert signals == [signal.SIGTERM, signal.SIGKILL]
        assert process.returncode == 0
        assert not transport._processes


def test_cleanup_live_process_permission_error_is_not_suppressed(monkeypatch):
    with OperationContext(RemoteSpec.from_url("ssh://unused/data")) as context:
        transport = context.transport
        process = transport._start_process(
            [sys.executable, "-c", "import time; time.sleep(60)"]
        )

        def denied(pid, signum):
            raise PermissionError(errno.EPERM, "Operation not permitted")

        with monkeypatch.context() as patch:
            patch.setattr("hallmark.transport.ssh.os.killpg", denied)
            with pytest.raises(PermissionError):
                transport._stop_process(process)
            assert process.poll() is None
            assert process in transport._processes
        # Restore real signals before the context closes and reaps this child.
    assert process.poll() is not None
    assert not transport._processes


def test_cancel_active_process_group(fake_process, tmp_path):
    pids = tmp_path / "pids"
    with OperationContext(RemoteSpec.from_url("ssh://unused/data")) as context:
        context.settings = replace(context.settings, shutdown_timeout=1)
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(
                context.transport._run_ssh_command,
                fake_process + ["sleep", str(pids)],
                timeout=30,
            )
            deadline = time.monotonic() + 5
            while not pids.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert pids.exists()
            started = time.monotonic()
            context.cancel()
            with pytest.raises(TransferCancelled):
                future.result(timeout=5)
            assert time.monotonic() - started < 4
        assert not context.transport._processes
        for pid in map(int, pids.read_text().split()):
            proc = Path(f"/proc/{pid}/stat")
            assert not proc.exists() or proc.read_text().split()[2] == "Z"


def test_partial_failure_preserves_destination(monkeypatch, fake_process, tmp_path):
    repo = Repo.init(tmp_path / "repo")
    repo.set_config(remote_url="ssh://unused/data")
    destination = repo.worktree / "data.bin"
    monkeypatch.setattr(SshBackend, "prepare", lambda self: None)

    def fetch(self, path, destination, **kwargs):
        (repo.worktree / "data.bin").write_bytes(b"original")
        self._run_ssh_command(fake_process + ["partial", str(destination)], timeout=5)

    monkeypatch.setattr(SshBackend, "fetch", fetch)
    result = download_selection(repo, repo.worktree, [(Path('data.bin'), None)])
    assert result["failed"] == 1
    assert destination.read_bytes() == b"original"
    assert not list(Path(repo.worktree).glob("*.part"))


def test_checksum_failure_is_atomic(monkeypatch, tmp_path):
    repo = Repo.init(tmp_path / "repo")
    repo.set_config(remote_url="ssh://unused/data")
    destination = repo.worktree / "data.bin"
    monkeypatch.setattr(SshBackend, "prepare", lambda self: None)
    def fetch(self, path, dest, **kwargs):
        destination.write_bytes(b"original")
        dest.write_bytes(b"wrong")

    monkeypatch.setattr(SshBackend, "fetch", fetch)
    result = download_selection(
        repo,
        repo.worktree,
        [(Path('data.bin'), ('sha256', hashlib.sha256(b'right').hexdigest()))])
    assert result["failed"] == 1
    assert destination.read_bytes() == b"original"
    assert not list(Path(repo.worktree).glob("*.part"))


def test_cancel_before_publish(monkeypatch, tmp_path):
    repo = Repo.init(tmp_path / "repo")
    repo.set_config(remote_url="ssh://unused/data")
    destination = repo.worktree / "item"
    monkeypatch.setattr(SshBackend, "prepare", lambda self: None)

    def fetch(self, path, dest, **kwargs):
        destination.write_bytes(b"original")
        dest.write_bytes(b"complete")
        self.context.cancel()

    monkeypatch.setattr(SshBackend, "fetch", fetch)
    result = download_selection(repo, repo.worktree, [(Path('item'), None)])
    assert result["failed"] == 1
    assert destination.read_bytes() == b"original"
    assert not list(Path(repo.worktree).glob("*.part"))


def test_keyboard_interrupt_stops_owned_workers(monkeypatch, tmp_path, fake_process):
    repo = Repo.init(tmp_path / "repo")
    repo.set_config(remote_url="ssh://unused/data")
    transports = []
    ready = tmp_path / "pids"
    monkeypatch.setattr(SshBackend, "prepare", lambda self: None)

    def fetch(self, path, destination, **kwargs):
        transports.append(self)
        destination.write_bytes(b"partial")
        self._run_ssh_command(fake_process + ["sleep", str(ready)], timeout=30)

    def interrupt(*args, **kwargs):
        deadline = time.monotonic() + 5
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists()
        raise KeyboardInterrupt

    monkeypatch.setattr(SshBackend, "fetch", fetch)
    monkeypatch.setattr("hallmark.remote.download.wait", interrupt)
    with pytest.raises(KeyboardInterrupt):
        download_selection(repo, repo.worktree, [(Path('item'), None)], max_workers=1)
    assert not (repo.worktree / "item").exists()
    assert not list(Path(repo.worktree).glob("*.part"))
    assert all(not transport._processes for transport in transports)


def test_cli_dry_run_does_not_resolve_auth_or_start_clients(monkeypatch, tmp_path):
    from click.testing import CliRunner
    from hallmark.cli import hallmark

    repo = Repo.init(tmp_path / "repo")
    repo.set_config(remote_url="ssh://campus/data", remote_auth="missing")
    (repo.worktree / "item.dat").write_bytes(b"science")
    repo.add("{name}.dat")
    (repo.worktree / "item.dat").unlink()
    monkeypatch.chdir(repo.worktree)

    def fail(*args, **kwargs):
        raise AssertionError("Dry-run must not create an operation context")

    monkeypatch.setattr("hallmark.remote.download.OperationContext", fail)
    result = CliRunner().invoke(hallmark, ["download", "item.dat", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "item.dat" in result.output


def test_cli_profile_roundtrip(monkeypatch, tmp_path):
    from click.testing import CliRunner
    from hallmark.cli import hallmark

    repo = Repo.init(tmp_path / "repo")
    monkeypatch.chdir(repo.worktree)
    runner = CliRunner()
    result = runner.invoke(
        hallmark,
        ["set-config", "--remote-url", "ssh://campus/data", "--remote-auth", "lab"],
    )
    assert result.exit_code == 0, result.output
    assert Repo(repo.worktree).state.config["remote"]["auth"] == "lab"
    result = runner.invoke(hallmark, ["set-config", "--remote-auth", ""])
    assert result.exit_code == 0, result.output
    assert "auth" not in Repo(repo.worktree).state.config["remote"]


def test_http_manifest_auth_failure_is_not_optional(monkeypatch):
    from mock_server import MockServer

    server = MockServer("https://example.test/data/")
    server.add_directory("", [("data-object", "export.fits"),
                              ("data-object", "export.sha256sums")])
    get = server.get

    def unauthorized(url, **kwargs):
        if url.endswith("sha256sums"):
            response = requests.Response()
            response.status_code = 401
            raise requests.HTTPError("credentials-must-not-leak", response=response)
        return get(url, **kwargs)

    server.get = unauthorized
    monkeypatch.setattr(requests, "Session", lambda: server)
    with pytest.raises(DownloadError, match="HTTP 401"):
        with OperationContext(RemoteSpec.from_url(server.base_url)) as context:
            discover_remote_files(context)


@pytest.mark.parametrize(
    "url",
    [
        "ssh://[fe80::1%25eth0]/data",
        "ssh://[fe80::1%25$(id)]/data",
        "ssh://campus/bad\udcff",
    ],
)
def test_reject_scoped_ipv6_and_invalid_unicode(url):
    with pytest.raises(RemoteConfigurationError):
        RemoteSpec.from_url(url)


@pytest.mark.parametrize("banner", [b"OpenSSH_7.9p1", b"Dropbear 2022.83"])
def test_minimum_openssh_is_checked_before_connection(monkeypatch, banner):
    with OperationContext(RemoteSpec.from_url("ssh://unused/data")) as context:
        monkeypatch.setattr("hallmark.transport.ssh.shutil.which", lambda name: name)
        monkeypatch.setattr(
            context.transport, "_run_ssh_command", lambda *a, **kw: banner
        )
        with pytest.raises(CapabilityError, match="8.0"):
            context.transport.prepare()
        assert context.transport._master is None
        assert context.transport._socket_dir is None


@pytest.mark.parametrize("banner, version, forks", [
    (b"OpenSSH_8.0p1, OpenSSL 1.1.1k  FIPS 25 Mar 2021", (8, 0), False),
    (b"OpenSSH_8.7p1, OpenSSL 3.0.7 1 Nov 2022", (8, 7), True),
    (b"OpenSSH_9.6p1 Ubuntu-3ubuntu13.19, OpenSSL 3.0.13", (9, 6), True),
])
def test_ssh_options_follow_the_client_version(monkeypatch, banner, version, forks):
    from hallmark.transport.ssh import parse_openssh_version

    assert parse_openssh_version(banner) == version
    with OperationContext(RemoteSpec.from_url("ssh://unused/data")) as context:
        monkeypatch.setattr("hallmark.transport.ssh.shutil.which", lambda name: name)
        monkeypatch.setattr(
            context.transport, "_run_ssh_command", lambda *a, **kw: banner)

        def stop(*args, **kwargs):
            raise DownloadError("stop before connecting")

        monkeypatch.setattr(context.transport, "_start_process", stop)
        with pytest.raises(DownloadError, match="stop before connecting"):
            context.transport.prepare()
        assert context.transport._version == version
        options = context.transport._ssh_options()
        # Clients before 8.7 exit on this unknown option.
        assert ("ForkAfterAuthentication=no" in options) is forks
        assert "BatchMode=yes" in options
        assert "RemoteCommand=none" in options


def test_short_socket_ignores_long_tempdir(monkeypatch, tmp_path):
    # Long macOS TMPDIR/worktree paths can exceed AF_UNIX limits.
    monkeypatch.setenv("TMPDIR", str(tmp_path / ("long" * 35)))
    with OperationContext(RemoteSpec.from_url("ssh://unused/data")) as context:
        monkeypatch.setattr(
            context.transport, "_run_ssh_command", lambda *a, **kw: b"OpenSSH_9.6p1"
        )
        monkeypatch.setattr("hallmark.transport.ssh.shutil.which", lambda name: name)

        def fail_start(*args, **kwargs):
            assert len(context.transport._socket.encode()) <= 100
            assert context.transport._socket.startswith("/tmp/hm-")
            raise DownloadError("deliberate startup failure")

        monkeypatch.setattr(context.transport, "_start_process", fail_start)
        with pytest.raises(DownloadError, match="deliberate"):
            context.transport.prepare()
        assert context.transport._socket_dir is None


def test_discovered_manifest_preserves_names_and_rejects_escaped_names():
    from types import SimpleNamespace
    from hallmark.remote.discovery import _attach_published_checksums
    from hallmark.transport.base import RemoteEntry

    name = " leading%20 name  "
    text = "a" * 64 + "  " + name + "\n"

    def read_text(path, **_):
        return text

    entries = {name: RemoteEntry(name), "sha256sums": RemoteEntry("sha256sums")}
    context = SimpleNamespace(read_text=read_text)
    _attach_published_checksums(context, entries)
    assert entries[name].checksum == "a" * 64
    text = "\\" + "a" * 64 + "  line\\nbreak\n"
    with pytest.raises(DownloadError, match="escaped"):
        _attach_published_checksums(context, entries)


def test_discovered_manifest_prefers_strong_checksum_and_rejects_conflict():
    from types import SimpleNamespace
    from hallmark.remote.discovery import _attach_published_checksums
    from hallmark.transport.base import RemoteEntry

    texts = {"sha256sums": "a" * 64 + "  file\n", "md5sums": "b" * 32 + "  file\n"}

    def read_text(path, **_):
        return texts[path]

    entries = {name: RemoteEntry(name) for name in ["file", *texts]}
    context = SimpleNamespace(read_text=read_text)
    _attach_published_checksums(context, entries)
    assert entries["file"].checksum_algorithm == "sha256"
    assert entries["file"].checksum == "a" * 64
    texts["sha256sums"] = "c" * 64 + "  file\n"
    with pytest.raises(DownloadError, match="Conflicting"):
        _attach_published_checksums(context, entries)
