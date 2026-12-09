from pathlib import Path
from urllib.parse import urlsplit

import git
import pytest
import requests

from hallmark import ParaFrame, Repo
from hallmark.repo.dothm import Dothm
from hallmark.repo.state import State
from hallmark.remote.download import _select_remote_config, execute_download_plan
from hallmark.remote.plan import DownloadItem, DownloadPlan
from http_server import DatasetHTTPServer


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    """Keep each phase's report on the test so fixtures can see whether it failed."""
    outcome = yield
    report = outcome.get_result()
    setattr(item, f"report_{report.when}", report)


@pytest.fixture
def without_configured_identity(tmp_path, monkeypatch):
    """
    Point the git configuration at an empty home directory and clear the identity
    variables a shell may set, so a test can exercise what happens when no author
    is configured at any level. GitPython resolves the global configuration
    through the home directory, not GIT_CONFIG_GLOBAL.
    Args:
        tmp_path: pytest fixture that provides a temporary directory for the test.
        monkeypatch: pytest fixture for temporarily modifying environment variables.
    Returns:
        Path: the empty home directory, for tests that need to write into it.
    """
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    for name in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL",
                 "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
        monkeypatch.delenv(name, raising=False)
    return home


@pytest.fixture(autouse=True)
def configure_commit_identity(monkeypatch):
    """
    Give every repository created during a test a commit author, the way a developer
    machine or CI runner would. Tests that exercise the missing-identity behaviour
    create their repositories outside this patch or clear the values themselves.
    Args:
        monkeypatch: pytest fixture for temporarily modifying attributes.
    """
    original_init = Dothm.init

    def init_with_identity(*args, **kwargs):
        dothm = original_init(*args, **kwargs)
        dothm.set_identity("Hallmark Tests", "tests@example.invalid")
        return dothm

    monkeypatch.setattr(Dothm, "init", init_with_identity)


def init_as_older_hm(path):
    """
    Return a repository as ``hm init`` made it before v0.3.0: the first commit
    holds only ``README.md``, and the empty catalogue is staged, not committed.
    Args:
        path: Worktree folder of the new repository.
    """
    dothm_path = Path(path) / ".hm"
    first = git.Repo.init(dothm_path, initial_branch="main")
    (dothm_path / "README.md").write_text("# Local `.hm` Repository\n",
                                          encoding="utf-8")
    first.index.add(["README.md"])
    first.index.commit("Initial commit: local `.hm` repository")
    first.close()
    # the branch exists, so this adds nothing but the identity of the tests
    dothm = Dothm.init(dothm_path)
    (dothm.path / "config.yml").write_text(Dothm.config_template(),
                                           encoding="utf-8")
    dothm.write_yaml({}, "meta")
    dothm.write_tsv(State().data, "data")
    dothm.index.add(["config.yml", "meta.yml", "data.tsv"])
    return Repo(path)


Standard_files = [
    f"a{a}_i{i}.h5"
    for a in [0, 0.75, 0.975]
    for i in [0, 30, 60, 90]
]

Encoded_files = [
    f"a{aspin}_i{i}.h5"
    for aspin in ["m0.5"]
    for i in [0, 30, 60, 90]
]

# Actually Write the Standard and Encoded files
def _write_text_files(root: Path, files: list[str]) -> None:
    for name in files:
        (root / name).write_text("test\n", encoding="utf-8")

def _encoded_data_spec() -> list[dict]:
    return [
        {
            "fmt": "encoded/a{aspin}_i{i}.h5",
            "encoding": {
                "aspin": r"m([0-9]+(\.[0-9]+)?|\.[0-9]+)"
            },
        }
    ]


@pytest.fixture(scope="session")
def hallmark_test_suite_dictionary(tmp_path_factory):

    # Make a dedicated folder that we can find for potential debugging
    tmp_path = tmp_path_factory.mktemp("hallmark_test_session")
    repo_path = tmp_path / "repo"

    # Initialize repo in dedicated folder
    repo = Repo.init(repo_path)
    repo.set_identity("Hallmark Tests", "tests@example.invalid")

    # Actually write out listed files in the temporary directory
    _write_text_files(repo_path, Standard_files)
    # write encoded files to separate directory to avoid globbing issues
    encoded_path = repo_path / "encoded"
    encoded_path.mkdir()
    _write_text_files(encoded_path, Encoded_files)
    encoded_specs = _encoded_data_spec()

    # Create paraframes, glob files, glob pattern and repo behavior objects
    standard_pf = ParaFrame.parse(
        "a{a}_i{i}.h5", base_path=repo.worktree
    )

    encoded_pf = ParaFrame.parse(
        "encoded/a{aspin}_i{i}.h5",
        base_path=repo.worktree,
        encodings=encoded_specs,
        encoding=True,
    )

    standard_globbed_files, standard_glob_pattern = ParaFrame.glob_search(
        "a{a}_i{i}.h5",
        base_path=repo.worktree,
        return_pattern=True,
    )

    encoded_globbed_files, encoded_glob_pattern = ParaFrame.glob_search(
        "encoded/a{aspin}_i{i}.h5",
        base_path=repo.worktree,
        encodings=encoded_specs,
        encoding=True,
        return_pattern=True,
    )

    add_result = repo.add("a{a}_i{i}.h5")
    commit_result = repo.commit("Commit test")

    # Return any potential object needed for testing
    return {
        "standard_pf": standard_pf,
        "encoded_pf": encoded_pf,
        "standard_files": Standard_files,
        "catalog_files": Standard_files + [
            f"encoded/{name}" for name in Encoded_files],
        "encoded_files": Encoded_files,
        "standard_globbed_files": standard_globbed_files,
        "standard_glob_pattern": standard_glob_pattern,
        "encoded_globbed_files": encoded_globbed_files,
        "encoded_glob_pattern": encoded_glob_pattern,
        "add_result": add_result,
        "commit_result": commit_result,
        "repo_path": repo_path,
    }


def download_selection(repo, output, selected, max_workers=4, show_progress=False,
                       remote_name=None):
    remote = _select_remote_config(repo, remote_name=remote_name)
    plan = DownloadPlan(
        [DownloadItem(path, checksum) for path, checksum in selected],
        remote["url"], output, remote_auth=remote.get("auth"),
        remote_backend=remote.get("backend"),
        backend_options=remote.get("backend_options") or {})
    return execute_download_plan(repo, plan, approved=True, max_workers=max_workers,
                                 show_progress=show_progress)


@pytest.fixture
def http_server(monkeypatch):
    """Start loopback HTTP servers for directories; stop them at teardown.

    Call the fixture value with a directory and an optional listing style.
    Proxies are disabled so requests reach 127.0.0.1 directly.
    """
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                 "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    servers = []

    def start(root, listing_style="apache"):
        server = DatasetHTTPServer(root, listing_style=listing_style).start()
        servers.append(server)
        return server

    try:
        yield start
    finally:
        for server in servers:
            server.close()


@pytest.fixture
def loopback_only(monkeypatch):
    """Fail any HTTP request that would leave this machine."""
    send = requests.adapters.HTTPAdapter.send

    def guarded(self, request, *args, **kwargs):
        host = urlsplit(request.url).hostname
        if host not in {"127.0.0.1", "localhost", "::1"}:
            raise AssertionError(f"Test attempted a non-loopback request to {host}")
        return send(self, request, *args, **kwargs)

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", guarded)
