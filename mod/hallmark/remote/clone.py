"""Clone existing Hallmark catalogs."""

from __future__ import annotations

import re
from io import StringIO
from pathlib import Path
from shutil import copytree, rmtree
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import pandas as pd
import yaml

from ..repo.dothm import Dothm
from ..error import CloneError, DestinationExistsError
from ..utils import as_list_of_dicts
from ..repo.config import (
    filename_fields,
    normalize_remotes,
    remote_name_of,
    validate_tsv_filename,
    row_to_path,
)
from ..transport import OperationContext, RemoteSpec
from ..transport.base import (
    DownloadError, RemoteConfigurationError, RemoteObjectMissing,
    reject_url_credentials, reject_url_secrets, validate_remote_path)
from ..repo.worktree import Worktree
from .sources import normalize_sources


def _catalog_filenames(config):
    """Validate catalog filenames before reading any remote metadata."""
    entries = as_list_of_dicts(config.get("data", []))
    if entries is None or any(not isinstance(entry, dict) for entry in entries):
        raise CloneError("Catalog data must be a mapping or list of mappings")
    names = {"data.tsv"}
    for entry in entries:
        if entry.get("db"):
            names.add(validate_tsv_filename(entry["db"]))
        if entry.get("file"):
            validate_remote_path(entry["file"])
    remotes = normalize_remotes(config.get("remote"))
    normalize_sources(config.get("sources"),
                      [remote_name_of(remote) for remote in remotes])
    return sorted(names)


def _catalog_formats(config, name):
    """Return the filename formats associated with a catalog TSV."""
    entries = as_list_of_dicts(config.get("data", [])) or []
    return [entry["fmt"] for entry in entries if entry.get("fmt")
            and validate_tsv_filename(entry.get("db", "data.tsv")) == name]


def _resolve_catalog_path(row, formats):
    """Resolve a catalog row to one literal relative path."""
    value = row.get("path")
    if value is not None and not pd.isna(value) and str(value):
        return validate_remote_path(str(value)).as_posix()
    paths = []
    for template in formats:
        try:
            paths.append(row_to_path(row, template).as_posix())
        except (ValueError, KeyError):
            continue
    if len(set(paths)) != 1:
        raise CloneError("Cannot resolve a catalog row to a unique file path")
    return paths[0]


def _validate_snapshot(files, config):
    """Validate catalog tables and paths before writing the snapshot."""
    for name in _catalog_filenames(config):
        try:
            frame = pd.read_csv(StringIO(files[name]), sep="\t", dtype=str,
                                keep_default_na=False)
        except (pd.errors.EmptyDataError, pd.errors.ParserError) as exc:
            raise CloneError(f"Invalid published catalog table: {name}") from exc
        formats = _catalog_formats(config, name)
        has_fields = False
        for fmt in formats:
            fields = filename_fields(fmt)
            if fields and set(fields) <= set(frame.columns):
                has_fields = True
                break
        if not ({"path", "sha1"} & set(frame.columns) or has_fields):
            raise CloneError(f"Unrecognized published catalog columns: {name}")
        for _, row in frame.iterrows():
            _resolve_catalog_path(row, formats)


def _read_catalog_file(context, name, *, large=False, optional=False):
    """
    Read one file of a published catalog.

    Returns:
        str | None: The file's text; None if an optional file is absent.

    Raises:
        CloneError: If the file is missing or cannot be read.
    """
    location = f"{context.remote.display}{context.remote.root}"
    try:
        return context.read_text(name, large=large)
    except RemoteObjectMissing as exc:
        if optional:
            return None
        raise CloneError(f"Published catalog at {location} is missing {name}") from exc
    except RemoteConfigurationError:
        raise
    except DownloadError as exc:
        raise CloneError(
            f"Could not read the published catalog at {location}: {exc}") from exc


def _read_catalog_snapshot(context):
    """
    Read and validate a published catalog without fetching dataset files.

    Return None when ``config.yml`` is absent. Once present, incomplete or
    malformed catalog metadata raises CloneError rather than triggering fallback.
    """
    config_text = _read_catalog_file(context, "config.yml", optional=True)
    if config_text is None:
        return None
    try:
        config = yaml.safe_load(config_text)
    except yaml.YAMLError as exc:
        raise CloneError("Invalid published catalog config.yml") from exc
    if not isinstance(config, dict) or "data" not in config:
        raise CloneError("Published catalog config.yml must contain a data mapping")
    meta_text = _read_catalog_file(context, "meta.yml")
    data_text = _read_catalog_file(context, "data.tsv", large=True)
    try:
        meta = yaml.safe_load(meta_text)
    except yaml.YAMLError as exc:
        raise CloneError("Invalid published catalog metadata") from exc
    if not isinstance(meta, dict):
        raise CloneError("Published catalog meta.yml must be a mapping")
    files = {"config.yml": config_text, "meta.yml": meta_text,
             "data.tsv": data_text}
    for name in _catalog_filenames(config):
        if name not in files:
            files[name] = _read_catalog_file(context, name, large=True)
    _validate_snapshot(files, config)
    return files


def _commit_catalog_metadata(repo, files, message):
    """Commit catalog metadata and reload the repository state."""
    repo.dothm.index.add(list(files))
    if repo.dothm.index.diff("HEAD"):
        repo.dothm.index.commit(message)
    repo.state = repo.dothm.load_state()






def _is_git_source(url, source_type):
    """Determine whether the selected source should be cloned with Git."""
    if source_type == "git":
        return True
    if source_type != "auto":
        return False
    parsed = urlsplit(url)
    scp_style = "://" not in url and re.match(r"^(?:[^/@:]+@)?[^/:]+:.+", url)
    return (not parsed.scheme or parsed.scheme in {"git", "file", "ssh"}
            or bool(scp_style)
            or (parsed.scheme != "sftp" and parsed.path.rstrip("/").endswith(".git")))


def _clone_git(cls, url, destination, display_path, auth):
    """Clone a catalog's Git history without modifying its tracked metadata."""
    if auth is not None:
        raise ValueError("Git cloning uses Git/SSH authentication, not auth profiles")
    dothm_path, worktree_path = cls.resolve_repo_paths(destination)
    local = Path(url).expanduser()
    git_url = str(local / ".hm") if (local / ".hm").is_dir() else url
    try:
        Dothm.clone(git_url, dothm_path, display_path=display_path)
    except CloneError as exc:
        raise CloneError(
            f"{exc}\nFor a raw dataset, use hm init PATH, "
            "then hm add URL.") from exc
    if worktree_path:
        Worktree.init(worktree_path)
    return cls(destination)


def _is_empty_folder(path):
    if path.is_symlink() or not path.is_dir():
        return False
    return not any(path.iterdir())


def clone_catalog(cls, url, path, *, auth=None, source_type="auto"):
    """
    Clone an existing Git catalog or published HTTP/SFTP catalog snapshot.

    Source URLs holding a password, an HTTP(S) username or token, a query
    string or a fragment, and existing destinations other than an empty
    folder are rejected before source access. An incomplete destination
    created by this call is removed on failure; an empty folder that was
    already there is emptied again. Local-file catalogs without a data
    server are rejected before destination creation. Dataset discovery
    belongs to ``Repo.add(URL)``.

    Args:
        cls: Repository class used to initialize or open the result.
        url (str): Existing Git catalog or published snapshot location.
        path (Path | str): New repository destination.
        auth (str, optional): Local profile for snapshot metadata access.
        source_type (str): ``auto``, ``git``, or ``catalog``.

    Returns:
        Repo: Repository containing complete catalog metadata without payloads.

    Raises:
        DestinationExistsError: If the destination already exists and is
            not an empty folder.
        CloneError: If a requested catalog is missing, invalid or
            unreadable, or it tracks local files without a data server.
        RemoteConfigurationError: If the source URL is unsupported or could
            store a secret.
        ValueError: If source options are invalid, or a published catalog's
            ``config.yml`` names invalid remotes, sources or TSVs.
        DownloadError: If remote metadata cannot be validated.
    """
    # Git records the source URL in .hm/.git/config, so it must hold no secret.
    # Local paths may contain "?" or "#"; only URLs carry queries and fragments.
    if "://" in str(url):
        reject_url_secrets(str(url))
    else:
        reject_url_credentials(str(url))
    destination = Path(path).expanduser().absolute()
    reuse = _is_empty_folder(destination)
    if not reuse and (destination.exists() or destination.is_symlink()):
        raise DestinationExistsError(
            f"fatal: destination path '{path}' already exists and is not empty.")
    with TemporaryDirectory(prefix="hallmark-clone-") as temporary:
        staged = Path(temporary) / destination.name
        repo = _prepare_catalog(cls, url, staged, path, auth=auth,
                                source_type=source_type)
        try:
            remotes = normalize_remotes(repo.state.config.get("remote"))
            has_data_server = any(remote.get("url") for remote in remotes)
            if not repo.state.data.empty and not has_data_server:
                raise CloneError(
                    "This repository tracks local files. "
                    "Their contents aren't included in a clone.\n"
                    "To share data, put it on a server and catalog it with "
                    "hm add URL, or copy the data folder yourself.")
        finally:
            repo.dothm.close()
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            destination.mkdir()
            reuse = False
        except FileExistsError as exc:
            if not reuse or not _is_empty_folder(destination):
                raise DestinationExistsError(
                    f"Destination already exists: {path}") from exc
        try:
            copytree(staged, destination, dirs_exist_ok=True, symlinks=True)
            return cls(destination)
        except BaseException:
            if reuse:
                for child in destination.iterdir():
                    if child.is_dir() and not child.is_symlink():
                        rmtree(child, ignore_errors=True)
                    else:
                        child.unlink()
            else:
                rmtree(destination, ignore_errors=True)
            raise


def _prepare_catalog(cls, url, path, display_path, *, auth, source_type):
    """
    Create the staged repository for a clone.

    A Git source is cloned. Otherwise the published catalog snapshot at the
    URL, or in its ``.hm/`` folder, goes into a new repository; in auto mode,
    an HTTP(S) URL without a snapshot is cloned with Git instead.
    """
    if source_type not in {"auto", "git", "catalog"}:
        raise ValueError("source_type must be auto, git, or catalog")
    url = str(url)
    destination = Path(path)
    is_git = _is_git_source(url, source_type)
    if is_git and auth is not None:
        raise ValueError("Git cloning uses Git/SSH authentication, not auth profiles")
    if is_git:
        return _clone_git(cls, url, destination, display_path, auth)
    source = RemoteSpec.from_url(url, auth)
    with OperationContext(source) as context:
        snapshot = _read_catalog_snapshot(context)
    if snapshot is None and not source.root.rstrip("/").endswith(".hm"):
        nested = RemoteSpec.from_url(url.rstrip("/") + "/.hm/", auth)
        with OperationContext(nested) as context:
            snapshot = _read_catalog_snapshot(context)
    if snapshot is None:
        if source_type == "auto" and source.scheme in {"http", "https"}:
            return _clone_git(cls, url, destination, display_path, auth)
        raise CloneError("No published Hallmark catalog at this URL; "
                         "use hm init PATH, then hm add URL "
                         "for a raw dataset")
    repo = cls.init(destination)
    for name, contents in snapshot.items():
        (repo.dothm.path / name).write_text(contents, encoding="utf-8")
    _commit_catalog_metadata(repo, snapshot, "Import published catalog snapshot")
    return repo
