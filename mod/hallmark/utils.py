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
Helpers shared across Hallmark: checksums, safe relative paths, YAML and
atomic file writes, and the conversion of filename field values.
"""

from __future__ import annotations
import errno
import re
import hashlib
import os
import tempfile
import yaml
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from string import Formatter
import pandas as pd
import parse

# map checksum algorithms to their expected lengths in hexadecimal characters.
CHECKSUM_LENGTHS = {"md5": 32, "sha1": 40, "sha256": 64, "sha512": 128}
# create a tuple of supported checksum algorithms from the keys of CHECKSUM_LENGTHS.
CHECKSUM_ALGORITHMS = tuple(CHECKSUM_LENGTHS)
# sort by their expected lengths in descending order to prioritize stronger algorithms.
CHECKSUM_ALGORITHMS_BY_STRENGTH = tuple(
    sorted(CHECKSUM_ALGORITHMS, key=CHECKSUM_LENGTHS.__getitem__, reverse=True))
# create a frozenset of supported checksum algorithms for efficient membership testing.
SUPPORTED_CHECKSUM_ALGORITHMS = frozenset(CHECKSUM_ALGORITHMS)


def infer_checksum_algorithm(digest) -> str | None:
    """
    Return the algorithm a hexadecimal digest's length identifies, or None.

    Each supported algorithm has its own digest length, so a digest published
    without its algorithm, as in a plain ``checksums.txt``, still names it.

    Args:
        digest: Hexadecimal digest.

    Returns:
        str | None: ``md5``, ``sha1``, ``sha256`` or ``sha512``; None when the
        value is not a hexadecimal digest of one of those lengths.
    """
    text = str(digest).strip().lower()
    for algorithm, length in CHECKSUM_LENGTHS.items():
        if len(text) == length and is_valid_checksum(algorithm, text):
            return algorithm
    return None


# remote request timeout settings for network operations (connect timeout, read timeout)
REMOTE_REQUEST_TIMEOUT = (10, 30)
# define a frozenset of internal repo names that should be ignored during processing.
REPOSITORY_INTERNAL_NAMES = frozenset({".git", ".hm"})
# Folders in which a checkout stages files and keeps the originals it moves.
CHECKOUT_PREFIX = ".hallmark-checkout-"
# add_worktree keeps this file in a new worktree until every file is placed.
INCOMPLETE_WORKTREE_MARKER = ".hallmark-worktree-incomplete"
# define a default chunk size for file I/O operations (1 MB).
FILE_IO_CHUNK_SIZE = 1024 * 1024


class SymlinkPathError(ValueError):
    """Raised when a contained path crosses a symbolic link."""


def as_list_of_dicts(value) -> list | None:
    """
    Used in remote.download by _config_section_entries.
    Coerce a config value into list form: a dict becomes a single-item list, and a
    list is returned as-is (unfiltered, elements not checked). Returns None if value
    is neither a dict nor a list.

    Args:
        value: The value to coerce.

    Returns:
        A list if value was a dict or list, otherwise None.
    """
    if isinstance(value, dict):
        return [value]
    if isinstance(value, list):
        return value
    return None


def string_or_none(value) -> str | None:
    """
    Used in repo.manifest by build_file_table.
    Convert a value to string, handling None and NaN values.

    Args:
        value: The value to convert.

    Returns:
        The string representation of the value, or None if the value is None or NaN.
    """
    if value is None:
        return None
    # if the value is a scalar and is NaN, return None
    if pd.api.types.is_scalar(value) and pd.isna(value):
        return None
    # if the value is a float and is an integer, return it as an integer string
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    # otherwise, return the string representation of the value
    return str(value)


def is_valid_checksum(
    algorithm: str,
    checksum: str,
    *,
    allow_unknown_algorithm: bool = False,
    ) -> bool:
    """
    Used wherever a digest is read: remote.add, remote.discovery,
    remote.download, remote.plan, repo.objects and the SSH and WebDAV backends.
    Validate a checksum against its expected length for the given algorithm.

    Args:
        algorithm: The checksum algorithm (e.g., "md5", "sha1", "sha256", "sha512").
        checksum: The checksum string to validate.
        allow_unknown_algorithm: If True, allows unknown algorithms to pass validation.

    Returns:
        True if the checksum is valid for the given algorithm, False otherwise.
    """
    # Validate a checksum against its expected length for the given algorithm.
    if not isinstance(algorithm, str) or not isinstance(checksum, str):
        # If either the algorithm or checksum is not a string, return False.
        return False

    normalized_algorithm = algorithm.strip().lower()
    normalized_checksum = checksum.strip()
    # Check if the normalized algorithm is in the set of supported algorithms.
    if re.fullmatch(r"[0-9a-f]+", normalized_checksum, re.IGNORECASE) is None:
        return False

    expected_length = CHECKSUM_LENGTHS.get(normalized_algorithm)
    # If the algorithm is not recognized, return the value of allow_unknown_algorithm.
    if expected_length is None:
        return allow_unknown_algorithm

    # if all checks pass, return True if the length matches the expected length.
    return len(normalized_checksum) == expected_length


def calculate_file_checksum(
    path: Path,
    algorithm: str = "sha1",
    chunk_size: int = FILE_IO_CHUNK_SIZE,
    ) -> str:
    """
    Used in repo.objects by _calculate_sha1.
    Compute a file checksum using streaming reads.

    Uses hashlib.file_digest when available and retains compatibility
    with Python versions before 3.11.

    Args:
        path:       Path to the file.
        algorithm:  Checksum algorithm to use (default: "sha1").
        chunk_size: Size of chunks to read at a time (default: 1 MB).

    Returns:
        The hexadecimal checksum string.
    """
    path = Path(path)
    # Normalize the algorithm name to lowercase and strip whitespace.
    algorithm = str(algorithm).strip().lower()
    # try to use the built-in file_digest method if available (Python 3.11+)
    try:
        with path.open("rb") as handle:
            return hashlib.file_digest(handle, algorithm).hexdigest()
    # if file_digest not available (Python < 3.11), fall back to manual chunked reading
    except AttributeError:
        # hashlib.new() will raise a ValueError if the algorithm is not supported
        digest = hashlib.new(algorithm)
        with path.open("rb") as handle:
            # read the file in chunks to avoid loading the entire file into memory
            while True:
                block = handle.read(chunk_size)
                if not block:
                    break
                digest.update(block)
        # return the hexadecimal digest of the file's contents
        return digest.hexdigest()


def calculate_file_checksums(path: Path, algorithms,
                             chunk_size: int = FILE_IO_CHUNK_SIZE) -> dict:
    """
    Compute several checksums of a file in one streaming pass.

    Args:
        path: Path to the file.
        algorithms: Checksum algorithm names, such as ``("sha1", "sha256")``.
        chunk_size: Size of chunks to read at a time (default: 1 MB).

    Returns:
        dict[str, str]: Hexadecimal digest for each requested algorithm.

    Raises:
        ValueError: If an algorithm is not supported by hashlib.
    """
    digests = {name: hashlib.new(name) for name in
               {str(algorithm).strip().lower() for algorithm in algorithms}}
    with Path(path).open("rb") as handle:
        while True:
            block = handle.read(chunk_size)
            if not block:
                break
            for digest in digests.values():
                digest.update(block)
    return {name: digest.hexdigest() for name, digest in digests.items()}


# Filesystems that cannot hard-link a file report these errors.
NO_HARD_LINK_ERRORS = {errno.EPERM, errno.EXDEV, errno.EMLINK, errno.ENOSYS,
                  errno.ENOTSUP, errno.EOPNOTSUPP}


def publish_no_overwrite(source: Path, target: Path) -> None:
    """
    Give a finished file its final name, failing if that name exists.

    The file appears under the final name complete or not at all. A hard
    link refuses an existing target atomically and leaves ``source`` in
    place for the caller to remove. Filesystems without hard links fall back
    to a rename after checking the target, which a concurrent writer could
    still race.

    Args:
        source: Finished temporary file in the target's directory.
        target: Final path.

    Raises:
        FileExistsError: If ``target`` already exists.
    """
    try:
        os.link(source, target)
    except FileExistsError:
        raise
    except OSError as exc:
        if exc.errno not in NO_HARD_LINK_ERRORS:
            raise
        if os.path.lexists(target):
            raise FileExistsError(errno.EEXIST, "File exists", str(target)) from None
        os.replace(source, target)


@contextmanager
def use_working_directory(path):
    '''
    Temporarily change the working directory within a context.

    Args:
        path (Path | str): Directory to switch to while inside the context.
    '''
    old = os.getcwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(old)


# use contextmanager to create a temporary file path for atomic writes
@contextmanager
def replace_file_on_success(path: Path, *, suffix: str = ".tmp", overwrite=True):
    """
    Used in repo.dothm by write_yaml and write_tsv, and repo.objects by
    _copy_and_verify_file and _record_stat.
    Context manager that yields a temporary file path for atomic writes.
    The temporary file is created in the same directory as the target path
    and is replaced with the target path upon successful completion.

    Args:
        path: Path to the target file.
        suffix: Suffix for the temporary file (default: ".tmp").
        overwrite: Replace an existing target if True, otherwise fail if it exists.

    Yields:
        A temporary Path object for writing.
    """
    path = Path(path)
    # create a temporary file in the same directory as the target path
    file_descriptor, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=suffix,
        dir=path.parent)
    # close the file descriptor immediately; we only need the path for writing later
    os.close(file_descriptor)
    temp_path = Path(temp_name)

    # try to yield the temporary path for writing
    try:
        yield temp_path
        # replace the target path with the temporary file atomically
        if overwrite:
            temp_path.replace(path)
        else:
            publish_no_overwrite(temp_path, path)
    # always clean up the temporary file if an exception occurs or after replacement
    finally:
        temp_path.unlink(missing_ok=True)


def load_yaml(source):
    """
    Used in repo.dothm by load_state.
    Load YAML from text or a readable stream.
    Empty YAML documents are represented consistently as an empty
    dictionary.

    Args:
        source: A string or a file-like object containing YAML content.

    Returns:
        A dictionary representing the loaded YAML content,
        or an empty dictionary if the content is empty.
    """
    # safely load YAML content from a string or file-like object into a dictionary
    loaded = yaml.safe_load(source)
    if loaded is None:
        return {}
    # if the loaded content is not a dictionary, raise a ValueError
    if not isinstance(loaded, dict):
        raise ValueError("YAML document must contain a mapping")

    return loaded


def load_yaml_file(path: Path):
    """
    Used in repo.dothm by read_yaml.
    Load YAML from a file, returning an empty dictionary for empty files.

    Args:
        path: Path to the YAML file.
    Returns:
        Result from load_yaml, which is a dictionary or an empty dictionary.
    """
    # use safe_load to parse the YAML content from a file into a Python dictionary
    with Path(path).open("r", encoding="utf-8") as handle:
        return load_yaml(handle)


def require_nonempty_string(
    value,
    *,
    label: str,
    exception_type=ValueError
    ) -> str:
    """
    Used in remote.download by _select_download_items, repo by
    _validate_branch_name, add, and commit, repo.config by normalize_remotes,
    branch_filename_format, and set_config.
    Normalize a string by stripping whitespace and ensuring it is non-empty.

    Args:
        value: The string to normalize.
        label: A label for the string, used in error messages.
        exception_type: The type of exception to raise if the string is invalid.

    Returns:
        The normalized string with leading and trailing whitespace removed.
    """
    # raise an exception if the value is not a string or is empty
    if not isinstance(value, str) or not value.strip():
        raise exception_type(f"{label} must be a non-empty string")
    # if the value is valid, return the stripped string
    return value.strip()


def iter_repository_files(root: Path):
    """
    Used in repo by status.
    Iterate over all files in a repository, excluding internal directories
    and the folders of a checkout.

    Args:
        root: Path to the root of the repository.

    Yields:
        Paths to all regular files in the repository, excluding internal directories.
    """
    root = Path(root)
    # for each directory, subdirectory, and file in the repository, yield file paths
    for current, directory_names, file_names in os.walk(root):
        # directory_names is modified in place to skip internal repository directories
        directory_names[:] = [
            name
            for name in directory_names
            if name.lower() not in REPOSITORY_INTERNAL_NAMES
            and not name.startswith(CHECKOUT_PREFIX)]
        # get the current path as a Path object for easier file path manipulation
        current_path = Path(current)
        for file_name in file_names:
            # skip files that are internal to the repository (e.g., .git, .hm)
            if (file_name.lower() in REPOSITORY_INTERNAL_NAMES
                    or file_name == INCOMPLETE_WORKTREE_MARKER):
                continue
            file_path = current_path / file_name
            # only yield file path if its a regular file or symlink (not a directory)
            if file_path.is_file() and not file_path.is_symlink():
                # yield the file path for further processing
                yield file_path


def find_encoding_for_format(fmt, encodings):
    """
    Used in paraframe by _find_encoding_settings.
    Find the encoding spec for a given format string.

    Args:
        fmt:       Format string to look up.
        encodings: The ``encodings`` list from ``State`` (i.e., the contents
                   of ``config.yml``).

    Returns:
        The matching spec dict, or ``None`` if not found.
    """
    for spec in encodings:
        if spec.get("fmt") == fmt:
            return spec
    return None


def apply_regex_replacement(value, yaml_encodings):
    """
    Used in paraframe by parse.
    Apply regex substitution defined in an encoding spec.

    Args:
        value:          Format string / file path to transform.
        yaml_encodings: A single encoding spec dict (one entry from the
                        ``data`` list in ``hallmark.yml``), or ``None``.

    Returns:
        The transformed string, or the original string if no regex is
        defined in the encoding spec or if ``yaml_encodings`` is ``None``.
    """
    if yaml_encodings is None:
        return value

    enc = yaml_encodings.get("encoding")
    if not enc:
        return value

    fmt = yaml_encodings["fmt"].lstrip("/")
    match = parse.parse(literal_format(fmt), value, case_sensitive=True)
    if match is None:
        return value

    unnamed = list(match.fixed)
    new_value = ""
    for literal, field, _, _ in Formatter().parse(fmt):
        new_value += literal
        if field is None:
            continue
        if field in match.named:
            text = match.named[field]
        else:
            text = unnamed.pop(0)
        rule = enc.get(field)
        if rule:
            text = re.sub(rule, r"-\1", text)
        new_value += text
    return new_value


def try_numeric_conversion(series):
    """
    Used in paraframe by parse.
    Attempt to convert a pandas Series to numeric.

    Converts the series to numeric iff:
      1. All values are numeric
      2. Converting back to string matches the original values to avoid
         unintended conversions (e.g., "001" -> 1)

    Args:
        series: A pandas Series of strings to attempt conversion on.

    Returns:
        The converted numeric Series if both conditions are met,
        otherwise returns original series.
    """
    # replace unconvertible values with NaN
    converted = pd.to_numeric(series, errors="coerce")
    # if any values were unconvertible, return original series
    if converted.isna().any():
        return series
    if converted.isin([float("inf"), float("-inf")]).any():
        return series
    # if converting back to str doesn't match original, return original series
    # prevents unintended conversions like "001" -> 1
    # check each pair of converted and original values
    for numeric_val, original_val in zip(converted, series):
        if str(int(numeric_val)) == str(original_val):
            continue
        if str(numeric_val) != str(original_val):
            return series
    return converted


def convert_format_value(value: str, spec: str):
    """
    Used in repo.config by row_to_path
    Convert a value according to a format specification.

    Args:
        value (str): Value to convert.
        spec (str): Format specification.

    Returns:
        The converted value.
    """
    if not spec:
        return value
    if spec.endswith("d"):
        return int(float(value))
    if spec[-1] in {"f", "F", "g", "G", "e", "E"}:
        return float(value)
    return value


def validate_format_fields(fmt: str, *, positional: bool = False) -> None:
    """
    Used in paraframe by glob_search and in repo by Repo.add.
    Refuse format fields that cannot be read back from a file name.

    Each field must be a name such as ``{run}``, with an optional spec such
    as ``{doy:03d}``, because its value is stored under that name.

    Args:
        fmt (str): Format string.
        positional (bool): Whether positional values fill ``{}`` and ``{0}``.

    Raises:
        ValueError: If a field is empty or numbered without positional values,
            is not an identifier, converts its value, or nests a field in its
            spec.
    """
    for _, name, spec, conversion in Formatter().parse(fmt):
        if name is None:
            continue
        unnamed = name == "" or name.isdigit()
        if unnamed and not positional:
            field = "an empty field" if name == "" else f"the field {{{name}}}"
            raise ValueError(
                f"Format fields need names, as in {{run}}; {fmt!r} has {field}")
        if not unnamed and not name.isidentifier():
            raise ValueError(
                "Format field names must be identifiers, as in {run_id}; "
                f"{fmt!r} has {{{name}}}")
        if conversion is not None:
            raise ValueError(
                f"Format fields cannot convert values; {fmt!r} has "
                f"{{{name}!{conversion}}}")
        if "{" in spec or "}" in spec:
            raise ValueError(
                f"Format specs cannot contain fields; {fmt!r} has "
                f"{{{name}:{spec}}}")


def literal_format(fmt: str) -> str:
    """
    Return a filename format without its format specs.

    Field values are stored as the text the filename holds, so ``005`` in
    ``x_{doy:03d}.h5`` stays ``005``, as ``hm add PATTERN`` records it.
    A name is read with this format before its encoding rules are applied,
    when a typed field may not fit yet.

    Args:
        fmt (str): Format string, possibly with specs such as ``{doy:03d}``.

    Returns:
        str: The same format with every ``{name:spec}`` reduced to ``{name}``.
    """
    parts = []
    for literal, field_name, _, _ in Formatter().parse(fmt):
        parts.append(literal.replace("{", "{{").replace("}", "}}"))
        if field_name is not None:
            parts.append("{" + field_name + "}")
    return "".join(parts)


def literal_fields(fmt: str, target: str):
    """
    Return the field text of a name that matches ``fmt``, or None.

    Args:
        fmt (str): Format string with optional specs, used to validate.
        target (str): Name or relative path to parse.

    Returns:
        dict[str, str] | None: Each field's text as it appears in ``target``,
        unconverted; None if ``target`` does not match. Matching is
        case-sensitive.
    """
    match = parse.parse(fmt, target, case_sensitive=True)
    if match is None:
        return None
    fields = {}
    for name in match.named:
        start, end = match.spans[name]
        fields[name] = target[start:end]
    return fields


def names_repository_metadata(path) -> bool:
    """
    Return whether any segment of a relative path is ``.hm`` or ``.git``.

    Case is ignored, as on macOS and Windows filesystems, so ``data/.Git``
    counts too. Every check for repository metadata in paths uses this.

    Args:
        path: Relative path with ``/`` separators.

    Returns:
        bool: True if a segment names repository metadata.
    """
    return any(part.lower() in REPOSITORY_INTERNAL_NAMES
               for part in str(path).split("/"))


def validate_relative_path(value, *, label: str = "path") -> Path:
    """
    Used in repo.config by row_to_path, transport.base by validate_remote_path,
    repo.dothm by save_state, repo.manifest by build_file_table, repo by
    restore_staged, and here by resolve_path_in_root and validate_path_name.
    Validate that a given path is a safe relative path.

    Args:
        value: The path to validate.
        label (str): Label for error messages.

    Returns:
        Path: The validated relative path.

    Raises:
        ValueError: If the path is empty, absolute, traverses through a
            parent directory, uses Windows separators, or targets repository metadata.
    """
    # raw path is the string representation of the input value
    raw_path = str(value)
    # check if the raw path is empty or just a dot (current directory)
    if not raw_path or raw_path == ".":
        raise ValueError(f"{label} cannot be empty")
    # check if the raw path contains a null byte, which is invalid
    if "\x00" in raw_path:
        raise ValueError(f"{label} contains a null byte")
    # check if the raw path contains backslashes, which are not allowed
    if "\\" in raw_path:
        raise ValueError(
            f"{label} must use '/' separators: {raw_path!r}")

    # create Path and PureWindowsPath objects for further validation
    path = Path(raw_path)
    # PureWindowsPath used to check for Windows-style absolute paths and drive letters
    windows_path = PureWindowsPath(raw_path)
    # if the path is absolute, has a drive letter, or contains ".." components
    if (
        path.is_absolute()
        or windows_path.is_absolute()
        or bool(windows_path.drive)
        or ".." in path.parts):
        # invalid path: raise ValueError indicating it must be a safe relative path
        raise ValueError(
            f"{label} must be a safe relative path: {raw_path!r}")
    # A .hm or .git folder at any depth would plant repository metadata.
    if names_repository_metadata(raw_path):
        # raise ValueError to prevent targeting repository metadata
        raise ValueError(
            f"{label} cannot target repository metadata: {raw_path!r}")

    # if the checks pass, return the validated Path object
    return path


def resolve_path_in_root(root, value, *, label: str = "path") -> Path:
    """
    Used in remote.download by _check_existing_files and _place_from_store,
    remote.add by _exists_in, repo by _resolve_worktree_path and
    _downloads_changed_in_place, repo.branches by add_worktree, and
    repo.changes by find_changed_and_missing_files.
    Resolve a relative path beneath root, refusing any symbolic link on the way.

    Args:
        root: The root directory under which the path must be contained.
        value: The relative path to resolve.
        label (str): Label for error messages.

    Returns:
        Path: The resolved path within the root directory.

    Raises:
        ValueError: If the path is unsafe or resolves outside root.
        SymlinkPathError: If the path crosses a symbolic link.
    """
    root_path = Path(root).expanduser().resolve()
    # validate the input value to ensure it is a safe relative path
    relative_path = validate_relative_path(value, label=label)
    current = root_path
    # iterate through each part of the relative path to check for symlinks
    for part in relative_path.parts:
        # update the current path by appending the next part
        current = current / part
        # if the current path is a symbolic link, raise a ValueError
        if current.is_symlink():
            raise SymlinkPathError(
                f"{label} cannot pass through a symbolic link: {current}")

    # candidate is the full path obtained by joining the root path and the relative path
    candidate = root_path / relative_path
    # resolve the candidate path without strict checking to avoid exceptions
    resolved_candidate = candidate.resolve(strict=False)
    # check if the resolved candidate path is contained within the root path
    try:
        resolved_candidate.relative_to(root_path)
    # if the resolved candidate path is not contained within the root path
    except ValueError as exc:
        # raise a ValueError indicating that the path resolves outside its root
        raise ValueError(
            f"{label} resolves outside its root: {relative_path!s}") from exc

    # if all checks pass, return the candidate path
    return candidate


def validate_path_name(value, *, label: str = "name") -> str:
    """
    Used in repo.dothm by _storage_path and repo.config by validate_tsv_filename.
    Validate a value that must be exactly one filesystem path component.

    Args:
        value: The path component to validate.
        label (str): Label for error messages.

    Returns:
        str: The validated path component.

    Raises:
        ValueError: If the path component is invalid.
    """
    # validate that the input value is a string or Path object
    if not isinstance(value, (str, Path)):
        raise ValueError(f"{label} must be a string")

    raw_value = str(value).strip()
    # if there is a backslash in the raw value, raise an error
    if "/" in raw_value:
        raise ValueError(
            f"{label} must be a single path component: {raw_value!r}")

    # validate the raw value to ensure it is a safe relative path
    path = validate_relative_path(raw_value, label=label)
    # if the path does not consist of exactly one component, raise an error
    if len(path.parts) != 1:
        raise ValueError(
            f"{label} must be a single path component: {raw_value!r}")

    # if all checks pass, return the single path component as a string
    return path.name