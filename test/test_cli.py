# Copyright 2026 the Hallmark Authors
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


import os
import requests
import importlib.metadata
import pytest
import pandas as pd
from pathlib        import Path
from shutil         import rmtree
from click.testing  import CliRunner
from git import Repo as GitRepo
from git.exc import GitError
from types import SimpleNamespace

from hallmark import ParaFrame, Repo
from hallmark.cli import hallmark
from hallmark.remote.download import DownloadError
from hallmark.remote.plan import DownloadItem, DownloadPlan
from hallmark.utils import use_working_directory

_CLICK_RUNNER_SIGNALS_EOF = tuple(
    int(part) for part in importlib.metadata.version("click").split(".")[:2]
) >= (8, 2)

cli_module = importlib.import_module("hallmark.cli")

# files to create for testing, with a variety of a and i values to test regex encoding
files = [f"a{a}_i{i}.h5"
         for a in [0, 0.75, 0.975]
         for i in [0, 30, 60, 90]]


### helper functions ###

def _install_repo(monkeypatch, worktree=Path("worktree")):
    """
    Install a fake hallmark repository for testing, monkeypatching the Repo class
    to return a SimpleNamespace with the given worktree.
    Args:
        monkeypatch: pytest fixture for monkeypatching functions and attributes.
        worktree: Path to the worktree directory for the fake repository.
    Returns:
        A SimpleNamespace object representing the fake repository, with a 'worktree'
        attribute set to the given worktree path.
    """
    repo = SimpleNamespace(
        worktree=worktree,
        plan_download=lambda output=None, **kwargs: _download_plan(
            0, output or worktree or "downloads"))
    monkeypatch.setattr(cli_module, "Repo", lambda path: repo)
    return repo


def _download_plan(count, output=Path("worktree")):
    """Create a download plan for CLI display and approval tests."""
    return DownloadPlan(tuple(DownloadItem(Path(f"file-{index:03d}.dat"),
                                           size_bytes=8 if index == 0 else None)
                              for index in range(count)),
                        "https://example.test/data/", Path(output))


def _local_cli_catalog(path):
    """Create a local catalog for a small, simulated HTTP dataset."""
    repo = Repo.init(path)
    repo.state.config = {
        "data": [{"db": "data.tsv"}],
        "remote": {"name": "origin", "url": "https://example.test/data/"}}
    repo.state.data = pd.DataFrame([
        {"path": "tiny.fits", "size_bytes": 4},
        {"path": "other.txt", "size_bytes": 5}])
    repo.dothm.save_state(repo.state)
    repo.dothm.index.commit("Catalog two remote files")
    return repo


def parse(result):
    """
    Parse the output of a CLI command that lists files, returning the count and
    a list of the file names.
    Args:
        result: The result object returned by CliRunner.invoke().
    Returns:
        A tuple containing the count of files and a list of file names.
    """
    output = result.output.split('\n')[1:-1]
    return len(output), [f.strip(' ') for f in output]


def test_group_reports_repository_open_error(monkeypatch):
    """
    Test that the CLI reports an error when it fails to open a hallmark repository.
    Args:
        monkeypatch: pytest fixture for monkeypatching functions and attributes.
    Raises:
        GitError: Simulated error to test error handling in the CLI.
    """
    def fail_repo(path):
        """ Raise a GitError to simulate a failure to open a hallmark repository."""
        raise GitError("not a hallmark repository")
    monkeypatch.setattr(cli_module, "Repo", fail_repo)
    result = CliRunner().invoke(hallmark, ["info"])

    assert result.exit_code != 0, f"Expected non-zero exit code, got {result.exit_code}"
    assert "Failed to open hallmark repository" in result.output, \
        f"Expected error message in output, got: {result.output}"


def test_cli_init_reports_git_error_with_prefix(monkeypatch):
    """
    Test that the hallmark CLI 'init' command translates a GitError raised by
    Repo.init into a prefixed, clean error message.
    Args:
        monkeypatch: pytest fixture for monkeypatching functions and attributes.
    """
    def fail_init(path):
        """Raise a GitError to simulate a failure during repository initialization."""
        raise GitError("simulated failure")
    monkeypatch.setattr("hallmark.cli.Repo.init", fail_init)
    result = CliRunner().invoke(hallmark, ["init", "repo"])

    assert result.exit_code != 0, \
        f"Expected non-zero exit code for init failure, got {result.exit_code}"
    assert 'Failed to initialize hallmark repository at "repo"' in result.output, \
        f"Expected prefixed error message, got: {result.output}"


def test_cli_info_shows_dothm_and_worktree_paths():
    """
    Test that the hallmark CLI 'info' command displays the .hm and worktree paths
    for the current repository.
    """
    runner = CliRunner()
    with runner.isolated_filesystem():
        runner.invoke(hallmark, ["init", "repo"])
        with use_working_directory("repo"):
            result = runner.invoke(hallmark, ["info"])

            assert result.exit_code == 0, \
                f"Expected exit code 0 for info, got {result.exit_code}"
            assert "dot-hallmark repo:" in result.output, \
                f"Expected dot-hallmark repo line in output, got: {result.output}"
            assert "hallmark worktree:" in result.output, \
                f"Expected hallmark worktree line in output, got: {result.output}"
            assert str(Path(".hm").resolve()) in result.output, \
                f"Expected resolved .hm path in output, got: {result.output}"


def test_cli():
    """
    Test the hallmark CLI commands for basic functionality.
    This test initializes a hallmark repository, adds files, commits changes,
    and tests basic CLI functionality.
    """
    runner = CliRunner()
    with runner.isolated_filesystem():
        result = runner.invoke(hallmark, ["init", "repo"])
        assert result.exit_code == 0, f"Expected exit code 0, got {result.exit_code}"

        with use_working_directory("repo"):
            assert Path(".hm").is_dir(), "Expected .hm directory to exist after init"

            for file in files:
                Path(file).write_text("test\n", encoding="utf-8")
            result = runner.invoke(hallmark, ["add", "a{a}_i{i}.h5"])
            assert result.exit_code == 0, \
                f"Expected exit code 0 for add, got {result.exit_code}"

            c, ls = parse(result)
            assert c == 12, f"Expected 12 files, got {c}"
            assert sorted(ls) == sorted(files), \
                f"Expected files {sorted(files)}, got {sorted(ls)}"

            result = runner.invoke(hallmark, ["commit", "-m", "Commit test"])
            assert result.exit_code == 0, \
                f"Expected exit code 0 for commit, got {result.exit_code}"
            assert "Committed staged state changes." in result.output

            result = runner.invoke(hallmark, ["branch", "experiment"])
            assert result.exit_code == 0, result.output
            result = runner.invoke(hallmark, ["checkout", "experiment"])
            assert result.exit_code == 0, \
                f"Expected exit code 0 for checkout, got {result.exit_code}"
            assert 'Switched to branch "experiment".' in result.output, \
                f"Expected branch switch message, got: {result.output}"

            Path("a0_i0.h5").unlink()
            Path("a0_i30.h5").unlink()
            Path("a0_i60.h5").unlink()
            Path("a0_i90.h5").unlink()
            Path("a0.75_i0.h5").unlink()
            Path("a0.75_i30.h5").unlink()
            Path("a0.75_i60.h5").unlink()
            Path("a0.75_i90.h5").unlink()
            Path("a0.975_i0.h5").unlink()
            Path("a0.975_i30.h5").unlink()
            Path("a0.975_i60.h5").unlink()
            Path("a0.975_i90.h5").unlink()
            Path("a1_i45.h5").write_text("a1_i45.h5\n", encoding="utf-8")
            result = runner.invoke(hallmark, ["add", "."])
            assert result.exit_code == 0, \
                f"Expected exit code 0 for add, got {result.exit_code}"
            result = runner.invoke(hallmark, ["commit", "-m", "Commit experiment"])
            assert result.exit_code == 0, \
                f"Expected exit code 0 for commit, got {result.exit_code}"

            result = runner.invoke(hallmark, ["checkout", "main"])
            assert result.exit_code == 0, \
                f"Expected exit code 0 for checkout, got {result.exit_code}"
            assert not Path("a1_i45.h5").exists(), \
                "Expected a1_i45.h5 to be removed after checkout to main"

            Path("a0_i0.h5").write_text("dirty\n", encoding="utf-8")
            result = runner.invoke(hallmark, ["checkout", "experiment"])
            assert result.exit_code != 0, f"Expected non-zero exit code for checkout \
                with uncommitted changes, got {result.exit_code}"
            assert "has uncommitted changes" in result.output, \
                f"Expected uncommitted changes message, got: {result.output}"


def test_cli_add_regex_flag(monkeypatch):
    """
    Test the hallmark CLI 'add' command with the '--regex' flag. This test initializes
    a hallmark repository, monkeypatches the Repo.add method, and verifies that the
    add command is called with the correct arguments when using '--regex'.
    Args:
        monkeypatch: pytest fixture for monkeypatching functions and attributes.
    """
    runner = CliRunner()
    with runner.isolated_filesystem():
        runner.invoke(hallmark, ["init", "repo"])
        with use_working_directory("repo"):
            called = {}

            def fake_add(self, fmt, encoding=False):
                """Fake add method to capture arguments passed to Repo.add."""
                called["fmt"] = fmt
                called["encoding"] = encoding
                return ParaFrame([{"path": "am0.5_i30.h5"}])
            monkeypatch.setattr("hallmark.cli.Repo.add", fake_add)
            result = runner.invoke(hallmark, ["add", "--regex", "."])

            assert result.exit_code == 0, f"Expected exit code 0 for add with \
                '--regex', got {result.exit_code}"
            assert called == {"fmt": ".", "encoding": True}, f"Expected add to be \
                called with fmt='.' and encoding=True, got {called}"


def test_cli_status():
    """
    Test the hallmark CLI 'status' command. This test initializes a hallmark repository,
    adds files, commits changes, modifies files, and verifies that the status command
    correctly reports the state of the repository, including modified, deleted, and
    untracked files.
    """
    runner = CliRunner()
    with runner.isolated_filesystem():
        runner.invoke(hallmark, ["init", "repo"])
        with use_working_directory("repo"):
            Path("a0_i0.h5").write_text("a0_i0.h5\n", encoding="utf-8")
            Path("a0_i30.h5").write_text("a0_i30.h5\n", encoding="utf-8")
            runner.invoke(hallmark, ["add", "a{a}_i{i}.h5"])
            runner.invoke(hallmark, ["commit", "-m", "Commit test"])
            Path("a0_i0.h5").write_text("changed\n", encoding="utf-8")
            Path("a0_i30.h5").unlink()
            Path("untracked.h5").write_text("untracked\n", encoding="utf-8")
            result = runner.invoke(hallmark, ["status"])

            assert result.exit_code == 0, \
                f"Expected exit code 0 for status, got {result.exit_code}"
            assert "On branch main" in result.output, \
                f"Expected branch information in status output, got: {result.output}"
            assert "Changes not staged for commit:" in result.output, f"Expected \
                changes not staged message in status output, got: {result.output}"
            assert "modified:   a0_i0.h5" in result.output, f"Expected modified file \
                a0_i0.h5 in status output, got: {result.output}"
            assert "deleted:   a0_i30.h5" in result.output, f"Expected deleted file \
                a0_i30.h5 in status output, got: {result.output}"
            assert "Untracked files:" in result.output, f"Expected untracked files \
                message in status output, got: {result.output}"
            assert "untracked.h5" in result.output, f"Expected untracked file \
                untracked.h5 in status output, got: {result.output}"


def test_cli_set_config_validates_explicit_empty_format():
    """
    Test that the hallmark CLI 'set-config' command rejects an explicit empty format.
    This test initializes a hallmark repository and attempts to set an empty format.
    It verifies that the command fails and provides an appropriate error message.
    """
    runner = CliRunner()
    with runner.isolated_filesystem():
        assert runner.invoke(hallmark, ["init", "repo"]).exit_code == 0, \
            "Failed to initialize hallmark repository for testing"
        original = Path.cwd()
        try:
            os.chdir("repo")
            result = runner.invoke(hallmark, ["set-config", "--fmt", ""])
        finally:
            os.chdir(original)

    assert result.exit_code != 0, f"Expected non-zero exit code for empty format, \
        got {result.exit_code}"
    assert "fmt must be a non-empty string" in result.output, \
        f"Expected error message about empty format, got: {result.output}"
    assert "No config changes requested" not in result.output, \
        f"Expected error message about empty format, got: {result.output}"


def test_cli_status_shows_staged_state_after_set_config():
    """
    Test that the hallmark CLI 'status' command shows staged state changes after
    running 'set-config'.
    This test initializes a hallmark repository, sets configuration options, and
    verifies that the status command reflects the staged changes.
    """
    runner = CliRunner()
    with runner.isolated_filesystem():
        runner.invoke(hallmark, ["init", "repo"])
        with use_working_directory("repo"):
            result = runner.invoke(hallmark, ["set-config", "--fmt", "b{a}_i{i}.h5"])
            assert result.exit_code == 0, \
                f"Expected exit code 0 for set-config, got {result.exit_code}"

            result = runner.invoke(hallmark, ["status"])
            assert result.exit_code == 0, \
                f"Expected exit code 0 for status, got {result.exit_code}"
            assert "Changes to be committed:" in result.output, \
               f"Expected staged changes message in status output, got: {result.output}"
            assert "state:   config.yml" in result.output, \
                f"Expected config.yml in staged changes, got: {result.output}"
            assert "nothing to commit, working tree clean" not in result.output, \
                f"Expected working tree not clean, got: {result.output}"

            result = runner.invoke(hallmark, ["commit", "-m", "config only"])
            assert result.exit_code == 0, \
                f"Expected exit code 0 for commit, got {result.exit_code}"
            assert "Committed staged state changes." in result.output, \
                f"Expected commit message, got: {result.output}"


def test_cli_set_config_rejects_malformed_encoding():
    """
    Test that the hallmark CLI 'set-config' command rejects malformed encoding values.
    This test initializes a hallmark repository and attempts to set a malformed encoding
    value, verifying that the command fails and provides an appropriate error message.
    """
    runner = CliRunner()
    with runner.isolated_filesystem():
        runner.invoke(hallmark, ["init", "repo"])
        with use_working_directory("repo"):
            result = runner.invoke(hallmark, ["set-config", "--encoding", "aspin"])

            assert result.exit_code != 0, f"Expected non-zero exit code for malformed \
                encoding, got {result.exit_code}"
            assert "aspin=REGEX" in result.output, \
                f"Expected aspin=REGEX error message, got: {result.output}"


def test_cli_log():
    """
    Test the hallmark CLI 'log' command. This test initializes a hallmark repository,
    adds files, commits changes, and verifies that the log command shows the correct
    commit history.
    """
    runner = CliRunner()
    with runner.isolated_filesystem():
        runner.invoke(hallmark, ["init", "repo"])
        with use_working_directory("repo"):
            result = runner.invoke(hallmark, ["log"])
            assert result.exit_code == 0, \
                f"Expected exit code 0 for log, got {result.exit_code}"
            expected = GitRepo(".hm").git.log()
            assert result.output.strip() == expected.strip(), \
                f"Expected log output to match git log, got: {result.output.strip()}"

            Path("a0_i0.h5").write_text("a0_i0.h5\n", encoding="utf-8")
            runner.invoke(hallmark, ["add", "a{a}_i{i}.h5"])
            runner.invoke(hallmark, ["commit", "-m", "add first file"])
            Path("a0_i30.h5").write_text("a0_i30.h5\n", encoding="utf-8")
            runner.invoke(hallmark, ["add", "."])
            runner.invoke(hallmark, ["commit", "-m", "add second file"])
            result = runner.invoke(hallmark, ["log"])

            assert result.exit_code == 0, \
                f"Expected exit code 0 for log, got {result.exit_code}"
            expected = GitRepo(".hm").git.log()
            assert result.output.strip() == expected.strip(), \
                f"Expected log output to match git log, got: {result.output.strip()}"


def test_cli_config_reads_back_a_value(without_configured_identity):
    """
    Test that 'config KEY' with no value prints the configured value, the way
    'git config KEY' does, and explains how to set it when there is none.
    """
    runner = CliRunner()
    with runner.isolated_filesystem():
        runner.invoke(hallmark, ["init", "repo"])
        with use_working_directory("repo"):
            with GitRepo(".hm").config_writer() as writer:
                writer.remove_section("user")

            missing = runner.invoke(hallmark, ["config", "user.name"])
            assert missing.exit_code != 0, \
                f"Expected a non-zero exit code, got {missing.exit_code}"
            assert "user.name is not set" in missing.output, \
                f"Expected a not-set message, got: {missing.output}"

            runner.invoke(hallmark, ["config", "user.name", "Ram Adithya"])
            result = runner.invoke(hallmark, ["config", "user.name"])

            assert result.exit_code == 0, \
                f"Expected exit code 0 reading the value, got {result.exit_code}"
            assert result.output.strip() == "Ram Adithya", \
                f"Expected the stored value printed, got: {result.output!r}"


def test_cli_config_reads_back_an_inherited_value(without_configured_identity):
    """
    Test that 'config KEY' reports a value configured outside the repository, since
    that is the author a commit here would be signed with.
    Args:
        without_configured_identity: fixture providing an empty home directory.
    """
    (without_configured_identity / ".gitconfig").write_text(
        "[user]\n\tname = Global Person\n\temail = global@example.edu\n",
        encoding="utf-8")
    runner = CliRunner()
    with runner.isolated_filesystem():
        runner.invoke(hallmark, ["init", "repo"])
        with use_working_directory("repo"):
            with GitRepo(".hm").config_writer() as writer:
                writer.remove_section("user")

            result = runner.invoke(hallmark, ["config", "user.email"])

            assert result.exit_code == 0, \
                f"Expected exit code 0, got {result.exit_code}: {result.output}"
            assert result.output.strip() == "global@example.edu", \
                f"Expected the inherited value printed, got: {result.output!r}"


def test_cli_config_sets_the_commit_author(without_configured_identity):
    """
    Test the hallmark CLI 'config' command. This test clears the author configured for
    a repository, sets it again through the CLI, and verifies the commit is signed
    with it.
    """
    runner = CliRunner()
    with runner.isolated_filesystem():
        runner.invoke(hallmark, ["init", "repo"])
        with use_working_directory("repo"):
            with GitRepo(".hm").config_writer() as writer:
                writer.remove_section("user")
            Path("a0_i0.h5").write_text("original\n", encoding="utf-8")
            runner.invoke(hallmark, ["add", "a{a}_i{i}.h5"])

            refused = runner.invoke(hallmark, ["commit", "-m", "First dataset"])
            assert refused.exit_code != 0, \
                f"Expected a non-zero exit code, got {refused.exit_code}"
            assert "Set your name and email first" in refused.output, \
                f"Expected an identity error, got: {refused.output}"

            runner.invoke(hallmark, ["config", "user.name", "Ram Adithya"])
            result = runner.invoke(
                hallmark, ["config", "user.email", "ram@example.edu"])
            assert result.exit_code == 0, \
                f"Expected exit code 0 for config, got {result.exit_code}: " \
                f"{result.output}"

            committed = runner.invoke(hallmark, ["commit", "-m", "First dataset"])
            assert committed.exit_code == 0, \
                f"Expected the commit to succeed, got: {committed.output}"
            author = GitRepo(".hm").head.commit.author
            assert (author.name, author.email) \
                == ("Ram Adithya", "ram@example.edu"), \
                f"Expected the commit to be signed with the identity, got {author}"


def test_cli_commit_takes_the_author_from_the_environment(
        without_configured_identity, monkeypatch):
    """
    Test that 'commit' accepts an author given by GIT_AUTHOR_NAME and
    GIT_AUTHOR_EMAIL, as git does, when none is configured, and signs the
    commit as that author rather than a committer guessed from the host.
    """
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Env Author")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "env@example.edu")
    runner = CliRunner()
    with runner.isolated_filesystem():
        runner.invoke(hallmark, ["init", "repo"])
        with use_working_directory("repo"):
            with GitRepo(".hm").config_writer() as writer:
                writer.remove_section("user")
            Path("a0_i0.h5").write_text("original\n", encoding="utf-8")
            runner.invoke(hallmark, ["add", "a{a}_i{i}.h5"])

            shown = runner.invoke(hallmark, ["config", "user.name"])
            committed = runner.invoke(hallmark, ["commit", "-m", "First dataset"])

            assert shown.output.strip() == "Env Author", \
                f"Expected the author from the environment, got: {shown.output!r}"
            assert committed.exit_code == 0, \
                f"Expected the commit to succeed, got: {committed.output}"
            commit = GitRepo(".hm").head.commit
            for actor in (commit.author, commit.committer):
                assert (actor.name, actor.email) \
                    == ("Env Author", "env@example.edu"), \
                    f"Expected the environment identity, got {actor}"


def test_cli_commit_takes_the_committer_from_the_environment(monkeypatch):
    """
    Test that GIT_COMMITTER_NAME and GIT_COMMITTER_EMAIL set only the committer,
    and that a blank GIT_AUTHOR_NAME leaves the configured author in place.
    """
    monkeypatch.setenv("GIT_AUTHOR_NAME", "  ")
    monkeypatch.delenv("GIT_AUTHOR_EMAIL", raising=False)
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Env Committer")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "committer@example.edu")
    runner = CliRunner()
    with runner.isolated_filesystem():
        runner.invoke(hallmark, ["init", "repo"])
        with use_working_directory("repo"):
            Path("a0_i0.h5").write_text("original\n", encoding="utf-8")
            runner.invoke(hallmark, ["add", "a{a}_i{i}.h5"])

            committed = runner.invoke(hallmark, ["commit", "-m", "First dataset"])

            assert committed.exit_code == 0, \
                f"Expected the commit to succeed, got: {committed.output}"
            commit = GitRepo(".hm").head.commit
            assert (commit.author.name, commit.author.email) \
                == ("Hallmark Tests", "tests@example.invalid"), \
                f"Expected the configured author, got {commit.author}"
            assert (commit.committer.name, commit.committer.email) \
                == ("Env Committer", "committer@example.edu"), \
                f"Expected the environment committer, got {commit.committer}"


@pytest.mark.parametrize(
    "arguments", [
        ["config"],
        ["config", "user.name", "   "],
        ["config", "user.nickname", "Ram"],
        ["config", "user.nickname"]])
def test_cli_config_shows_usage_and_changes_nothing(
        arguments, without_configured_identity):
    """
    Test that 'config' with a missing key, a missing or blank value, or an
    unsupported key reports how to use it and stores nothing.
    Args:
        arguments: a parameterized argument list that should be rejected.
    """
    runner = CliRunner()
    with runner.isolated_filesystem():
        runner.invoke(hallmark, ["init", "repo"])
        with use_working_directory("repo"):
            with GitRepo(".hm").config_writer() as writer:
                writer.remove_section("user")

            result = runner.invoke(hallmark, arguments)

            assert result.exit_code != 0, \
                f"Expected a non-zero exit code, got {result.exit_code}"
            assert "Usage: hm config user.name" in result.output, \
                f"Expected usage guidance, got: {result.output}"
            assert Repo(".").identity() == (None, None), \
                f"Expected nothing stored, got {Repo('.').identity()}"


def test_cli_checkout_rejects_an_unknown_target():
    """
    Test that 'checkout' no longer creates a branch from an unrecognized name, and
    reports it as a clean error instead.
    """
    runner = CliRunner()
    with runner.isolated_filesystem():
        runner.invoke(hallmark, ["init", "repo"])
        with use_working_directory("repo"):
            Path("a0_i0.h5").write_text("original\n", encoding="utf-8")
            runner.invoke(hallmark, ["add", "a{a}_i{i}.h5"])
            runner.invoke(hallmark, ["commit", "-m", "Original calibration"])

            result = runner.invoke(hallmark, ["checkout", "brand-new"])

            assert result.exit_code != 0, \
                f"Expected a non-zero exit code, got {result.exit_code}"
            assert "no branch or commit named" in result.output, \
                f"Expected an unknown-target error, got: {result.output}"

            listed = runner.invoke(hallmark, ["branch"])
            assert "brand-new" not in listed.output, \
                f"Expected no branch to be created, got: {listed.output}"


def test_cli_checkout_of_a_commit_reports_no_branch():
    """
    Test that 'checkout COMMIT' restores that commit's files and reports that no
    branch is selected, rather than creating a branch named after the commit.
    """
    runner = CliRunner()
    with runner.isolated_filesystem():
        runner.invoke(hallmark, ["init", "repo"])
        with use_working_directory("repo"):
            Path("a0_i0.h5").write_text("original\n", encoding="utf-8")
            runner.invoke(hallmark, ["add", "a{a}_i{i}.h5"])
            runner.invoke(hallmark, ["commit", "-m", "Original calibration"])
            first_commit = GitRepo(".hm").head.commit.hexsha[:7]
            Path("a0_i0.h5").write_text("recalibrated\n", encoding="utf-8")
            runner.invoke(hallmark, ["add", "."])
            runner.invoke(hallmark, ["commit", "-m", "New calibration"])

            result = runner.invoke(hallmark, ["checkout", first_commit])

            assert result.exit_code == 0, \
                f"Expected exit code 0 for a commit checkout, got " \
                f"{result.exit_code}: {result.output}"
            assert "not on a branch" in result.output.lower(), \
                f"Expected a detached-commit message, got: {result.output}"
            assert Path("a0_i0.h5").read_text(encoding="utf-8") == "original\n", \
                "Expected the commit's file contents to be restored."

            listed = runner.invoke(hallmark, ["branch"])
            assert first_commit not in listed.output.replace(
                f"commit {first_commit}", ""), \
                f"Expected no branch named after the commit, got: {listed.output}"


def test_cli_reports_a_detached_commit_without_crashing():
    """
    Test that 'status' and 'branch' describe a detached commit instead of raising, and
    that 'commit' refuses with the instructions for saving the work on a branch.
    """
    runner = CliRunner()
    with runner.isolated_filesystem():
        runner.invoke(hallmark, ["init", "repo"])
        with use_working_directory("repo"):
            Path("a0_i0.h5").write_text("original\n", encoding="utf-8")
            runner.invoke(hallmark, ["add", "a{a}_i{i}.h5"])
            runner.invoke(hallmark, ["commit", "-m", "Original calibration"])
            Path("a0_i0.h5").write_text("recalibrated\n", encoding="utf-8")
            runner.invoke(hallmark, ["add", "."])
            runner.invoke(hallmark, ["commit", "-m", "New calibration"])
            GitRepo(".hm").git.checkout("--detach", "HEAD~1")

            status = runner.invoke(hallmark, ["status"])
            assert status.exit_code == 0, \
                f"Expected exit code 0 for status, got {status.exit_code}: " \
                f"{status.output}"
            assert "Not on a branch" in status.output, \
                f"Expected a detached-commit status, got: {status.output}"

            listed = runner.invoke(hallmark, ["branch"])
            assert listed.exit_code == 0, \
                f"Expected exit code 0 for branch, got {listed.exit_code}"
            assert "no branch" in listed.output, \
                f"Expected no branch to be selected, got: {listed.output}"
            assert "* main" not in listed.output, \
                f"Expected main not to be marked current, got: {listed.output}"

            Path("a0_i0.h5").write_text("edited\n", encoding="utf-8")
            runner.invoke(hallmark, ["add", "."])
            refused = runner.invoke(hallmark, ["commit", "-m", "should be refused"])

            assert refused.exit_code != 0, \
                f"Expected a non-zero exit code, got {refused.exit_code}"
            assert "hm branch <name>" in refused.output, \
                f"Expected instructions for saving the work, got: {refused.output}"


def test_cli_branch_creates_a_branch_without_switching():
    """
    Test the hallmark CLI 'branch NAME' command. This test creates a branch and
    verifies that it is listed while the repository stays on the current branch.
    """
    runner = CliRunner()
    with runner.isolated_filesystem():
        runner.invoke(hallmark, ["init", "repo"])
        with use_working_directory("repo"):
            Path("a0_i0.h5").write_text("original\n", encoding="utf-8")
            runner.invoke(hallmark, ["add", "a{a}_i{i}.h5"])
            runner.invoke(hallmark, ["commit", "-m", "Original calibration"])

            result = runner.invoke(hallmark, ["branch", "recal"])

            assert result.exit_code == 0, \
                f"Expected exit code 0 for branch NAME, got {result.exit_code}: " \
                f"{result.output}"
            assert 'Created branch "recal".' in result.output, \
                f"Expected a creation message, got: {result.output}"

            listed = runner.invoke(hallmark, ["branch"])
            assert "* main" in listed.output, \
                f"Expected to stay on main, got: {listed.output}"
            assert "  recal" in listed.output, \
                f"Expected recal to be listed, got: {listed.output}"


def test_cli_branch_reports_a_duplicate_name_cleanly():
    """
    Test that 'branch NAME' reports an existing branch name as a clean error rather
    than replacing the branch.
    """
    runner = CliRunner()
    with runner.isolated_filesystem():
        runner.invoke(hallmark, ["init", "repo"])
        with use_working_directory("repo"):
            Path("a0_i0.h5").write_text("original\n", encoding="utf-8")
            runner.invoke(hallmark, ["add", "a{a}_i{i}.h5"])
            runner.invoke(hallmark, ["commit", "-m", "Original calibration"])
            runner.invoke(hallmark, ["branch", "recal"])

            result = runner.invoke(hallmark, ["branch", "recal"])

            assert result.exit_code != 0, \
                f"Expected a non-zero exit code, got {result.exit_code}"
            assert "branch already exists" in result.output, \
                f"Expected a duplicate-name error, got: {result.output}"


def test_cli_worktree_remove_requires_force_for_untracked_files():
    """
    Test that 'worktree remove' refuses a worktree holding untracked files unless
    --force is given, since the whole directory would otherwise be deleted.
    """
    runner = CliRunner()
    with runner.isolated_filesystem():
        runner.invoke(hallmark, ["init", "repo"])
        with use_working_directory("repo"):
            Path("a0_i0.h5").write_text("main contents\n", encoding="utf-8")
            runner.invoke(hallmark, ["add", "a{a}_i{i}.h5"])
            runner.invoke(hallmark, ["commit", "-m", "main data"])
            runner.invoke(hallmark, ["worktree", "add", "../linked", "experiment"])
            Path("../linked/notes.txt").write_text("scratch\n", encoding="utf-8")

            refused = runner.invoke(hallmark, ["worktree", "remove", "../linked"])

            assert refused.exit_code != 0, \
                f"Expected a non-zero exit code, got {refused.exit_code}"
            assert "uncommitted or untracked files" in refused.output, \
                f"Expected an unsaved-files error, got: {refused.output}"
            assert Path("../linked").exists(), \
                "Expected the worktree to be preserved when the removal is refused."

            forced = runner.invoke(
                hallmark, ["worktree", "remove", "../linked", "--force"])

            assert forced.exit_code == 0, \
                f"Expected exit code 0 for a forced removal, got {forced.exit_code}: " \
                f"{forced.output}"
            assert not Path("../linked").exists(), \
                "Expected a forced removal to delete the worktree."


def test_cli_worktree_prune_reports_stale_records():
    """
    Test the hallmark CLI 'worktree prune' command. This test deletes a worktree
    directory by hand and verifies that pruning clears the record it leaves behind.
    """
    runner = CliRunner()
    with runner.isolated_filesystem():
        runner.invoke(hallmark, ["init", "repo"])
        with use_working_directory("repo"):
            Path("a0_i0.h5").write_text("main contents\n", encoding="utf-8")
            runner.invoke(hallmark, ["add", "a{a}_i{i}.h5"])
            runner.invoke(hallmark, ["commit", "-m", "main data"])
            runner.invoke(hallmark, ["worktree", "add", "../linked", "experiment"])

            empty = runner.invoke(hallmark, ["worktree", "prune"])
            assert "No stale worktree records" in empty.output, \
                f"Expected nothing to prune, got: {empty.output}"

            rmtree(Path("../linked"))
            result = runner.invoke(hallmark, ["worktree", "prune"])

            assert result.exit_code == 0, \
                f"Expected exit code 0 for worktree prune, got {result.exit_code}"
            assert "Pruned 1 stale worktree record" in result.output, \
                f"Expected one pruned record, got: {result.output}"
            listed = runner.invoke(hallmark, ["worktree", "list"])
            assert "[experiment]" not in listed.output, \
                f"Expected the stale record to be gone, got: {listed.output}"


def test_cli_worktree_add_creates_worktree_at_explicit_path():
    """
    Test the hallmark CLI 'worktree add' command. This test links a worktree for a
    second branch at a chosen path and verifies that the branch's data is restored
    there and that it is listed.
    """
    runner = CliRunner()
    with runner.isolated_filesystem():
        runner.invoke(hallmark, ["init", "repo"])
        with use_working_directory("repo"):
            Path("a0_i0.h5").write_text("main contents\n", encoding="utf-8")
            runner.invoke(hallmark, ["add", "a{a}_i{i}.h5"])
            runner.invoke(hallmark, ["commit", "-m", "main data"])
            runner.invoke(hallmark, ["branch", "experiment"])
            runner.invoke(hallmark, ["checkout", "experiment"])
            Path("a0_i0.h5").write_text("experiment contents\n", encoding="utf-8")
            runner.invoke(hallmark, ["add", "."])
            runner.invoke(hallmark, ["commit", "-m", "experiment data"])
            runner.invoke(hallmark, ["checkout", "main"])

            result = runner.invoke(
                hallmark, ["worktree", "add", "../chosen-name", "experiment"])

            assert result.exit_code == 0, \
                f"Expected exit code 0 for worktree add, got {result.exit_code}: " \
                f"{result.output}"
            linked_file = Path("../chosen-name/a0_i0.h5")
            assert linked_file.read_text(encoding="utf-8") == "experiment contents\n", \
                f"Expected 'experiment contents\\n', got " \
                f"{linked_file.read_text(encoding='utf-8')}"

            listed = runner.invoke(hallmark, ["worktree", "list"])
            assert "[experiment]" in listed.output, \
                f"Expected the new worktree listed on experiment, got: {listed.output}"


def test_cli_worktree_add_defaults_branch_to_destination_name():
    """
    Test that 'worktree add' without a BRANCH argument creates and checks out a branch
    named after the destination directory, the way 'git worktree add' does.
    """
    runner = CliRunner()
    with runner.isolated_filesystem():
        runner.invoke(hallmark, ["init", "repo"])
        with use_working_directory("repo"):
            Path("a0_i0.h5").write_text("a0_i0.h5\n", encoding="utf-8")
            runner.invoke(hallmark, ["add", "a{a}_i{i}.h5"])
            runner.invoke(hallmark, ["commit", "-m", "main data"])

            result = runner.invoke(hallmark, ["worktree", "add", "../scratch-run"])

            assert result.exit_code == 0, \
                f"Expected exit code 0 for worktree add, got {result.exit_code}: " \
                f"{result.output}"
            branches = runner.invoke(hallmark, ["branch"])
            assert "scratch-run" in branches.output, \
                f"Expected a 'scratch-run' branch, got: {branches.output}"


def test_cli_worktree_list_marks_active_worktree():
    """
    Test the hallmark CLI 'worktree list' command. This test links a worktree for a
    second branch and verifies that both are listed with their branches and that the
    active one is marked.
    """
    runner = CliRunner()
    with runner.isolated_filesystem():
        runner.invoke(hallmark, ["init", "repo"])
        with use_working_directory("repo"):
            Path("a0_i0.h5").write_text("a0_i0.h5\n", encoding="utf-8")
            runner.invoke(hallmark, ["add", "a{a}_i{i}.h5"])
            runner.invoke(hallmark, ["commit", "-m", "add first file"])
            runner.invoke(hallmark, ["branch", "experiment"])
            Repo(".").add_worktree("experiment")

            result = runner.invoke(hallmark, ["worktree", "list"])

            assert result.exit_code == 0, \
                f"Expected exit code 0 for worktree list, got {result.exit_code}: " \
                f"{result.output}"
            lines = [line for line in result.output.splitlines() if line.strip()]
            assert len(lines) == 2, \
                f"Expected two worktrees listed, got: {result.output}"
            current = [line for line in lines if line.startswith("*")]
            assert len(current) == 1, \
                f"Expected exactly one worktree marked current, got: {result.output}"
            assert "[main]" in current[0], \
                f"Expected the active worktree to be on main, got: {current[0]}"
            assert any("[experiment]" in line for line in lines), \
                f"Expected the linked worktree on experiment, got: {result.output}"


def test_cli_branch_lists_local_branches_and_marks_current():
    """
    Test the hallmark CLI 'branch' command. This test initializes a hallmark repository,
    creates a new branch, and verifies that the branch command lists local branches
    and marks the current branch.
    """
    runner = CliRunner()
    with runner.isolated_filesystem():
        runner.invoke(hallmark, ["init", "repo"])
        with use_working_directory("repo"):
            Path("a0_i0.h5").write_text("a0_i0.h5\n", encoding="utf-8")
            runner.invoke(hallmark, ["add", "a{a}_i{i}.h5"])
            runner.invoke(hallmark, ["commit", "-m", "add first file"])
            runner.invoke(hallmark, ["branch", "experiment"])
            runner.invoke(hallmark, ["checkout", "experiment"])
            result = runner.invoke(hallmark, ["branch"])

            assert result.exit_code == 0, \
                f"Expected exit code 0 for branch, got {result.exit_code}"
            assert "  main" in result.output, \
                f"Expected 'main' branch in output, got: {result.output}"
            assert "* experiment" in result.output, \
                f"Expected '* experiment' to mark current branch, got: {result.output}"


def test_cli_help_lists_commands():
    """
    Test that the hallmark CLI '--help' command lists all available commands.
    This test invokes the CLI with the '--help' flag and verifies that the output
    includes the expected commands.
    """
    result = CliRunner().invoke(hallmark, ["--help"])

    assert result.exit_code == 0, \
        f"Expected exit code 0 for help, got {result.exit_code}"
    assert "add" in result.output, \
        f"Expected 'add' command in help output, got: {result.output}"
    assert "branch" in result.output, \
        f"Expected 'branch' command in help output, got: {result.output}"
    assert "checkout" in result.output, \
        f"Expected 'checkout' command in help output, got: {result.output}"
    assert "clone" in result.output, \
        f"Expected 'clone' command in help output, got: {result.output}"
    assert "commit" in result.output, \
        f"Expected 'commit' command in help output, got: {result.output}"
    assert "info" in result.output, \
        f"Expected 'info' command in help output, got: {result.output}"
    assert "init" in result.output, \
        f"Expected 'init' command in help output, got: {result.output}"
    assert "log" in result.output, \
        f"Expected 'log' command in help output, got: {result.output}"
    assert "set-config" in result.output, \
        f"Expected 'set-config' command in help output, got: {result.output}"
    assert "status" in result.output, \
        f"Expected 'status' command in help output, got: {result.output}"
    assert "  build " not in result.output
    assert "download" in result.output, \
        f"Expected 'download' command in help output, got: {result.output}"


### clone tests ###

def test_clone_existing_destination_fails_with_plain_git_stderr():
    """
    Test that the hallmark CLI 'clone' command reports a plain git error message
    when the destination directory already exists and is not empty.
    This test initializes a hallmark repository, creates a non-empty target directory,
    and verifies that the clone command fails with the expected error message.
    """
    runner = CliRunner()
    with runner.isolated_filesystem():
        source = Path("source")
        result = runner.invoke(hallmark, ["init", str(source)])
        assert result.exit_code == 0, \
            f"Expected exit code 0 for init, got {result.exit_code}"

        target = Path("repo3")
        target.mkdir(parents=True)
        (target / "placeholder.txt").write_text("test\n", encoding="utf-8")
        result = runner.invoke(
            hallmark,
            ["clone", str(source / ".hm"), str(target)])

        assert result.exit_code != 0, \
            f"Expected non-zero exit code for clone, got {result.exit_code}"
        assert not result.output.startswith("Error:"), \
            f"Expected no 'Error:' prefix in output, got: {result.output}"
        assert "stderr:" not in result.output, \
            f"Expected no 'stderr:' in output, got: {result.output}"
        assert "Clone failed:" not in result.output, \
            f"Expected no 'Clone failed:' in output, got: {result.output}"
        assert (
            result.output.strip()
            == "fatal: destination path 'repo3' already exists and "
            "is not empty."), \
            f"Expected git error message, got: {result.output.strip()}"


def test_cli_commit_reports_empty_message_cleanly():
    """
    Test that the hallmark CLI 'commit' command reports an error when an empty commit
    message is provided. This test initializes a repository in an isolated filesystem,
    changes the working directory to the repository, and verifies that the commit
    command fails with the expected error message when an empty commit message is given.
    """
    runner = CliRunner()

    with runner.isolated_filesystem():
        assert runner.invoke(hallmark, ["init", "repo"]).exit_code == 0, \
            "Failed to initialize repository for commit test"
        original = Path.cwd()
        try:
            os.chdir("repo")
            result = runner.invoke(hallmark, ["commit", "-m", "   "])
        finally:
            os.chdir(original)
    assert result.exit_code != 0, f"Expected non-zero exit code for commit with empty \
        message, got {result.exit_code}"
    assert "commit message must be a non-empty string" in (result.output), \
        f"Expected error message about empty commit message, got: {result.output}"


def test_clone_copies_committed_hallmark_state():
    """
    Test that the hallmark CLI 'clone' command copies the committed hallmark state
    from the source repository to the target directory.
    This test initializes a hallmark repository, commits the initial state, and verifies
    that the clone command copies the state to the target directory.
    """
    runner = CliRunner()
    with runner.isolated_filesystem():
        source = Path("source")
        result = runner.invoke(hallmark, ["init", str(source)])
        assert result.exit_code == 0, \
            f"Expected exit code 0 for init, got {result.exit_code}"

        GitRepo(str(source / ".hm")).index.commit("commit initial hallmark state")
        result = runner.invoke(
            hallmark,
            ["clone", str(source / ".hm"), "target", "--no-download"])

        assert result.exit_code == 0, \
            f"Expected exit code 0 for clone, got {result.exit_code}"
        assert 'Successfully cloned to "target"' in result.output, \
            f"Expected success message in output, got: {result.output}"
        assert Path("target/.hm").is_dir(), \
            "Expected .hm directory to exist in target after clone"
        assert Path("target/.hm/config.yml").exists(), \
            "Expected config.yml to exist in target after clone"
        assert Path("target/.hm/meta.yml").exists(), \
            "Expected meta.yml to exist in target after clone"
        assert Path("target/.hm/data.tsv").exists(), \
            "Expected data.tsv to exist in target after clone"


def test_clone_reports_download_error_cleanly(monkeypatch, tmp_path):
    source = _local_cli_catalog(tmp_path / "source")

    def fail_download(self, plan, **kwargs):
        raise DownloadError("Remote download failed")

    monkeypatch.setattr(Repo, "download", fail_download)
    result = CliRunner().invoke(hallmark, [
        "clone", str(source.dothm.path), str(tmp_path / "target")],
        input="y\n")
    assert result.exit_code != 0
    assert "Error: Remote download failed" in result.output
    assert "Download these files? [y/N]" in result.output


def test_clone_cli_skips_download_when_no_remote_files(monkeypatch, tmp_path):
    source = Repo.init(tmp_path / "source")
    source.commit("Empty catalog")
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(hallmark, [
        "clone", str(source.dothm.path), "target"])
    assert result.exit_code == 0, result.output
    assert 'Successfully cloned to "target"' in result.output
    assert "No files selected for download." in result.output
    assert "Download these files?" not in result.output


@pytest.mark.parametrize("max_workers", [0, -1])
def test_clone_rejects_nonpositive_max_workers(max_workers):
    """
    Test that the hallmark CLI 'clone' command rejects non-positive values for the
    --max-workers option. This test verifies that the clone command fails with an
    appropriate error message when a non-positive value is provided.
    Args:
        max_workers: The non-positive value to test for the --max-workers option.
    """
    result = CliRunner().invoke(
        hallmark,[
            "clone",
            "--max-workers",
            str(max_workers),
            "source",
            "target"])

    assert result.exit_code != 0, f"Expected non-zero exit code for clone with \
        non-positive max workers, got {result.exit_code}"
    assert "Invalid value for '--max-workers'" in result.output, \
        f"Expected error message about non-positive max workers, got: {result.output}"
    assert "x>=1" in result.output, \
        f"Expected error message about non-positive max workers, got: {result.output}"


### build tests ###


### download tests ###

@pytest.mark.parametrize(
    "arguments, message",
    [
        (["download"],
         "Provide file paths, --tsv, --all, --source, --filter, or --fmt"),
        (["download", "file.dat", "--all"], "--all cannot be combined"),
        (["download", "--tsv", "data", "--all"], "--all cannot be combined")])
def test_download_cli_rejects_invalid_selection_combinations(
    monkeypatch, arguments, message):
    """
    Test that the hallmark CLI 'download' command rejects invalid combinations of
    selection arguments. This test monkeypatches the repository installation and
    verifies that the download command fails with the expected error message for each
    invalid combination of arguments.
    Args:
        monkeypatch: pytest fixture for monkeypatching functions and attributes.
        arguments: The list of command line arguments to be tested.
        message: The expected error message to be found in the download command output.
    """
    _install_repo(monkeypatch)
    result = CliRunner().invoke(hallmark, arguments)

    assert result.exit_code != 0, f"Expected non-zero exit code for download with \
        arguments {arguments}, got {result.exit_code}"
    assert message in result.output, \
        f"Expected error message '{message}' in output, got: {result.output}"


def test_download_cli_requires_output_for_bare_repository(monkeypatch):
    """
    Test that the hallmark CLI 'download' command requires an explicit output path
    when the repository is bare (i.e., has no worktree). This test monkeypatches the
    repository installation to simulate a bare repository and verifies that the download
     command fails with the expected error message when no output path is provided.
    Args:
        monkeypatch: pytest fixture for monkeypatching functions and attributes.
    """
    _install_repo(monkeypatch, worktree=None)
    result = CliRunner().invoke(hallmark, ["download", "--all"])

    assert result.exit_code != 0, f"Expected non-zero exit code for download with bare \
        repository, got {result.exit_code}"
    assert "--output is required" in result.output, \
        f"Expected error message about missing --output, got: {result.output}"


def test_download_cli_rejects_nonpositive_worker_count(monkeypatch):
    """
    Test that the hallmark CLI 'download' command rejects non-positive values for the
    --max-workers option. This test monkeypatches the repository installation and
    verifies that the download command fails with the expected error message when a
    non-positive value is provided for --max-workers.
    Args:
        monkeypatch: pytest fixture for monkeypatching functions and attributes.
    """
    _install_repo(monkeypatch)
    result = CliRunner().invoke(
        hallmark, ["download", "--all", "--max-workers", "0"])

    assert result.exit_code == 2, f"Expected exit code 2 for download with non-positive\
          max-workers, got {result.exit_code}"
    assert "0 is not in the range" in result.output, \
        f"Expected error message about non-positive max-workers, got: {result.output}"


def test_download_cli_dry_run_limits_preview(monkeypatch):
    repo = _install_repo(monkeypatch)
    plan = _download_plan(23)
    repo.plan_download = lambda *args, **kwargs: plan

    def reject_download(*args, **kwargs):
        raise AssertionError("dry-run must not download")

    repo.download = reject_download
    result = CliRunner().invoke(hallmark, ["download", "--all", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "23 file(s)" in result.output
    assert "8 bytes known; 22 file(s) with unknown size" in result.output
    assert "estimated duration" not in result.output
    assert "Source: https://example.test/data/" in result.output
    assert f"Destination: {plan.output_path}" in result.output
    assert "file-000.dat" in result.output
    assert "file-019.dat" in result.output
    assert "file-020.dat" not in result.output
    assert "... 3 more file(s)" in result.output
    assert "Download these files?" not in result.output


def test_download_cli_reports_empty_selection(monkeypatch):
    _install_repo(monkeypatch)
    result = CliRunner().invoke(hallmark, ["download", "--all"])
    assert result.exit_code == 0, result.output
    assert "No files selected for download." in result.output
    assert "Download these files?" not in result.output


def test_download_cli_passes_selection_and_options_to_downloader(monkeypatch):
    repo = _install_repo(monkeypatch)
    plan = _download_plan(1)
    captured = {}

    def fake_plan(output, **kwargs):
        captured["plan"] = (output, kwargs)
        return plan

    def fake_download(actual_plan, **kwargs):
        captured["download"] = (actual_plan, kwargs)
        return {"succeeded": 1, "failed": 0, "total_bytes": 1024 * 1024,
                "errors": []}

    repo.plan_download = fake_plan
    repo.download = fake_download
    result = CliRunner().invoke(hallmark, [
        "download", "nested/file.dat", "--remote", "mirror", "--max-workers", "2",
        "--filter", "**/*.dat", "--fmt", "nested/{name}.dat"], input="y\n")
    assert result.exit_code == 0, result.output
    assert "Successfully downloaded 1 files (1.0 MB)" in result.output
    assert captured["plan"] == (None, {
        "file_paths": ("nested/file.dat",), "tsv_names": (), "all_files": False,
        "filter": ("**/*.dat",), "fmt": "nested/{name}.dat", "remote_name": "mirror",
        "sources": None})
    assert captured["download"][0] is plan
    assert captured["download"][1] == {
        "max_workers": 2, "progress": True, "approved": True}


def test_download_cli_allows_explicit_output_for_bare_repository(monkeypatch):
    _install_repo(monkeypatch, worktree=None)
    result = CliRunner().invoke(hallmark, [
        "download", "--all", "--output", "downloads", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert f"Destination: {Path('downloads').absolute()}" in result.output


def test_download_cli_converts_selection_errors_to_click_errors(monkeypatch):
    repo = _install_repo(monkeypatch)

    def fail_plan(*args, **kwargs):
        raise DownloadError("bad selection")

    repo.plan_download = fail_plan
    result = CliRunner().invoke(hallmark, ["download", "--tsv", "missing"])
    assert result.exit_code != 0
    assert "Error: bad selection" in result.output


def test_download_cli_reports_only_first_ten_errors(monkeypatch):
    repo = _install_repo(monkeypatch)
    repo.plan_download = lambda *args, **kwargs: _download_plan(14)
    repo.download = lambda *args, **kwargs: {
        "succeeded": 2, "failed": 12, "total_bytes": 0,
        "errors": [f"failure-{index}" for index in range(12)]}
    result = CliRunner().invoke(hallmark, ["download", "--all"], input="y\n")
    assert result.exit_code != 0
    assert "2 succeeded, 12 failed" in result.output
    assert "failure-0" in result.output
    assert "failure-9" in result.output
    assert "failure-10" not in result.output
    assert "... 2 more error(s)" in result.output
    assert "Failed to download 12 file(s)" in result.output


@pytest.mark.parametrize("count", [1, 100])
@pytest.mark.parametrize("answer", ["n\n", "", "\n"])
def test_download_cli_requires_affirmative_approval(
        monkeypatch, count, answer):
    repo = _install_repo(monkeypatch)
    repo.plan_download = lambda *args, **kwargs: _download_plan(count)

    def reject_download(*args, **kwargs):
        raise AssertionError("rejected or absent approval must not download")

    repo.download = reject_download
    args = ["download", "--all"]
    result = CliRunner().invoke(hallmark, args, input=answer)
    assert f"{count} file(s)" in result.output
    assert "Download these files? [y/N]" in result.output
    # Click 8.1 reads exhausted input as an empty line, which declines.
    if answer == "" and _CLICK_RUNNER_SIGNALS_EOF:
        assert result.exit_code == 1
        assert "Aborted!" in result.output
    else:
        assert result.exit_code == 0
        assert "Skipped download." in result.output


def test_clone_cli_no_download_copies_metadata_only(monkeypatch, tmp_path):
    source = _local_cli_catalog(tmp_path / "source")

    def reject_download(*args, **kwargs):
        raise AssertionError("catalog-only clone must not plan or download payloads")

    monkeypatch.setattr(Repo, "plan_download", reject_download)
    monkeypatch.setattr(Repo, "download", reject_download)
    target = tmp_path / "target"
    result = CliRunner().invoke(hallmark, [
        "clone", str(source.dothm.path), str(target), "--no-download"])
    assert result.exit_code == 0, result.output
    assert (target / ".hm/data.tsv").is_file()
    assert not (target / "tiny.fits").exists()
    assert "Download these files?" not in result.output


@pytest.mark.parametrize("during_clone", [False, True])
@pytest.mark.parametrize("answer", ["y\n", "n\n", "\n", ""])
def test_cli_downloads_only_approved_selected_payload(
        monkeypatch, tmp_path, during_clone, answer):
    from mock_server import MockServer

    source = _local_cli_catalog(tmp_path / "source")
    server = MockServer("https://example.test/data/")
    server.add_file("tiny.fits", b"fits")
    server.add_file("other.txt", b"notes")
    requests_made = []
    original_get = server.get

    def capture_get(url, **kwargs):
        requests_made.append(url)
        return original_get(url, **kwargs)

    server.get = capture_get
    monkeypatch.setattr(requests, "Session", lambda: server)
    if during_clone:
        target = tmp_path / "target"
        arguments = ["clone", str(source.dothm.path), str(target),
                     "--filter", "*.fits"]
    else:
        target = source.worktree
        monkeypatch.chdir(target)
        arguments = ["download", "--filter", "*.fits"]
    result = CliRunner().invoke(hallmark, arguments, input=answer)
    assert "1 file(s); 4 bytes" in result.output
    assert "Download these files? [y/N]" in result.output
    assert "Source: https://example.test/data/" in result.output
    # Click 8.1 (the newest for Python 3.9) reads exhausted CliRunner input
    # as an empty line instead of end of input, so "" acts like "\n" there.
    if answer == "" and not _CLICK_RUNNER_SIGNALS_EOF:
        answer = "\n"
    if answer == "y\n":
        assert result.exit_code == 0, result.output
        assert requests_made == ["https://example.test/data/tiny.fits"]
        assert (target / "tiny.fits").read_bytes() == b"fits"
    else:
        if answer in {"n\n", "\n"}:
            assert result.exit_code == 0, result.output
            assert (target / ".hm/data.tsv").is_file()
            if not during_clone:
                assert "Skipped download." in result.output
        else:
            assert result.exit_code != 0
        assert requests_made == []
        assert not (target / "tiny.fits").exists()
    assert not (target / "other.txt").exists()


@pytest.mark.parametrize("arguments", [
    ["--no-download", "--filter", "*.fits"],
    ["--no-download", "--fmt", "{name}.fits"],
    ["--fmt", "{name:invalid}"],
])
def test_clone_cli_rejects_invalid_selection_before_source_access(
        monkeypatch, arguments):
    def fail(*args, **kwargs):
        raise AssertionError("Invalid selection must fail before cloning")

    monkeypatch.setattr(Repo, "clone", fail)
    result = CliRunner().invoke(hallmark, ["clone", "source", "target", *arguments])
    assert result.exit_code != 0
    assert "Error:" in result.output


def test_set_config_cli_persists_backend_options(monkeypatch, tmp_path):
    repo = Repo.init(tmp_path / "repo")
    options = tmp_path / "backend.yml"
    options.write_text("collection: [release-1, release-2]\n")
    monkeypatch.chdir(repo.worktree)
    result = CliRunner().invoke(hallmark, [
        "set-config", "--remote-url", "https://example.test/data/",
        "--remote-backend", "http", "--remote-backend-options", str(options)])
    assert result.exit_code == 0, result.output
    remote = Repo(repo.worktree).state.config["remote"]
    assert remote["backend"] == "http"
    assert remote["backend_options"] == {"collection": ["release-1", "release-2"]}


@pytest.mark.parametrize("answer", ["y\n", "n\n", "\n", ""])
def test_add_then_download_requires_confirmation(monkeypatch, tmp_path, answer):
    from hallmark.transport import OperationContext
    from hallmark.transport.base import RemoteObjectMissing
    from mock_server import MockServer

    def metadata(context, path, **_):
        if path == "":
            return '<h1>Index of data</h1><a href="a.fits">a.fits</a>'
        raise RemoteObjectMissing("Missing metadata")

    server = MockServer("https://example.test/data/")
    server.add_file("a.fits", b"fits")
    monkeypatch.setattr(OperationContext, "read_text", metadata)
    monkeypatch.setattr(requests, "Session", lambda: server)
    destination = tmp_path / "target"
    runner = CliRunner()
    assert runner.invoke(hallmark, ["init", str(destination)]).exit_code == 0
    monkeypatch.chdir(destination)
    result = runner.invoke(hallmark, ["add", "https://example.test/data/"])
    assert result.exit_code == 0, result.output
    assert not (destination / "a.fits").exists()
    result = runner.invoke(hallmark, ["download", "--all"], input=answer)
    assert "Download these files? [y/N]" in result.output
    assert Repo(destination).state.data["path"].tolist() == ["a.fits"]
    assert (destination / "a.fits").exists() == (answer == "y\n")
    if answer == "" and _CLICK_RUNNER_SIGNALS_EOF:
        assert result.exit_code != 0
    else:
        assert result.exit_code == 0, result.output
        if answer != "y\n":
            assert "Skipped download." in result.output


# Staging-specific coverage from sam/add-restore. Existing tests above remain.

def test_cli_add_dot_and_explicit_paths():
    """
    Test the hallmark CLI 'add' command with '.' and explicit paths.
    This test initializes a hallmark repository, adds files using both '.'
    and explicit paths, and verifies the behavior of the add command.
    """
    runner = CliRunner()
    with runner.isolated_filesystem():
        runner.invoke(hallmark, ["init", "repo"])
        with use_working_directory("repo"):
            Path("a0_i0.h5").write_text("a0_i0.h5\n", encoding="utf-8")
            Path("a0_i30.h5").write_text("a0_i30.h5\n", encoding="utf-8")

            result = runner.invoke(hallmark, ["add", "a{a}_i{i}.h5"])
            assert result.exit_code == 0, \
                f"Expected exit code 0 for add, got {result.exit_code}"

            Path("a0_i0.h5").unlink()
            Path("a1_i45.h5").write_text("a1_i45.h5\n", encoding="utf-8")
            result = runner.invoke(hallmark, ["add", "."])
            assert result.exit_code == 0, \
                f"Expected exit code 0 for add with '.', got {result.exit_code}"

            catalog = Repo(".").state.data
            assert catalog["path"].tolist() == ["a0_i30.h5", "a1_i45.h5"]
            assert catalog["a"].tolist() == ["0", "1"]
            assert catalog["i"].tolist() == ["30", "45"]

            Path("top1.h5").write_text("top1.h5\n", encoding="utf-8")
            Path("top2.h5").write_text("top2.h5\n", encoding="utf-8")
            result = runner.invoke(hallmark, ["add", "top1.h5", "top2.h5"])
            assert result.exit_code != 0, f"Expected non-zero exit code for add with \
                explicit paths, got {result.exit_code}"
            assert "file does not match branch format 'a{a}_i{i}.h5': 'top1.h5'" \
                in result.output


def test_cli_set_config_and_add_dot():
    """
    Test the hallmark CLI 'set-config' command and subsequent 'add' command.
    This test initializes a hallmark repository, sets configuration options, adds files,
    and verifies that the configuration is correctly updated and that the files are
    added to the repository.
    """
    runner = CliRunner()
    with runner.isolated_filesystem():
        runner.invoke(hallmark, ["init", "repo"])
        with use_working_directory("repo"):
            result = runner.invoke(
                hallmark,
                [
                    "set-config",
                    "--fmt", "b{a}_i{i}.h5",
                    "--remote-name", "origin",
                    "--remote-url", "https://example.com/path",
                    "--encoding", r"aspin=m([0-9]+(\.[0-9]+)?|\.[0-9]+)",
                ],
            )
            assert result.exit_code == 0, f"Expected exit code 0 for set-config, \
                got {result.exit_code}"
            assert "Updated hallmark config." in result.output, \
                f"Expected config update message, got: {result.output}"

            Path("b0_i0.h5").write_text("b0_i0.h5\n", encoding="utf-8")
            Path("b0_i30.h5").write_text("b0_i30.h5\n", encoding="utf-8")
            result = runner.invoke(hallmark, ["add", "."])
            assert result.exit_code == 0, \
                f"Expected exit code 0 for add, got {result.exit_code}"

            catalog = Repo(".").state.data
            assert list(catalog.columns) == ["sha1", "path", "a", "i"]
            assert catalog["path"].tolist() == ["b0_i0.h5", "b0_i30.h5"]
            assert catalog["a"].tolist() == ["0", "0"]
            assert catalog["i"].tolist() == ["0", "30"]

            config = Path(".hm/config.yml").read_text(encoding="utf-8")
            assert "fmt: b{a}_i{i}.h5" in config, "Expected fmt entry in config"
            assert "name: origin" in config, "Expected remote name in config"
            assert "url: https://example.com/path" in config, \
                "Expected remote URL in config"
            assert r"aspin: m([0-9]+(\.[0-9]+)?|\.[0-9]+)" in config, \
                "Expected encoding regex in config"


def test_user_errors_are_reported_without_a_traceback(tmp_path, monkeypatch):
    repo = Repo.init(tmp_path / "repo")
    monkeypatch.chdir(repo.worktree)
    (repo.dothm.path / "config.yml").write_text("data: [unclosed\n")
    result = CliRunner().invoke(hallmark, ["status"])
    assert result.exit_code == 1
    assert result.output.startswith("Error: Failed to open hallmark repository:")
    assert isinstance(result.exception, SystemExit)

    (repo.dothm.path / "config.yml").write_text("data: []\n")

    def full_disk(self, message, allow_empty=False):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(Repo, "commit", full_disk)
    result = CliRunner().invoke(hallmark, ["commit", "-m", "Full"])
    assert result.exit_code == 1
    assert "No space left on device" in result.output
    assert isinstance(result.exception, SystemExit)


@pytest.mark.parametrize("command", sorted(hallmark.commands))
def test_subcommand_help_works_outside_a_repository(tmp_path, monkeypatch, command):
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(hallmark, [command, "--help"])
    assert result.exit_code == 0, result.output
    assert result.output.startswith(f"Usage: hm {command}"), result.output


def test_version_works_outside_a_repository(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(hallmark, ["--version"])
    assert result.exit_code == 0, result.output
    assert "version" in result.output


def test_commands_report_a_missing_repository_when_they_run(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(hallmark, ["status"])
    assert result.exit_code == 1
    assert result.output.startswith("Error: Failed to open hallmark repository:")


@pytest.mark.parametrize("fmt", ["data/a_{}/b.txt", "data/a_{}/b_{b:d}.txt"])
def test_cli_add_unnamed_field_is_one_error_line(tmp_path, monkeypatch, fmt):
    repo = Repo.init(tmp_path / "repo")
    monkeypatch.chdir(repo.worktree)
    Path("data/a_1").mkdir(parents=True)
    Path("data/a_1/b_10.txt").write_text("b_10\n", encoding="utf-8")

    result = CliRunner().invoke(hallmark, ["add", fmt])

    assert result.exit_code == 1
    assert result.output == (
        f"Error: Format fields need names, as in {{run}}; {fmt!r} has an "
        "empty field\n")
    assert "Traceback" not in result.output


@pytest.mark.parametrize("fmt,matched,untracked", [
    ("a_{a:d}.txt", ["a_1.txt"], ["a_x.txt"]),
    ("run{run}/run{run}_{run_id}.h5", ["run1/run1_a.h5", "run2/run2_b.h5"], []),
])
def test_cli_add_pattern_then_dot_changes_nothing(
        tmp_path, monkeypatch, fmt, matched, untracked):
    repo = Repo.init(tmp_path / "repo")
    monkeypatch.chdir(repo.worktree)
    for name in [*matched, *untracked]:
        Path(name).parent.mkdir(parents=True, exist_ok=True)
        Path(name).write_text(f"{name}\n", encoding="utf-8")
    runner = CliRunner()

    result = runner.invoke(hallmark, ["add", fmt])
    skipped = "".join(f"  {name}\n" for name in untracked)
    assert result.output == (
        "Changes to be committed\n" + "".join(f"{name}\n" for name in matched)
        + (f"Skipped files that do not match the branch pattern:\n{skipped}"
           if untracked else ""))
    assert runner.invoke(hallmark, ["commit", "-m", "First"]).exit_code == 0
    assert runner.invoke(hallmark, ["add", "."]).exit_code == 0

    status = runner.invoke(hallmark, ["status"]).output
    # A file that does not fit the pattern stays untracked, as hm add . leaves it
    assert status == "On branch main\n\n" + (
        f"Untracked files:\n{skipped}" if untracked
        else "nothing to commit, working tree clean\n")


def test_cli_add_lists_only_files_that_differ_from_the_last_commit(
        tmp_path, monkeypatch):
    repo = Repo.init(tmp_path / "repo")
    monkeypatch.chdir(repo.worktree)
    for name in ("a.txt", "b.txt"):
        Path(name).write_text(f"{name}\n", encoding="utf-8")
    runner = CliRunner()
    assert runner.invoke(hallmark, ["add", "{name}.txt"]).output == (
        "Changes to be committed\na.txt\nb.txt\n")
    assert runner.invoke(hallmark, ["commit", "-m", "First"]).exit_code == 0

    unchanged = "matched file(s) unchanged since the last commit\n"
    assert runner.invoke(hallmark, ["add", "."]).output == f"2 {unchanged}"
    Path("b.txt").write_text("edited\n", encoding="utf-8")
    Path("c.txt").write_text("c.txt\n", encoding="utf-8")
    expected = f"Changes to be committed\nb.txt\nc.txt\n1 {unchanged}"
    assert runner.invoke(hallmark, ["add", "."]).output == expected
    # a staged file is still a change to be committed when it is added again
    assert runner.invoke(hallmark, ["add", "."]).output == expected
    assert runner.invoke(hallmark, ["add", "a.txt", "c.txt"]).output == (
        f"Changes to be committed\nc.txt\n1 {unchanged}")
    assert runner.invoke(hallmark, ["commit", "-m", "Second"]).exit_code == 0

    # a file gone from the folder leaves the catalog, which is a change too
    Path("b.txt").unlink()
    assert runner.invoke(hallmark, ["add", "."]).output == (
        f"Changes to be committed\ndeleted: b.txt\n2 {unchanged}")
    # with every file gone nothing matches, and the deletions are still named
    Path("a.txt").unlink()
    Path("c.txt").unlink()
    assert runner.invoke(hallmark, ["add", "."]).output == (
        "No files matched the format string.\nChanges to be committed\n"
        "deleted: a.txt\ndeleted: b.txt\ndeleted: c.txt\n")
    assert runner.invoke(hallmark, ["commit", "-m", "Gone"]).exit_code == 0
    assert Repo(repo.worktree).state.data.empty


def test_cli_add_lists_ten_unmatched_files(tmp_path, monkeypatch):
    repo = Repo.init(tmp_path / "repo")
    monkeypatch.chdir(repo.worktree)
    names = ["a_1.txt", *(f"a_x{index:02d}.txt" for index in range(12))]
    for name in names:
        Path(name).write_text(f"{name}\n", encoding="utf-8")

    result = CliRunner().invoke(hallmark, ["add", "a_{a:d}.txt"])

    assert result.exit_code == 0, result.output
    assert result.output.split(
        "Skipped files that do not match the branch pattern:\n")[1] == (
        "".join(f"  {name}\n" for name in names[1:11]) + "  ... and 2 more\n")
