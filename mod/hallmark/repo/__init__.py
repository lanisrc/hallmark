# Copyright 2025 the Hallmark Authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""
Open, change and commit a Hallmark repository through ``Repo``.

A repository is a worktree of dataset files and its ``.hm`` folder, which
keeps the catalogue in git (see ``hallmark.repo.dothm``) and file contents
in an object store (see ``hallmark.repo.objects``).
"""

from __future__ import annotations
import errno
import os
import stat

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union
from git.exc import GitCommandError

from .branches import (
    checkout, checkout_folders, create_branch, current_branch, current_commit,
    add_worktree, list_worktrees, remove_worktree, prune_worktrees,
    recover_interrupted_checkout)
from ..remote.add import add_remote
from .dothm import Dothm
from .catalog import catalog_rows
from .state import State, is_remote_catalog
from .worktree import Worktree
from .objects import Objects
from ..paraframe import ParaFrame
from .manifest import build_file_table, file_versions_by_path, iter_manifest_entries
from .history import (
    load_head_state)
from ..error import CheckoutError, DestinationExistsError
from ..utils import (
    FILE_IO_CHUNK_SIZE,
    iter_repository_files,
    require_nonempty_string,
    resolve_path_in_root,
    apply_regex_replacement,
    try_numeric_conversion,
    validate_format_fields,
    validate_relative_path)
from .changes import find_changed_and_missing_files, working_directory_for_repo
from .config import (
    branch_encodings,
    branch_filename_format,
    set_config,
    single_data_format,
    filename_fields,
    literal_fields,
    check_pattern_fields)

@dataclass(init=False)
class Repo:
    """
    Hallmark repository.

    This is the Python API boundary.
    It loads the in-memory ``State`` from repository ``Dothm``, and
    potentially populate the ``Worktree``.
    """

    state: State
    dothm: Optional[Dothm] = None
    worktree: Optional[Worktree] = None
    download_result: Optional[dict] = None
    checkout_placed: Optional[List[str]] = None

    @staticmethod
    def resolve_repo_paths(path: Union[Path, str]) -> Tuple[Path, Optional[Path]]:
        '''
        Resolve repository and worktree paths.

        Args:
            path (Path | str): Path to either a worktree or a ``.hm``
                repository.

        Returns:
            tuple[Path, Path | None]: A ``(dothm_path, worktree_path)`` tuple.
            If ``path`` names a ``.hm`` directory, or ends in ``.hm``,
            ``worktree_path`` is ``None``.
        '''
        path = Path(path).resolve()
        if path.name == ".hm" or path.suffix == ".hm":
            return path, None
        return path / ".hm", path

    def __init__(self, path: Union[Path, str]) -> None:
        '''
        Open an existing hallmark repository.

        Args:
            path (Path | str): Path to a worktree, or to the ``.hm`` folder of
                a repository without one.
        '''
        dothm_path, worktree_path = self.resolve_repo_paths(path)
        self.dothm = Dothm(dothm_path)
        self.worktree = worktree_path and Worktree(worktree_path)
        # A checkout killed partway is rolled back before the state is read.
        if self.worktree is not None and checkout_folders(self.worktree):
            with ExitStack() as stack:
                try:
                    stack.enter_context(self.dothm.state_lock())
                # msvcrt gives up after about 10 s; flock waits.
                except OSError as exc:
                    if exc.errno != errno.EDEADLK:
                        raise
                    raise CheckoutError(
                        f"another hm checkout is running in {self.worktree}"
                    ) from exc
                recover_interrupted_checkout(self)
        self.state = self.dothm.load_state()
        self.download_result = None
        self.checkout_placed = []

        # Linked worktrees share the main repository's object store.
        common = Path(self.dothm.common_dir).resolve().parent
        self.objects = Objects(common)
        dothm_objects = Path(dothm_path) / "objects"
        main_objects = common / "objects"
        if dothm_objects.resolve() != main_objects.resolve() \
        and not dothm_objects.exists():
            dothm_objects.symlink_to(main_objects)
        try:
            self.dothm.exclude_objects()
        except OSError:
            # A read-only repository must still open for hm status and hm log.
            pass

    def _resolve_worktree_path(self, value, *, label: str = "tracked path") -> Path:
        """
        Used commit, checkout, and _calculate_file_checksums.
        Resolve a path relative to the repository's worktree.
        Args:
            value (str | Path): The path to resolve.
            label (str): Label for error messages.
        Returns:
            Path: Resolved path within the worktree.
        Raises:
            RuntimeError: If the repository has no worktree.
        """
        # Validate that the repository has a worktree before resolving paths
        if self.worktree is None:
            raise RuntimeError(
                "cannot resolve paths without a worktree")
        return resolve_path_in_root(self.worktree, value, label=label)

    def _validate_branch_name(self, value) -> str:
        """
        Used by checkout and add_worktree
        Validate and normalize a Git branch name.

        Args:
            value (str): The branch name to validate.

        Returns:
            str: The normalized branch name.

        Raises:
            ValueError: If the branch name is invalid.
        """
        # Normalize the branch name to ensure it is a non-empty string
        branch_name = require_nonempty_string(value, label="branch name")
        # if the branch name starts with a hyphen, raise a ValueError
        if branch_name.startswith("-"):
            raise ValueError(f"invalid branch name: {branch_name!r}")

        # try to validate the branch name using Git's check_ref_format command
        try:
            self.dothm.git.check_ref_format("--branch", branch_name)
        # if Git raises a GitCommandError, re-raise it as a ValueError
        except GitCommandError as exc:
            raise ValueError(f"invalid branch name: {branch_name!r}") from exc

        # if all checks pass, return the normalized branch name
        return branch_name

    def _calculate_file_checksums(self, pf: ParaFrame) -> None:
        """
        Used by add.
        Populate the "sha1" column in a ParaFrame with SHA-1 checksums of the files.
        Args:
            pf (ParaFrame): The ParaFrame containing file paths.
        """
        # If the ParaFrame is empty, there are no files to process, so return early
        if pf.empty:
            return
        # Resolve full paths for all files in the ParaFrame relative to the worktree
        full_paths = [
            self._resolve_worktree_path(path, label="matched data path")
            for path in pf["path"].astype(str)]
        # Compute SHA-1 checksums for all files in parallel using the checksum_many
        checksums = self.checksum_many(full_paths)
        # Populate the "sha1" column in the ParaFrame with the computed checksums
        pf["sha1"] = [checksums[path] for path in full_paths]


    def _parse_local_files(self, fmt, encoding, paths=None):
        """
        Match worktree files against a fmt and return them as a ParaFrame.

        A fmt that contains "/" is matched from the worktree root. Any other fmt
        is matched inside each folder that holds one of ``paths`` (every
        repository file by default). Unmatched paths are listed in
        ``attrs["unmatched"]``.
        """
        root = Path(self.worktree).resolve()
        encodings = branch_encodings(self) if encoding else None

        if "/" in fmt:
            return ParaFrame.parse(
                fmt, base_path=root, encodings=encodings, encoding=encoding
            )

        if paths is None:
            paths = (path.relative_to(root) for path in iter_repository_files(root))

        rows = []
        unmatched = []
        for parent in sorted({path.parent for path in paths}):
            found = ParaFrame.parse(
                fmt, base_path=root / parent,
                encodings=encodings, encoding=encoding
            )
            for row in found.to_dict(orient="records"):
                row["path"] = (parent / row["path"]).as_posix()
                rows.append(row)
            unmatched.extend((parent / path).as_posix()
                             for path in found.attrs["unmatched"])

        result = ParaFrame(rows, base_path=root, encodings=encodings)
        result.attrs["unmatched"] = sorted(unmatched)
        return result


    @classmethod
    def init(cls, path: Union[Path, str] = ".") -> "Repo":
        """
        Initialize an empty local repository.

        Existing destination files are preserved; an existing ``.hm``
        is rejected. Initialization does not discover or download data.
        The empty catalogue is the first commit, so nothing is staged.

        Args:
            path (Path | str): Worktree or bare ``.hm`` repository destination.

        Returns:
            Repo: Initialized repository.

        Raises:
            DestinationExistsError: If initialization would replace a catalog
                or follow a destination symlink.
        """
        if Path(path).is_symlink():
            raise DestinationExistsError(f"Repository destination is a symlink: {path}")
        dothm_path, worktree_path = cls.resolve_repo_paths(path)
        if dothm_path.exists() or dothm_path.is_symlink():
            raise DestinationExistsError(
                f"Hallmark repository already exists: {dothm_path}")
        Dothm.init(dothm_path)
        if worktree_path is not None:
            Worktree.init(worktree_path)
        return cls(path)

    def _download_cloned_files(self, *, approve, approved, max_workers, progress,
                                 filter=None, fmt=None):
        """
        Run an approved transfer after catalog creation has completed.

        Raises:
            DownloadError: If files failed; its ``result`` holds the results.
        """
        from ..remote.download import DownloadError

        plan = self.plan_download(filter=filter, fmt=fmt)
        # As for Repo.download, files are only transferred with approval.
        if plan.file_count and not (
                approved is True or (approve is not None and approve(plan))):
            return
        self.download_result = self.download(
            plan, approved=True, max_workers=max_workers, progress=progress)
        if self.download_result["failed"]:
            details = "\n".join(self.download_result["errors"][:5])
            error = DownloadError(
                f"Failed to download {self.download_result['failed']} "
                f"file(s):\n{details}\n"
                f'Catalog kept at "{self.dothm.path}". '
                "Successfully downloaded files were kept.")
            error.result = self.download_result
            raise error

    @classmethod
    def clone(
        cls,
        url: str,
        path: Union[Path, str],
        *,
        auth: Optional[str] = None,
        filter=None,
        fmt: Optional[str] = None,
        source_type: str = "auto",
        progress: bool = False,
        download: bool = True,
        approve=None,
        approved: bool = False,
        max_workers: int = 4,
    ) -> "Repo":
        """
        Clone an existing Hallmark Git catalog or published snapshot.

        Git sources retain their history. Published catalog snapshots
        start new local history. After the catalog is created, dataset files
        are downloaded only with approval, as ``Repo.download`` requires:
        ``approve(plan)`` returning True, or ``approved=True``. Without
        approval, or when it is declined, the catalog is kept without files.
        Nonempty catalogs without a data server are rejected before creating
        the destination. Empty repositories can be cloned.

        Args:
            url (str): Existing Git catalog or published snapshot location.
            path (Path | str): New worktree or bare ``.hm`` repository path.
            auth (str, optional): Local profile for snapshot metadata access.
                Git sources use Git's authentication configuration instead.
            filter (str | list[str], optional): Download selection globs.
                Requires ``download=True``; the catalog remains complete.
            fmt (str, optional): Filename format used to select downloads.
                Requires ``download=True``.
            source_type (str): ``auto``, ``git``, or ``catalog``.
                Defaults to automatic source detection.
            progress (bool): Show download progress. Defaults
                to False.
            download (bool): Request downloads after preparing the catalog.
                Defaults to True. Bare destinations require ``download=False``.
            approve (callable, optional): Called with a nonempty download plan.
                Return True to permit the transfer. Declining keeps the catalog.
            approved (bool): Permit the transfer without a callback, as
                ``Repo.download(plan, approved=True)`` does. Defaults to False.
            max_workers (int): Maximum download workers. Defaults to 4.

        Returns:
            Repo: The cloned repository. ``download_result`` contains results
            when a download was attempted, including an empty selection.

        Raises:
            DestinationExistsError: If the destination already exists.
            CloneError: If a requested catalog is missing, invalid or unreadable.
            ValueError: If source options are invalid or conflict.
            DownloadError: If downloading fails, or a download is requested for
                a bare destination. After failed transfers, its ``result`` holds
                the download results, as ``download_result`` does.
        """
        from ..remote.clone import clone_catalog
        from ..remote.discovery import path_matches
        from ..remote.download import DownloadError, _require_positive_integer

        _require_positive_integer(max_workers, label="max_workers")
        if (filter is not None or fmt is not None) and not download:
            raise ValueError("clone filter and fmt require download=True; "
                             "use init() followed by add(URL) to select a new catalog")
        if download and cls.resolve_repo_paths(path)[1] is None:
            raise DownloadError(
                "Bare clones require download=False; use a worktree to download data")
        path_matches("validation", filter=filter, fmt=fmt)
        repo = clone_catalog(cls, url, path, auth=auth, source_type=source_type)
        if download:
            repo._download_cloned_files(
                approve=approve, approved=approved, max_workers=max_workers,
                progress=progress, filter=filter, fmt=fmt)
        return repo

    def plan_download(self, output_path=None, *, file_paths=None, tsv_names=None,
                      all_files=False, filter=None, fmt=None, remote_name=None,
                      estimated_bytes_per_second=None, sources=None):
        """
        Plan a download using the local catalog without contacting a server.

        With no explicit paths or TSVs, select the complete catalog before
        applying any filter or filename format. Planning does not approve
        the transfer.

        Args:
            output_path (Path | str, optional): Destination directory. Defaults
                to the worktree; required for a bare repository.
            file_paths (sequence[str], optional): Remote-relative file paths.
            tsv_names (sequence[str], optional): Catalog TSVs to select.
            all_files (bool): Select all configured files. Cannot be combined
                with explicit paths or TSVs. Defaults to False.
            filter (str | list[str], optional): Relative path glob or globs.
            fmt (str, optional): Filename format that selected paths must match.
            remote_name (str, optional): Configured data remote to use.
            estimated_bytes_per_second (float, optional): Positive transfer
                rate for duration estimates. No rate is measured while planning.
            sources (sequence[str], optional): Keep only files of these
                catalogue sources.

        Returns:
            DownloadPlan: Immutable selection with its source, destination,
            checksums, and available file metadata.

        Raises:
            DownloadError: If the catalog, remote, selection, or destination
                is invalid.
            ValueError: If a filter, format, or supplied rate is invalid.
        """
        from ..remote.download import plan_download

        return plan_download(
            self, output_path, file_paths=file_paths, tsv_names=tsv_names,
            all_files=all_files, filter=filter, fmt=fmt, remote_name=remote_name,
            estimated_bytes_per_second=estimated_bytes_per_second, sources=sources)

    def download(self, plan, *, approved=False, max_workers=4, progress=False):
        """
        Download the files in an approved plan.

        The plan fixes the source and destination even if repository settings
        change. Successful files remain available when another transfer fails.

        Args:
            plan (DownloadPlan): Plan returned by ``plan_download``.
            approved (bool): Must be True for a nonempty transfer. Defaults
                to False; an empty plan requires no approval.
            max_workers (int): Maximum concurrent download workers. Defaults
                to 4; the local SSH session limit may reduce concurrency.
            progress (bool): Show byte progress. Defaults to False.

        Returns:
            dict: Results with ``succeeded``, ``failed``, ``total_bytes``, and
            ``errors`` keys. Also stored in ``download_result``. Individual
            transfer failures are recorded in ``failed`` and ``errors``. The
            optional keys are described in
            ``hallmark.remote.download.execute_download_plan``. Paths in the
            result are ``str``; the plan's items hold them as ``Path``.

        Raises:
            TypeError: If ``plan`` is not a DownloadPlan.
            DownloadError: If approval is missing, setup fails, or the
                destination is invalid.
        """
        from ..remote.download import execute_download_plan

        result = execute_download_plan(
            self, plan, approved=approved, max_workers=max_workers,
            show_progress=progress)
        self.download_result = result
        return result

    @staticmethod
    def checksum(path: Path, chunk_size: int = FILE_IO_CHUNK_SIZE) -> str:
        """
        Compute a file's SHA-1 checksum.

        Args:
            path (Path): Path to the file.
            chunk_size (int): Size of chunks to read at a time.

        Returns:
            str: SHA-1 checksum of the file.
        """
        return Objects._calculate_sha1(path, chunk_size=chunk_size)

    @staticmethod
    def checksum_many(paths: list[Path]) -> dict[Path, str]:
        """
        Hash multiple files concurrently in a thread pool this method owns, hashing
        each unique path only once even if it appears more than once in paths.

        Args:
            paths (list[Path]): List of file paths to hash.

        Returns:
            dict[Path, str]: Dictionary mapping each file path to its SHA1 checksum.
        """
        # get unique paths to avoid redundant checksum calculations
        unique_paths = list(dict.fromkeys(paths))
        # If the list of paths is empty, return an empty dictionary
        if not unique_paths:
            return {}
        # hash all unique paths concurrently using a fresh thread pool
        with ThreadPoolExecutor() as executor:
            # map the Repo.checksum function to all paths using the executor
            checksums = executor.map(Repo.checksum, unique_paths)
            # pair each path with its corresponding checksum and return as a dictionary
            return dict(zip(unique_paths, checksums))


    def add_paths(self, paths: List[Union[Path, str]], encoding: bool = False
                  ) -> ParaFrame:
        '''
        Stage files and folders of the worktree that match the filename format.

        Each file's name is read with the branch's filename format and its
        SHA-1 is computed. Files in a folder that do not match are listed as
        unmatched; a named file that does not match is an error. Adding
        ``"."`` replaces the catalogue's rows, while other paths update them.
        The format is saved to ``config.yml`` and the state is staged.

        Args:
            paths (list[Path | str]): Files or folders, relative to the
                working directory, or ``"."`` for the whole worktree.
            encoding (bool): Apply the format's regex substitutions to each
                name before reading it.

        Returns:
            ParaFrame: The matched files' fields and paths, without checksums;
            ``attrs["unmatched"]`` lists the paths that did not match.

        Raises:
            ValueError: If the catalogue is remote, a path is a URL or a
                pattern, no filename format is set, or a path is outside the
                worktree, not a regular file, or a named file that does not
                match.
            FileNotFoundError: If a path does not exist.
            RuntimeError: If the repository has no worktree.
        '''
        # if the repository is a remote catalog, adding local paths is not allowed
        if is_remote_catalog(self.state):
            raise ValueError("Use a remote URL to update this catalog")
        # if the repository has no worktree, adding local paths is not possible
        if self.worktree is None:
            raise RuntimeError("cannot add files without a worktree")
        # ensure that the provided paths are local and not empty
        if not paths or any(
            "://" in str(path) or filename_fields(str(path))
            for path in paths
        ):
            raise ValueError("add_paths requires local file or directory paths")

        # parse the branch filename format for the repository
        try:
            fmt = branch_filename_format(self)
        # raise a ValueError if the branch filename does not have a valid format
        except RuntimeError as exc:
            raise ValueError(
                'No file pattern set. Run hm add "PATTERN" or '
                'hm set-config --fmt "PATTERN" first.'
            ) from exc

        # root is the absolute path to the repository's worktree
        root = Path(self.worktree).resolve()
        # base is the working directory for the repository
        base = working_directory_for_repo(self)
        # get the branch encodings if encoding is enabled
        encodings = branch_encodings(self) if encoding else None
        # find the encoding settings and parse format for the branch
        yaml_encodings, parse_fmt = ParaFrame._find_encoding_settings(
            fmt, encodings, encoding=encoding)
        parse_fmt = parse_fmt.lstrip("/")
        matched = {}
        unmatched = set()
        add_all = False

        for value in paths:
            # raw is the string representation of the path to be added
            raw = require_nonempty_string(str(value), label="add path")
            # if the raw path is ".", it represents the root of the repo's worktree
            if Path(raw) == Path("."):
                candidate = root
                add_all = True
            # otherwise, the candidate path is resolved relative to the base directory
            else:
                candidate = Path(os.path.normpath(base / raw))

            # check if the candidate path is within the repository's worktree
            try:
                relative = candidate.relative_to(root)
            except ValueError as exc:
                raise ValueError(
                    f"add path is outside the worktree: {raw!r}"
                ) from exc

            # full_path is the absolute path to the candidate within the worktree
            full_path = (
                root if relative == Path(".")
                else self._resolve_worktree_path(relative, label="add path"))
            # if the full path is a directory, iterate over all files within it
            if full_path.is_dir():
                files = iter_repository_files(full_path)
                named_file = False
            # if the path is a regular file, treat it as a single file to be added
            elif full_path.is_file():
                files = (full_path,)
                named_file = True
            # if the path does not exist, raise an error
            elif not full_path.exists():
                raise FileNotFoundError(f"add path not found: {raw!r}")
            # if the path exists but is neither a file nor a directory, raise an error
            else:
                raise ValueError(f"add path is not a regular file: {raw!r}")

            for path in files:
                # get the relative path of the file with respect to the repository root
                relative = path.relative_to(root).as_posix()
                # if the relative path has already been matched, skip it
                if relative in matched:
                    continue
                # if the path contains a dir separator, use the full relative path
                # otherwise, use just the file name
                target = relative if "/" in fmt else path.name
                # apply encoding transformations to the target if specified
                if encoding:
                    target = apply_regex_replacement(target, yaml_encodings)

                # read the field text the same way hm add PATTERN does
                named = literal_fields(parse_fmt, target)
                # if the target does not match the branch format, handle it accordingly
                if named is None:
                    # if the file was explicitly named and doesn't match, raise an error
                    if named_file:
                        raise ValueError(
                            f"file does not match branch format {fmt!r}: "
                            f"{relative!r}")
                    # add the unmatched relative path to the set of unmatched paths
                    unmatched.add(relative)
                # if the target matches the format, add it to the matched dictionary
                else:
                    matched[relative] = {
                        **named,
                        "path": relative,
                        "sha1": self.checksum(path)}

        pf = ParaFrame(
            [matched[path] for path in sorted(matched)],
            columns=["path", "sha1", *filename_fields(fmt)],
            base_path=root,
            encodings=encodings,
        )
        for column in pf.columns:
            if column not in {"path", "sha1"}:
                pf[column] = try_numeric_conversion(pf[column])
        # build the file table manifest based on the parsed files
        manifest = build_file_table(pf, fmt)
        # update the repository configuration with the current format
        set_config(self, fmt=fmt)

        # update the manifest in the repository state
        if add_all:
            self.state.replace(manifest)
        else:
            self.state.update(manifest)
        self.dothm.save_state(self.state)

        # return the result DataFrame without the "sha1" column
        result = pf.drop(columns=["sha1"], errors="ignore")
        # attach the list of unmatched paths as an attribute to the result DataFrame
        result.attrs["unmatched"] = sorted(unmatched)
        return result

    def set_config(
        self,
        *,
        fmt: Optional[str] = None,
        remote_name: Optional[str] = None,
        remote_url: Optional[str] = None,
        encoding_updates: Optional[Dict[str, str]] = None,
        remote_auth: Optional[str] = None,
        remote_backend: Optional[str] = None,
        remote_backend_options: Optional[dict] = None,
    ) -> dict:
        """
        Update repository configuration values, then save and stage them.

        Args:
            fmt (str, optional): Data format specification.
            remote_name (str, optional): Name of the data remote. With one remote
                it renames it, and sources that use the old name follow, unless
                ``remote_url`` is new as well: then it adds a remote. With
                several it selects one, or adds it when ``remote_url`` is given.
            remote_url (str, optional): URL of the data remote.
            remote_auth (str, optional): Local authentication profile name. An
                empty string removes the reference; None leaves it unchanged.
            remote_backend (str, optional): Registered data backend name. An
                empty string restores automatic selection; None leaves it
                unchanged, except that a new ``remote_url`` replaces a backend
                that was the automatic choice for the old URL with the one for
                the new URL.
            remote_backend_options (dict, optional): Backend-specific configuration.
            encoding_updates (dict[str, str], optional): Updates to encoding rules.
                Each rule applies to its named filename field.

        Returns:
            dict: Updated configuration dictionary. Its ``remote`` entry has
            the shape ``config.yml`` stores: absent without a remote, one
            mapping when ``set_config`` alone set the remote, and a list of
            mappings once ``add`` or a second remote wrote it.
            ``hallmark.repo.config.normalize_remotes`` reads every shape as
            a list.

        Raises:
            ValueError: If a value is invalid, or the new format does not suit the
                catalogue. ``RemoteConfigurationError``, a ``ValueError``, reports
                an invalid remote URL, profile name or backend.
        """
        set_config(
            self,
            fmt=fmt,
            remote_name=remote_name,
            remote_url=remote_url,
            encoding_updates=encoding_updates,
            remote_auth=remote_auth,
            remote_backend=remote_backend,
            remote_backend_options=remote_backend_options)
        self.dothm.save_state(self.state)
        return self.state.config


    def status(self) -> dict[str, object]:
        """
        Return repository status information. Includes staged changes,
        worktree modifications, deletions, and untracked files.

        Returns:
            dict[str, object]: Status summary with these keys:

            - ``branch`` (str | None): Current branch; None at a detached
              ``HEAD``.
            - ``commit`` (str | None): Short id of ``HEAD``; None before the
              first commit.
            - ``staged`` (dict): ``state`` lists changed files in ``.hm``;
              ``added``, ``modified`` and ``deleted`` list catalogue paths
              that differ from ``HEAD``.
            - ``worktree`` (dict): ``modified`` and ``deleted`` list tracked
              files that differ from the staged catalogue, plus changed
              ``.hm/`` files. For a remote catalogue, ``modified`` lists
              downloads edited in place.
            - ``untracked`` (list[str]): Worktree files the catalogue does not
              list.
            - ``remote_catalog`` (bool): Whether the catalogue is remote.
            - ``stale`` (list[str]): Downloads of a remote catalogue that
              hold another version than their row, newer or older, as after
              a checkout.
            - ``stale_stored`` (int): How many of those rows' files are in
              ``.hm/objects``, so ``hm download`` places them without a
              transfer.
        """
        staged_state = self.dothm.load_state(staged=True)
        head_state = load_head_state(self)
        head_map = file_versions_by_path(head_state)
        staged_map = file_versions_by_path(staged_state)

        if self.dothm.head.is_valid():
            changed_paths = {
                diff.a_path or diff.b_path
                for diff in self.dothm.index.diff("HEAD")
            }
        else:
            changed_paths = {
                path for path, stage in self.dothm.index.entries
            }

        state_changes = sorted(
            path for path in changed_paths
            if path and path != "versions.yml"
            and not path.startswith("versions/")
        )

        staged_added = sorted(path for path in staged_map if path not in head_map)
        staged_deleted = sorted(path for path in head_map if path not in staged_map)
        staged_modified = sorted(
            path for path in staged_map
            if path in head_map and staged_map[path] != head_map[path]
        )

        remote_catalog = is_remote_catalog(staged_state)
        worktree_modified: list[str] = []
        worktree_deleted: list[str] = []
        stale: list[str] = []
        stale_stored = 0
        staged_paths = set(staged_map)

        # If the repository has a worktree, check for modified and missing tracked files
        if self.worktree is not None:
            if not remote_catalog:
                worktree_modified, worktree_deleted = find_changed_and_missing_files(
                    self, staged_map
                )
            else:
                downloads = self._downloaded_rows(staged_state)
                worktree_modified = self._downloads_changed_in_place(downloads)
                stale, stale_stored = self._stale_downloads(downloads)
            worktree_root = Path(self.worktree)
            # generator that yields relative paths of all files in the worktree
            worktree_files = (full_path.relative_to(worktree_root).as_posix()
                              for full_path in iter_repository_files(worktree_root))
            # filter out staged paths from the worktree files
            untracked = sorted(path for path in worktree_files
                               if path not in staged_paths)
        else:
            untracked = []

        for diff in self.dothm.index.diff(None):
            path = diff.a_path or diff.b_path
            if not path or Path(path).parts[0] in {
                "objects", "versions", "versions.yml"
            }:
                continue
            if diff.deleted_file:
                worktree_deleted.append(f".hm/{path}")
            else:
                worktree_modified.append(f".hm/{path}")

        return {
            "branch": current_branch(self),
            "commit": current_commit(self),
            "staged": {
                "state": state_changes,
                "added": staged_added,
                "modified": staged_modified,
                "deleted": staged_deleted,
            },
            "worktree": {
                "modified": sorted(worktree_modified),
                "deleted": sorted(worktree_deleted),
            },
            "untracked": sorted(untracked),
            "stale": stale,
            "stale_stored": stale_stored,
            "remote_catalog": remote_catalog,
        }

    def stale_downloads(self) -> tuple[list[str], int]:
        """
        Return ``status``'s stale downloads without its other checks.

        hm checkout reports them after switching a remote catalog, without
        walking the worktree for untracked files.

        Returns:
            tuple[list[str], int]: ``status()["stale"]`` and
            ``status()["stale_stored"]``; empty for a local catalog.
        """
        state = self.dothm.load_state(staged=True)
        if self.worktree is None or not is_remote_catalog(state):
            return [], 0
        return self._stale_downloads(self._downloaded_rows(state))

    def _downloaded_rows(self, state) -> list[tuple[dict, Path]]:
        """
        Used by status and stale_downloads.
        Return each catalog row with a SHA-1, and its path in the worktree.

        Resolving the path is the costly part of checking a download, so the
        checks share it.
        """
        found = []
        for row in catalog_rows(state):
            if not row.get("sha1", ""):
                continue
            try:
                destination = resolve_path_in_root(
                    self.worktree, row["path"], label="downloaded path")
            except (ValueError, OSError):
                continue
            found.append((row, destination))
        return found

    def _downloads_changed_in_place(self, downloads) -> list[str]:
        """
        Used by status.
        List downloaded files whose object changed since it was stored.

        A download is a hard link to its object, so an in-place edit changes
        both. Only recorded stats are compared; nothing is hashed.
        """
        changed = []
        for row, destination in downloads:
            path, sha1 = row["path"], row["sha1"]
            if self.objects.is_linked(sha1, destination) and self.objects.changed(sha1):
                changed.append(path)
        return changed

    def _stale_downloads(self, downloads) -> tuple[list[str], int]:
        """
        Used by status and stale_downloads.
        List downloads that hold another version than their catalog row.

        A checkout of a remote catalog replaces only the files whose version
        is in .hm/objects; the rest keep the other branch's content until hm
        download replaces them. A file other than the row's object is stale
        when its size differs from the row's, or when it is a hard link to
        another stored object. Only stats are compared; nothing is hashed.

        Returns:
            tuple[list[str], int]: The stale paths, and how many of their
            rows' objects are in .hm/objects, to be placed without a transfer.
        """
        stale, stored = [], 0
        for row, _ in self._stale_rows(downloads):
            stale.append(row["path"])
            sha1 = row["sha1"]
            if self.objects.contains(sha1) and not self.objects.changed(sha1):
                stored += 1
        return sorted(stale), stored

    def _stale_rows(self, downloads, check_copies=False) -> list[tuple[dict, Path]]:
        """
        Used by _stale_downloads and _place_stored_downloads.
        Return the rows, with their paths, that _stale_downloads calls stale.
        """
        found, stored_inodes = [], None
        for row, destination in downloads:
            sha1 = row["sha1"]
            try:
                info = os.lstat(destination)
                linked = self.objects.is_linked(sha1, destination)
            except (ValueError, OSError):
                # No file, or a malformed SHA-1: nothing to compare.
                continue
            if not stat.S_ISREG(info.st_mode) or linked:
                continue
            size = row.get("size_bytes", "")
            if not size.isdecimal() or int(size) == info.st_size:
                # At the same size, only a link to another object tells.
                if info.st_nlink < 2:
                    if check_copies:
                        try:
                            if self.checksum(destination) != sha1:
                                found.append((row, destination))
                        except OSError:
                            pass
                    continue
                if stored_inodes is None:
                    stored_inodes = self.objects.by_inode()
                if (info.st_dev, info.st_ino) not in stored_inodes:
                    continue
            found.append((row, destination))
        return found

    def _place_stored_downloads(self) -> list[str]:
        """
        Used by checkout.
        Replace stale downloads with their rows' versions from .hm/objects.

        A file is replaced only where nothing is lost and nothing is
        transferred: it holds an unchanged stored object, and its row's
        object is stored too. A link names its object by inode; a copy,
        made where links are unavailable, is hashed. Any other file stays
        as it is, stale, for hm download.

        Returns:
            list[str]: The paths replaced, sorted; empty for a local catalog.
        """
        from ..remote.download import _listed_under_own_name

        if self.worktree is None or not is_remote_catalog(self.state):
            return []
        placed, stored_inodes, listings = [], None, {}
        downloads = self._downloaded_rows(self.state)
        for row, destination in self._stale_rows(downloads, check_copies=True):
            sha1 = row["sha1"]
            try:
                info = os.lstat(destination)
                held = None
                if info.st_nlink > 1:
                    if stored_inodes is None:
                        stored_inodes = self.objects.by_inode()
                    held = stored_inodes.get((info.st_dev, info.st_ino))
                if held is None:
                    held = self.checksum(destination)
                if (not self.objects.contains(held) or self.objects.changed(held)
                        or not _listed_under_own_name(destination, listings)
                        or not self.objects.verify(sha1)):
                    continue
                self.objects.materialize(sha1, destination, replace=True)
            except (ValueError, OSError):
                # The file stays; status still lists it as stale.
                continue
            placed.append(row["path"])
        return sorted(placed)

    def add(self, fmt: str, encoding: bool = False, *, filter=None,
            remote_fmt=None, auth=None, backend=None, backend_options=None,
            remote=None, source=None, prefix=None, server_checksum=None,
            on_duplicate=None, resort=None, prune=None,
            progress=False) -> ParaFrame:
        '''
        Stage local file metadata or discover a remote catalog without downloading.

        A remote URL adds or updates one source of the catalogue; see
        ``hallmark.remote.add.add_remote``.

        Args:
            fmt (string): Local filename format, "." to rescan, or remote URL.
            encoding (boolean): Apply local filename encoding rules.
            filter (string | list[string], optional): Remote path selection globs.
            remote_fmt (string | list, optional): Remote filename format for
                parameters, or a list of ``{"fmt", "db"}`` entries, one per
                ``--fmt``.
            auth (string, optional): Local profile for remote authentication.
            backend (string, optional): Registered data backend name.
            backend_options (dict, optional): Backend configuration.
            remote (string, optional): Data remote to use or create.
            source (string, optional): Catalogue source to update or create.
            prefix (string, optional): Local folder for the source's files.
            server_checksum (string, optional): Algorithm the server computes
                for files without a published checksum (SSH only).
            on_duplicate (string | callable, optional): What to do with paths
                another source already catalogs; see ``add_remote``.
            progress (boolean): Show remote discovery progress.
            resort (bool | str | callable, optional): When a remote add brings
                a new fmt, True sorts this source's sorted files again, "all"
                every source's, and False only sorts unsorted ones; see
                ``add_remote``.
            prune (bool | callable, optional): When files of the source are
                gone from the server, True removes them from the catalogue and
                False keeps them; see ``add_remote``.
        Returns:
            ParaFrame | pandas.DataFrame: For local files, a ParaFrame of their
            parameters without checksums. For a remote URL, the DataFrame
            ``add_remote`` returns, with its ``attrs``.
        '''
        if isinstance(fmt, str) and "://" in fmt:
            if encoding:
                raise ValueError("--regex is only supported for local data")
            return add_remote(self, fmt, fmt=remote_fmt, filter=filter, auth=auth,
                              backend=backend, backend_options=backend_options,
                              remote=remote, source=source, prefix=prefix,
                              server_checksum=server_checksum,
                              on_duplicate=on_duplicate, resort=resort,
                              prune=prune, progress=progress)
        if any(value is not None for value in
               (filter, remote_fmt, auth, backend, backend_options, remote,
                source, prefix, server_checksum, on_duplicate, resort, prune)):
            raise ValueError("Remote options require a remote URL")
        if is_remote_catalog(self.state):
            raise ValueError("Use a remote URL to update this catalog")
        if self.worktree is None:
            raise RuntimeError(
                "cannot add files in a bare repository without a worktree")

        # Normalize the format string to ensure it is a non-empty string
        fmt = require_nonempty_string(fmt, label="format")
        check_pattern_fields(fmt)
        validate_format_fields(fmt)
        # if the format string has no filename fields, treat it as a literal path
        if not filename_fields(fmt):
            # return early since there are no filename fields to parse
            return self.add_paths([fmt], encoding=encoding)
        pf = self._parse_local_files(fmt, encoding)

        # Compute checksums for all files in the ParaFrame in parallel
        self._calculate_file_checksums(pf)
        # Build the file table (manifest) from the ParaFrame using resolved format
        manifest = build_file_table(pf, fmt)

        # Update the repository configuration with the new format
        set_config(self, fmt=fmt)
        # Update the repository state with the new manifest
        self.state.update(manifest)
        # Save the updated repository state
        self.dothm.save_state(self.state)
        # Return the ParaFrame without the "sha1" column for display purposes
        return pf.drop(columns=["sha1"], errors="ignore")


    def commit(self, msg: str, allow_empty: bool = False) -> bool:
        """
        Commit the staged changes to the repository. Staged changes are those that have
        been added to the index but not yet committed.

        Args:
            msg (str): The commit message.
            allow_empty (bool): Whether to allow empty commits.

        Returns:
            bool: True if a commit was made, False otherwise.
        """
        msg = require_nonempty_string(msg, label="commit message")
        if current_branch(self) is None:
            raise RuntimeError(
                "You're not on a branch. Run hm branch <name> then "
                "hm checkout <name> to save changes.")
        if not all(self.dothm.effective_identity()):
            raise RuntimeError(
                'Set your name and email first: hm config user.name "..." '
                'and hm config user.email "..."')
        author, committer = self.dothm.commit_actors()
        changes = (
            self.dothm.index.diff("HEAD")
            if self.dothm.head.is_valid() else self.dothm.index.entries
        )
        if not allow_empty and not changes:
            return False

        staged_state = self.dothm.load_state(staged=True)
        if is_remote_catalog(staged_state) or staged_state.data.empty:
            self.dothm.index.commit(msg, author=author, committer=committer)
            return True

        current_fmt = single_data_format(staged_state.config)
        head_state = load_head_state(self)
        head_fmt = single_data_format(head_state.config)
        head_entries = set()

        if head_fmt == current_fmt:
            head_entries = {
                (relative_path, checksum.lower())
                for relative_path, checksum
                in iter_manifest_entries(head_state, fmt=head_fmt)
            }

        files_to_store = []
        for relative_path, checksum in iter_manifest_entries(
            staged_state, fmt=current_fmt
        ):
            expected_sha1 = checksum.lower()
            if (
                (relative_path, expected_sha1) not in head_entries
                or not self.objects.contains(expected_sha1)
            ):
                full_path = self._resolve_worktree_path(
                    relative_path, label="tracked path"
                )
                files_to_store.append((full_path, expected_sha1))

        actual_checksum_by_path = self.checksum_many(
            [path for path, _ in files_to_store]
        )
        for path, expected_sha1 in files_to_store:
            self.objects.store(
                path, expected_sha1,
                actual_sha1=actual_checksum_by_path[path],
            )

        self.dothm.index.commit(msg, author=author, committer=committer)
        return True

    def restore_staged(self, paths: list[str]) -> None:
        """
        Unstage paths, leaving the worktree, ``.hm/config.yml`` and
        ``.hm/meta.yml`` as they are. The TSVs in ``.hm`` are written again
        from what stays staged, since hm reads them from there alone.

        A dataset path returns its catalogue rows to ``HEAD``, and a folder
        selects every row beneath it. A path inside ``.hm``, such as
        ``.hm/config.yml``, unstages that file; ``"."`` or ``.hm`` unstages
        everything.

        Args:
            paths (list[str]): Paths relative to the working directory.

        Raises:
            ValueError: If no paths are given, a path is outside the worktree or
                inside ``.hm/objects``, or a path matches nothing staged or
                committed.
        """
        if not paths:
            raise ValueError("Usage: hm restore --staged <path> [<path> ...]")

        root = (
            Path(self.worktree).resolve()
            if self.worktree is not None else self.dothm.path.resolve().parent
        )
        base = Path.cwd().resolve()
        if not base.is_relative_to(root):
            base = root

        files, rows = [], []
        for value in paths:
            raw = require_nonempty_string(str(value), label="restore path")
            candidate = root if Path(raw) == Path(".") else Path(
                os.path.normpath(base / raw)
            )
            if not candidate.is_relative_to(root):
                raise ValueError(
                    f"restore path is outside the worktree: {raw!r}"
                )

            if candidate in (root, self.dothm.path):
                files.append(".")
            elif candidate.is_relative_to(self.dothm.path):
                relative = candidate.relative_to(self.dothm.path)
                relative = validate_relative_path(
                    relative, label="restore path"
                )
                if relative.parts[0] in {
                    "objects", "versions", "versions.yml"
                }:
                    raise ValueError(
                        "Use dataset paths to restore file versions"
                    )
                files.append(relative.as_posix())
            else:
                rows.append(validate_relative_path(
                    candidate.relative_to(root), label="restore path"
                ).as_posix())

        self.dothm.restore_index(files, rows)
        self.state = self.dothm.load_state()

    def log(self) -> str:
        '''
        Return commit history log.

        Returns:
            string: Git log output, or an empty string if no valid HEAD exists.
        '''
        if not self.dothm.head.is_valid():
            return ""
        return self.dothm.git.log()

    def branches(self) -> dict[str, object]:
        '''
        List repository branches.

        Returns:
            dictionary[string, object]: Dictionary containing:
                - ``current`` (string): Active branch name
                - ``names``: All branch names
        '''
        current = current_branch(self)
        names = sorted(head.name for head in self.dothm.heads)
        detached_at = None if current is not None else current_commit(self)
        return {
            "current": current,
            "names": names,
            "detached_at": detached_at}

    def set_identity(
        self,
        name: Optional[str] = None,
        email: Optional[str] = None,
    ) -> None:
        '''
        Save the commit author name and email for this repository only.

        Args:
            name (string | None): Author name to store, if given.
            email (string | None): Author email to store, if given.
        '''
        self.dothm.set_identity(name=name, email=email)

    def identity(self) -> Tuple[Optional[str], Optional[str]]:
        '''
        Return the commit author name and email set for this repository.

        Returns:
            tuple[string | None, string | None]: The stored name and email,
            each ``None`` when it has not been set for this repository.
        '''
        return self.dothm.identity()

    def effective_identity(self) -> Tuple[Optional[str], Optional[str]]:
        '''
        Return the commit author name and email git will actually sign with.

        GIT_AUTHOR_NAME and GIT_AUTHOR_EMAIL take precedence, as in git, then
        values stored for this repository, then the user's global and system
        git configuration.

        Returns:
            tuple[string | None, string | None]: The resolved name and email,
            each ``None`` when it is not configured at any level.
        '''
        return self.dothm.effective_identity()

    def create_branch(self, name: str) -> str:
        '''
        Create a branch at the current commit without switching to it.

        Args:
            name (string): Name for the new branch.
        Returns:
            string: The created branch name.
        Raises:
            ValueError: If the repository has no commits, the name is
                invalid, or a branch of that name already exists.
        '''
        return create_branch(self, name)

    def checkout(self, target_branch: str) -> bool:
        '''
        Switch to a different branch or commit. Raises ValueError if the
        branch name is invalid. Raises CheckoutError if the working directory
        is not clean or checkout can't be completed safely.

        Tracked local files are rewritten from the target's state. A remote
        catalog's checkout replaces each download that holds another version
        with its row's version where .hm/objects has it, and lists those paths
        in ``checkout_placed``. A version never downloaded here is not
        fetched: its file stays, listed in ``status()["stale"]`` until
        ``download`` replaces it. Where downloads are copies rather than links,
        as on Windows, checkout hashes a copy of the same size as its row to
        tell its version. ``status()`` does not hash it, so a copy that
        checkout could not replace is not listed as stale; ``download``
        hashes it and puts the row's version back.

        Args:
            target_branch (string): Branch to switch to.
        Returns:
            boolean: True if checkout succeeds; False if ``target_branch`` is
            the current branch, which changes nothing.
        Raises:
            CheckoutError: If the checkout cannot be completed safely.
        '''
        self.checkout_placed = []
        return checkout(self, target_branch)

    def remove_worktree(
        self,
        path: Union[Path, str],
        force: bool = False,
    ) -> bool:
        '''
        Remove a linked worktree and delete its data directory.

        Args:
            path (Path | string): The worktree to remove.
            force (boolean): Remove the worktree even when it holds
                uncommitted or untracked files.
        Returns:
            boolean: True if the worktree was removed.
        Raises:
            ValueError: If the path is the current or the main worktree.
            FileNotFoundError: If the path is not a hallmark worktree.
            RuntimeError: If the worktree is not clean and ``force`` is not
                set, or if git fails to remove it.
        '''
        return remove_worktree(self, path, force=force)

    def prune_worktrees(self) -> List[str]:
        '''
        Drop records of worktrees whose directories no longer exist.

        Returns:
            list[string]: The ``.hm`` paths whose records were dropped.
        '''
        return prune_worktrees(self)

    def list_worktrees(self) -> List[Dict[str, object]]:
        '''
        List the worktrees linked to this repository.

        Each entry maps ``dothm`` to the ``.hm`` directory git tracks,
        ``path`` to the hallmark worktree it backs (``None`` for a bare
        repository with no data directory), ``branch`` to the checked-out
        branch (``None`` when detached), and ``current`` to whether it is
        the active worktree.

        Returns:
            list[dictionary[string, object]]: One entry per linked worktree.
        '''
        return list_worktrees(self)

    def add_worktree(
        self,
        target_branch: str,
        path: Optional[Union[Path, str]] = None,
    ) -> bool:
        '''
        Create or link a new worktree for a branch. Raises ValueError if branch name
        is invalid.
        Raises RuntimeError if called in a bare repository or worktree creation fails.

        Local files are restored as writable copies. A remote catalogue's files
        whose content is in ``.hm/objects`` are linked read-only, as downloads
        are; the rest wait for ``hm download`` in the new worktree. Running it
        again finishes a worktree an interrupted call left incomplete.

        Args:
            target_branch (string): Name of the branch to attach.
            path (Path | string | None): Destination for the new worktree. When
                omitted, a sibling directory named after the branch is used.
        Returns:
            boolean: True if the worktree was successfully created.
        '''
        return add_worktree(self, target_branch, path=path)
