"""Share an OpenSSH connection for SFTP transfers and metadata reads."""

from __future__ import annotations

import os
import re
import selectors
import stat
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from threading import BoundedSemaphore, Lock

from ..utils import is_valid_checksum, names_repository_metadata
from .base import (
    CapabilityError,
    DownloadError,
    RemoteConfigurationError,
    RemoteEntry,
    DataBackend,
    TransferCancelled,
    decode_metadata,
    validate_remote_path,
    reject_control_characters,
)


# RemoteCommand=none and StrictHostKeyChecking=accept-new need 7.6; 8.0 is the
# oldest client covered by CI (RHEL 8).
MIN_OPENSSH = (8, 0)
# Clients before 8.7 reject this option, and cannot read it from ~/.ssh/config
# either, so there is nothing to override on them.
FORK_AFTER_AUTHENTICATION = (8, 7)


def parse_openssh_version(text):
    """
    Return the (major, minor) version from ``ssh -V`` output, or None.

    Args:
        text (bytes): Output such as ``OpenSSH_8.7p1, OpenSSL 3.0.7``.
    """
    match = re.search(rb"OpenSSH_(\d+)\.(\d+)", text)
    return tuple(map(int, match.groups())) if match else None


# Server hashing runs this fixed command; paths arrive NUL-separated on stdin,
# so no catalogue data ever reaches the remote shell.
HASH_TOOLS = {"md5": "md5sum", "sha1": "sha1sum", "sha256": "sha256sum",
              "sha512": "sha512sum"}
HASH_BATCH = 500


def parse_hash_output(output, requested, algorithm):
    """
    Read ``*sum`` output for the absolute paths that were requested.

    Args:
        output (bytes): Lines of ``DIGEST  PATH`` or ``DIGEST *PATH``.
        requested (dict[str, str]): Absolute remote path to catalogue path.
        algorithm (str): Expected algorithm.

    Returns:
        dict[str, str]: Digest for each catalogue path.

    Raises:
        DownloadError: If a line is escaped or unexpected, or a requested
            path has no line; up to three such paths are named.
    """
    try:
        lines = output.decode("utf-8").splitlines()
    except UnicodeError:
        raise DownloadError("Server checksum output is not UTF-8") from None
    digests = {}
    for line in lines:
        # GNU tools escape names containing a backslash or newline.
        if line.startswith("\\"):
            raise DownloadError(
                "Server hashing cannot report names containing backslashes "
                "or newlines")
        digest, _, name = line.partition(" ")
        name = name[1:] if name[:1] in {" ", "*"} else name
        if name not in requested or not is_valid_checksum(algorithm, digest):
            raise DownloadError("Unexpected server checksum output")
        digests[requested[name]] = digest.lower()
    missing = sorted(set(requested.values()) - set(digests))
    if missing:
        more = f" and {len(missing) - 3} more" if len(missing) > 3 else ""
        raise DownloadError(
            f"The server reported no checksum for {len(missing)} file(s): "
            + ", ".join(missing[:3]) + more
            + "; check that the account can read them")
    return digests


def quote_sftp_path(path):
    """
    Escape an absolute path for a literal SFTP batch argument.

    Args:
        path (Path | str): Absolute local or remote path.

    Returns:
        str: Argument with command and glob characters escaped.

    Raises:
        RemoteConfigurationError: If the path is relative or contains controls.
    """
    text = str(path)
    reject_control_characters(text, "SFTP path")
    if not text.startswith("/"):
        raise RemoteConfigurationError("SFTP operands must be absolute paths")
    # Use unquoted escapes: OpenSSH adds glob escapes itself inside quotes,
    # so adding backslashes there would instead request literal backslashes.
    special = " \\\"'#?[*"  # ] has no special meaning outside a bracket pattern.
    return "".join("\\" + char if char in special else char for char in text)


class SshBackend(DataBackend):
    """
    Share one OpenSSH connection for SFTP transfers and metadata requests.

    Args:
        context (OperationContext): Local settings and cancellation state.
        ssh (list[str], optional): Internal command override for offline tests.
        sftp (list[str], optional): Internal command override for offline tests.
    """
    auth_type = "ssh"

    def __init__(self, context, *, ssh=None, sftp=None):
        super().__init__(context)
        if context.remote.scheme not in {"ssh", "sftp"}:
            raise RemoteConfigurationError("SSH backends require an SSH/SFTP URL")
        # Command overrides support offline tests and cannot come from repo YAML.
        self.ssh = ssh or ["ssh"]
        self.sftp = sftp or ["sftp"]
        self._injected = ssh is not None or sftp is not None
        self._prepare_lock = Lock()
        self._process_lock = Lock()
        self._processes = set()
        self._master = None
        # Unknown for injected test clients, which emulate a current release.
        self._version = None
        self._socket_dir = None
        self._socket = None
        self._slots = BoundedSemaphore(context.settings.max_sessions)

    def _ssh_options(self, *, master=False):
        """Build noninteractive SSH options for the shared connection."""
        settings = self.context.settings
        policy = "yes" if settings.host_key_policy == "strict" else "accept-new"
        options = [
            "BatchMode=yes",
            f"StrictHostKeyChecking={policy}",
            "ForwardAgent=no",
            "ForwardX11=no",
            "PermitLocalCommand=no",
            "ClearAllForwardings=yes",
            "RequestTTY=no",
            "RemoteCommand=none",
        ]
        if self._version is None or self._version >= FORK_AFTER_AUTHENTICATION:
            options.append("ForkAfterAuthentication=no")
        options += [
            "ControlPersist=no",
            f"ServerAliveInterval={settings.server_alive_interval}",
            f"ServerAliveCountMax={settings.server_alive_count_max}",
            "ConnectionAttempts=1",
            f"ConnectTimeout={settings.connect_timeout}",
            f"ControlPath={self._socket}",
            "ControlMaster=yes" if master else "ControlMaster=no",
        ]
        if not master:
            # A failed shared connection must not reauthenticate for each file.
            options.append("ProxyCommand=false")
        if settings.user is not None:
            options.append(f"User={settings.user}")
        if settings.port is not None:
            options.append(f"Port={settings.port}")
        if settings.compression is not None:
            options.append(f"Compression={'yes' if settings.compression else 'no'}")
        args = []
        for option in options:
            args.extend(["-o", option])
        if settings.identity_file is not None:
            args.extend(["-i", settings.identity_file, "-o", "IdentitiesOnly=yes"])
        return args

    def _start_process(self, argv, **kwargs):
        """Start a client in a separate process group and track it for cleanup."""
        with self._process_lock:
            self.context.check_cancelled()
            try:
                process = subprocess.Popen(
                    argv, shell=False, start_new_session=True, **kwargs
                )
            except OSError:
                raise DownloadError("Unable to start the OpenSSH client") from None
            self._processes.add(process)
        return process

    def _stop_process(self, process):
        # Every owned client starts a new process group, including proxy children.
        """Stop a client process group and wait for the child to exit."""
        def signal_group(signum):
            try:
                os.killpg(process.pid, signum)
            except ProcessLookupError:
                pass
            except PermissionError as exc:
                # macOS can report EPERM for a group containing only zombies.
                # poll() may return None while another thread holds Popen's
                # wait lock, so allow a bounded wait for concurrent reaping.
                try:
                    process.wait(timeout=self.context.settings.shutdown_timeout)
                except subprocess.TimeoutExpired:
                    raise exc from None

        signal_group(signal.SIGTERM)
        try:
            process.wait(timeout=self.context.settings.shutdown_timeout)
        except subprocess.TimeoutExpired:
            pass
        signal_group(signal.SIGKILL)
        process.wait()
        with self._process_lock:
            self._processes.discard(process)

    def _run_ssh_command(
        self,
        argv,
        *,
        timeout,
        data=b"",
        limit=65536,
        destination=None,
        file_limit=None,
        capture_stderr=False,
        report_progress=False,
        action="SSH operation",
        ok_status=(0,),
    ):
        """
        Run an OpenSSH command with output limits and a total time limit.

        Optionally bound a downloaded metadata file's size or report received
        dataset bytes. Always stop and reap the client before returning.
        ``action`` names the operation if the client fails, which is an exit
        status outside ``ok_status``.
        """
        output = bytearray()
        stderr_size = 0
        diagnostics = bytearray()
        reported_bytes = 0

        def report_bytes():
            nonlocal reported_bytes
            if report_progress and destination is not None and destination.exists():
                current = destination.stat().st_size
                if current > reported_bytes:
                    if self.context.on_bytes is not None:
                        self.context.on_bytes(current - reported_bytes)
                    reported_bytes = current

        with tempfile.TemporaryFile() as batch:
            batch.write(data)
            batch.seek(0)
            process = self._start_process(
                argv, stdin=batch, stdout=subprocess.PIPE, stderr=subprocess.PIPE
            )
            deadline = time.monotonic() + timeout
            try:
                with selectors.DefaultSelector() as selector:
                    for pipe in (process.stdout, process.stderr):
                        os.set_blocking(pipe.fileno(), False)
                        selector.register(pipe, selectors.EVENT_READ)
                    while selector.get_map() or process.poll() is None:
                        self.context.check_cancelled()
                        report_bytes()
                        if time.monotonic() >= deadline:
                            raise DownloadError("SSH operation exceeded its time limit")
                        if (
                            file_limit is not None
                            and destination.exists()
                            and destination.stat().st_size > file_limit
                        ):
                            raise DownloadError("Remote text exceeds its size limit")
                        for key, _ in selector.select(timeout=0.05):
                            chunk = os.read(key.fileobj.fileno(), 65536)
                            if not chunk:
                                selector.unregister(key.fileobj)
                            elif key.fileobj is process.stdout:
                                output.extend(chunk)
                            else:
                                stderr_size += len(chunk)
                                if capture_stderr:
                                    diagnostics.extend(chunk)
                            if len(output) > limit or stderr_size > 65536:
                                raise DownloadError(
                                    "SSH output exceeded its size limit"
                                )
                self.context.check_cancelled()
                report_bytes()
                if process.wait() not in ok_status:
                    # stderr is untrusted and may contain echoed credentials/paths.
                    # SFTP exits do not reliably distinguish absence from auth errors.
                    raise DownloadError(
                        f"{action} failed on {self.context.remote.display}; "
                        "check access, file existence, and server capabilities"
                    )
                return bytes(diagnostics if capture_stderr else output)
            finally:
                self._stop_process(process)
                process.stdout.close()
                process.stderr.close()

    def prepare(self):
        """Check client support and establish the shared SSH connection."""
        with self._prepare_lock:
            if self._master is not None:
                if self._master.poll() is not None:
                    raise DownloadError("The owned SSH master disconnected")
                return
            if os.name != "posix":
                raise CapabilityError("SSH transport requires a Linux/macOS client")
            if not self._injected:
                minimum = ".".join(map(str, MIN_OPENSSH))
                if not shutil.which("ssh") or not shutil.which("sftp"):
                    raise CapabilityError(
                        f"Install OpenSSH ssh and sftp clients ({minimum}+)")
                version = parse_openssh_version(self._run_ssh_command(
                    self.ssh + ["-V"], timeout=5, capture_stderr=True
                ))
                if version is None or version < MIN_OPENSSH:
                    raise CapabilityError(
                        f"SSH transport requires OpenSSH {minimum} or newer")
                self._version = version
            self._socket_dir = tempfile.TemporaryDirectory(prefix="hm-", dir="/tmp")
            os.chmod(self._socket_dir.name, 0o700)
            self._socket = str(Path(self._socket_dir.name) / "s")
            if len(os.fsencode(self._socket)) > 100:
                raise CapabilityError("SSH control socket path is too long")
            try:
                self._master = self._start_process(
                    self.ssh
                    + self._ssh_options(master=True)
                    + ["-N", "--", self.context.remote.host],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                deadline = time.monotonic() + self.context.settings.connect_timeout
                while not Path(self._socket).exists():
                    self.context.check_cancelled()
                    if self._master.poll() is not None:
                        raise DownloadError(
                            f"Cannot establish SSH connection to "
                            f"{self.context.remote.display}; check trusted host key, "
                            "loaded key/agent, network and OpenSSH settings"
                        )
                    if time.monotonic() > deadline:
                        raise DownloadError("SSH connection exceeded its time limit")
                    self.context.cancelled.wait(0.05)
                self._run_ssh_command(
                    self.ssh
                    + self._ssh_options()
                    + ["-O", "check", "--", self.context.remote.host],
                    timeout=self.context.settings.connect_timeout,
                )
            except BaseException:
                self.close()
                raise

    def _download_file(self, relative_path, destination, file_limit=None):
        """Fetch one literal path within the session and transfer limits."""
        remote = quote_sftp_path(self.context.remote.file_path(relative_path))
        local = quote_sftp_path(destination)
        batch = f"get {remote} {local}\n".encode("utf-8")
        if len(batch) > 8000:
            raise RemoteConfigurationError("SFTP command exceeds the client path limit")
        self.prepare()
        host = self.context.remote.host
        if ":" in host:
            host = f"[{host}]"
        with self._slots:
            self._run_ssh_command(
                self.sftp + self._ssh_options() + ["-b", "-", "--", host],
                timeout=self.context.settings.transfer_timeout,
                data=batch,
                destination=destination,
                file_limit=file_limit,
                report_progress=file_limit is None,
                action=f"SSH transfer of {relative_path}",
            )

    def server_checksums(self, relative_paths, algorithm):
        """
        Hash files on the server with its ``*sum`` tool, in batches.

        Needs a login shell with GNU-style ``md5sum``/``sha*sum`` and
        ``xargs -0``; accounts limited to SFTP report a capability error.
        A file the tool cannot read is named in a DownloadError.
        """
        tool = HASH_TOOLS.get(algorithm)
        if tool is None:
            raise RemoteConfigurationError(
                f"Unsupported server checksum algorithm {algorithm!r}")
        self.prepare()
        digests = {}
        paths = list(relative_paths)
        for start in range(0, len(paths), HASH_BATCH):
            requested = {self.context.remote.file_path(path): path
                         for path in paths[start:start + HASH_BATCH]}
            for name in requested:
                reject_control_characters(name, "Remote path")
            data = b"".join(name.encode("utf-8") + b"\0" for name in requested)
            try:
                with self._slots:
                    output = self._run_ssh_command(
                        self.ssh + self._ssh_options()
                        + ["--", self.context.remote.host, f"xargs -0 {tool} --"],
                        timeout=self.context.settings.transfer_timeout, data=data,
                        limit=len(data) + 256 * len(requested),
                        # xargs: the tool ran and failed on some files; the
                        # output has the digests of the others
                        ok_status=(0, 123))
            except TransferCancelled:
                raise
            except DownloadError:
                raise CapabilityError(
                    f"Server-side {algorithm} hashing failed on "
                    f"{self.context.remote.display}; it needs a login shell with "
                    f"{tool} and read access (SFTP-only accounts cannot hash)"
                ) from None
            digests.update(parse_hash_output(output, requested, algorithm))
        return digests

    def fetch(self, relative_path, destination, *, chunk_size=8192):
        """Download one file over SFTP; OpenSSH controls the read size."""
        self._download_file(relative_path, destination)

    def read_text(self, relative_path, limit):
        """Read UTF-8 metadata with size checks before and after transfer."""
        entry = self.stat(relative_path)
        if entry.size is not None and entry.size > limit:
            raise DownloadError("Remote text exceeds its size limit")
        with tempfile.TemporaryDirectory(prefix="hm-text-") as directory:
            destination = Path(directory) / "content"
            self._download_file(relative_path, destination, file_limit=limit)
            if destination.stat().st_size > limit:
                raise DownloadError("Remote text exceeds its size limit")
            return decode_metadata(destination.read_bytes())

    def _open_metadata_session(self):
        """Create an SFTP metadata session on the shared connection."""
        from .sftp import SftpMetadata

        return SftpMetadata(self)

    def stat(self, relative_path):
        """Read regular-file attributes without fetching the file contents."""
        path = validate_remote_path(relative_path).as_posix()
        with self._open_metadata_session() as session:
            attrs = session.lstat(self.context.remote.file_path(path))
        mode = attrs["mode"]
        if mode is None or not stat.S_ISREG(mode):
            raise DownloadError("Remote metadata must be a regular file")
        return RemoteEntry(path, attrs["size"], attrs["mtime"])

    def iter_entries(self, on_directory=None):
        """
        Yield regular files recursively using the SFTP subsystem.

        Args:
            on_directory (callable, optional): Callback receiving each directory
                path relative to the dataset root.

        Yields:
            RemoteEntry: File path, size, and modification time when available.
            Symlinks, special files, and repository metadata directories are skipped.

        Raises:
            DownloadError: If discovery fails or a path escapes the dataset root.
            CapabilityError: If the server omits required file types.
        """
        with self._open_metadata_session() as session:
            root = session.realpath(self.context.remote.root).rstrip("/") or "/"
            reject_control_characters(root, "SFTP root")
            if not root.startswith("/") or ".." in root.split("/"):
                raise DownloadError("Invalid SFTP canonical root")
            pending = [("", root)]
            visited = set()
            while pending:
                self.context.check_cancelled()
                relative, directory = pending.pop()
                canonical = session.realpath(directory).rstrip("/") or "/"
                if (root != "/" and canonical != root
                        and not canonical.startswith(root + "/")):
                    raise DownloadError("SFTP directory escapes the source root")
                if canonical in visited:
                    continue
                visited.add(canonical)
                attrs = session.lstat(directory)
                if attrs["mode"] is None:
                    raise CapabilityError("SFTP server omitted directory type")
                if not stat.S_ISDIR(attrs["mode"]):
                    raise DownloadError("SFTP discovery root must be a directory")
                if on_directory is not None:
                    on_directory(relative)
                names = set()
                for name, attrs in session.iterdir(directory):
                    self.context.check_cancelled()
                    if name in {".", ".."}:
                        continue
                    if names_repository_metadata(name):
                        continue
                    if not name or "/" in name or name in names:
                        raise DownloadError("Invalid or duplicate SFTP directory name")
                    names.add(name)
                    path = validate_remote_path(relative + name).as_posix()
                    absolute = directory.rstrip("/") + "/" + name
                    mode = attrs["mode"]
                    if mode is None:
                        attrs = session.lstat(absolute)
                        mode = attrs["mode"]
                    if mode is None:
                        raise CapabilityError("SFTP server omitted file type")
                    if stat.S_ISDIR(mode):
                        pending.append((path + "/", absolute))
                    elif stat.S_ISREG(mode):
                        entry = RemoteEntry(path, attrs["size"], attrs["mtime"])
                        yield entry
                    # Symlinks and special files are deliberately not traversed.

    def cancel(self):
        """Stop the client process groups started by this transport."""
        with self._process_lock:
            processes = list(self._processes)
        for process in processes:
            self._stop_process(process)

    def close(self):
        """Stop clients and remove the shared connection socket directory."""
        self.cancel()
        self._master = None
        if self._socket_dir is not None:
            self._socket_dir.cleanup()
            self._socket_dir = None
