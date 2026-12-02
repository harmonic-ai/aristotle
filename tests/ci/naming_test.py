"""Tests for aristotlelib.ci.naming."""

import logging
import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from aristotlelib.ci import naming, scope
from aristotlelib.ci.context import CIContext, CISystem
from tests.ci.conftest import git


def _output(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def _local(repo: Path) -> CIContext:
    return CIContext(system=CISystem.LOCAL, workspace=repo)


@pytest.fixture
def repo(git_repo: Path) -> Path:
    """``git_repo`` on branch ``main``, with origin set to a URL that carries a token."""
    git(git_repo, "branch", "-M", "main")
    git(git_repo, "remote", "add", "origin", "https://ci-token:s3cr3t@git.example.com/hw/fifo-proofs.git")
    return git_repo


@pytest.mark.parametrize(
    ("url", "name"),
    [
        ("https://github.com/example-org/rtl.git", "rtl"),
        ("https://gitlab-ci-token:s3cr3t@gitlab.example.com/group/sub/project.git", "project"),
        ("https://x-access-token:s3cr3t@github.com/example-org/rtl", "rtl"),
        ("https://github.com/example-org/rtl/", "rtl"),
        ("https://host.example.com/my%20repo.git?private_token=s3cr3t", "my repo"),
        ("ssh://git@github.com:22/example-org/rtl.git", "rtl"),
        ("git@github.com:example-org/rtl.git", "rtl"),
        ("git@github.com:rtl.git", "rtl"),
        ("[git@gitserver:2222]:rtl.git", "rtl"),
        ("git@[fd00::5]:rtl.git", "rtl"),
        ("[::1]:hw/rtl.git", "rtl"),
        ("file:///srv/git/rtl.git", "rtl"),
        ("/srv/git/rtl.git", "rtl"),
        ("../rtl", "rtl"),
        ("C:\\repos\\rtl", "rtl"),
        ("https://ci-token:s3cr3t@git.example.com", None),
        ("git@github.com:", None),
        ("ssh://[git@gitserver]:2222/org/repo.git", "repo"),
        ("https://[::1/repo.git", "repo"),
        ("https://ci-token:s3cr3t@[gitserver]/hw/rtl.git?private_token=s3cr3t#frag", "rtl"),
        ("https://[gitserver]?private_token=/s3cr3t", None),
        ("https://[gitserver]#/s3cr3t", None),
        ("persistent-https::https://ci-token:s3cr3t@git.example.com", None),
        ("persistent-https::https://ci-token:s3cr3t@git.example.com/hw/rtl.git", "rtl"),
        ("ext::ssh -i key git.example.com %S hw/rtl.git", "rtl"),
    ],
)
def test_the_repository_is_the_last_segment_of_the_remote_path(url: str, name: str | None):
    assert naming.repository_name(url) == name


def test_the_default_name_is_the_repository_the_run_and_the_branch_and_commit(repo: Path):
    commit = _output(repo, "rev-parse", "--short", "HEAD")

    name = naming.default_name(repo, _local(repo), "", naming.Run("ci"))

    assert name == f"fifo-proofs: ci @ main {commit}"
    assert "s3cr3t" not in name


@pytest.mark.parametrize("staged", [False, True], ids=["unstaged", "staged"])
def test_a_checkout_with_uncommitted_changes_says_so_after_the_commit(repo: Path, caplog, staged: bool):
    """Its run checks those changes, so it isn't named after HEAD alone."""
    commit = _output(repo, "rev-parse", "--short", "HEAD")
    (repo / "rtl" / "fifo.v").write_text("changed\n")
    if staged:
        _output(repo, "add", "rtl/fifo.v")

    with caplog.at_level(logging.INFO, logger="aristotle"):
        name = naming.default_name(repo, _local(repo), "", naming.Run("ci"))

    assert name == f"fifo-proofs: ci @ main {commit}+changes"
    assert f"Checking uncommitted changes, so the project's name says {commit}+changes." in caplog.messages


def test_an_untracked_file_leaves_the_name_as_the_commit(repo: Path):
    """It doesn't go up."""
    commit = _output(repo, "rev-parse", "--short", "HEAD")
    (repo / "untracked.txt").write_text("not tracked\n")

    assert naming.default_name(repo, _local(repo), "", naming.Run("ci")).endswith(f"@ main {commit}")


def test_a_change_outside_the_root_leaves_the_name_as_the_commit(repo: Path):
    """It doesn't go up with a run rooted in a subfolder."""
    sub = repo / "sub"
    sub.mkdir()
    (sub / "a.v").write_text("module a; endmodule\n")
    _output(repo, "add", "sub/a.v")
    _output(repo, "commit", "-qm", "sub")
    commit = _output(repo, "rev-parse", "--short", "HEAD")
    (repo / "rtl" / "fifo.v").write_text("changed outside sub\n")

    assert naming.default_name(sub, _local(repo), "sub/", naming.Run("ci")).endswith(f"@ main {commit}")


def test_a_submodule_at_another_commit_leaves_the_name_as_the_commit(repo: Path, tmp_path_factory):
    """The upload leaves submodules out."""
    identity = ("-c", "user.email=t@example.com", "-c", "user.name=T")
    library = tmp_path_factory.mktemp("library")
    git(library, "init", "-q")
    git(library, *identity, "commit", "-q", "--allow-empty", "-m", "one")
    git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(library), "lib")
    git(repo, "commit", "-qm", "lib")
    commit = _output(repo, "rev-parse", "--short", "HEAD")
    git(repo / "lib", *identity, "commit", "-q", "--allow-empty", "-m", "two")

    assert naming.default_name(repo, _local(repo), "", naming.Run("ci")).endswith(f"@ main {commit}")


def test_checking_for_changes_writes_nothing_to_the_index(repo: Path):
    """A file touched but unchanged makes diff rewrite the index under its lock; status here leaves it as it was."""
    tracked = repo / "rtl" / "fifo.v"
    os.utime(tracked, (tracked.stat().st_atime + 10, tracked.stat().st_mtime + 10))
    index = repo / ".git" / "index"
    before = (index.stat().st_ino, index.stat().st_mtime_ns)

    commit = _output(repo, "rev-parse", "--short", "HEAD")
    assert naming.default_name(repo, _local(repo), "", naming.Run("ci")).endswith(f"@ main {commit}")
    assert (index.stat().st_ino, index.stat().st_mtime_ns) == before


def test_a_subproject_is_named_by_its_directory_in_the_repository(repo: Path):
    commit = _output(repo, "rev-parse", "--short", "HEAD")

    assert (
        naming.default_name(repo, _local(repo), "evals/01_add/project/", naming.Run("ci"))
        == f"fifo-proofs/evals/01_add/project: ci @ main {commit}"
    )


def test_the_ci_systems_branch_names_a_detached_checkout(repo: Path):
    git(repo, "checkout", "-q", "--detach")
    commit = _output(repo, "rev-parse", "--short", "HEAD")
    build = CIContext(system=CISystem.GITHUB, workspace=repo, branch="feature/arbiter")

    assert naming.default_name(repo, build, "", naming.Run("review changed")) == (
        f"fifo-proofs: review changed @ feature/arbiter {commit}"
    )


PULL_REQUEST_HEAD = "9f8e7d6c5b4a39281706f5e4d3c2b1a098765432"


def _merge_of_the_pull_request(repo: Path) -> str:
    """Check out a merge commit, as actions/checkout checks out GitHub's merge of a pull request, and return its id."""
    git(repo, "checkout", "-q", "--detach")
    git(repo, "commit", "-q", "--allow-empty", "-m", "Merge 9f8e7d6 into 1a2b3c4")
    return _output(repo, "rev-parse", "HEAD")


@pytest.mark.parametrize("changed", [False, True], ids=["clean", "changed"])
def test_githubs_merge_of_a_pull_request_is_named_by_the_pull_requests_head(repo: Path, changed: bool):
    """Which GitHub shows on the pull request, with as many digits as git gives the merge."""
    merge = _merge_of_the_pull_request(repo)
    short = _output(repo, "rev-parse", "--short", "HEAD")
    if changed:
        (repo / "rtl" / "fifo.v").write_text("changed\n")
    build = CIContext(
        system=CISystem.GITHUB,
        workspace=repo,
        commit_sha=merge.upper(),
        branch="feature/arbiter",
        pull_request_head=PULL_REQUEST_HEAD,
    )

    name = naming.default_name(repo, build, "", naming.Run("ci"))

    suffix = "+changes" if changed else ""
    assert name == f"fifo-proofs: ci @ feature/arbiter {PULL_REQUEST_HEAD[: len(short)]}{suffix}"


def test_a_pull_requests_checkout_of_another_commit_is_named_by_it(repo: Path):
    """As when the workflow checks out the pull request's head itself, rather than GitHub's merge."""
    merge = _merge_of_the_pull_request(repo)
    git(repo, "checkout", "-q", "HEAD~1")
    commit = _output(repo, "rev-parse", "--short", "HEAD")
    build = CIContext(
        system=CISystem.GITHUB,
        workspace=repo,
        commit_sha=merge,
        branch="feature/arbiter",
        pull_request_head=PULL_REQUEST_HEAD,
    )

    assert naming.default_name(repo, build, "", naming.Run("ci")) == f"fifo-proofs: ci @ feature/arbiter {commit}"


def test_a_detached_checkout_outside_ci_is_named_by_its_commit_alone(repo: Path):
    git(repo, "checkout", "-q", "--detach")
    commit = _output(repo, "rev-parse", "--short", "HEAD")

    assert naming.default_name(repo, _local(repo), "", naming.Run("ci")) == f"fifo-proofs: ci @ {commit}"


def test_without_origin_the_ci_systems_repository_names_the_run(git_repo: Path):
    build = CIContext(system=CISystem.GITLAB, workspace=git_repo, repo_slug="group/sub/rtl")

    assert naming.default_name(git_repo, build, "", naming.Run("ci")).startswith("rtl: ci @ ")


def test_without_origin_or_a_ci_system_the_checkouts_folder_names_the_run(git_repo: Path):
    subproject = git_repo / "rtl"

    name = naming.default_name(subproject, _local(subproject), "rtl/", naming.Run("ci"))

    assert name.startswith(f"{git_repo.name}/rtl: ci @ ")


def test_a_repository_without_commits_is_named_without_a_commit(tmp_path: Path):
    git(tmp_path, "init", "-q", "-b", "trunk")
    (tmp_path / "fifo.v").write_text("module fifo;\nendmodule\n")
    git(tmp_path, "add", "fifo.v")

    assert naming.default_name(tmp_path, _local(tmp_path), "", naming.Run("ci")) == f"{tmp_path.name}: ci @ trunk"


def test_a_git_call_that_fails_or_times_out_leaves_its_part_out(repo: Path, caplog):
    real_run_git = scope._run_git

    def run_git(root: Path, *args: str, **kwargs) -> str:
        assert kwargs["timeout"] == naming.GIT_TIMEOUT_SECONDS
        if args[:2] == ("rev-parse", "--short"):
            raise scope.ScopeError("git rev-parse --short HEAD timed out after 5s.")
        return real_run_git(root, *args, **kwargs)

    with patch.object(scope, "_run_git", side_effect=run_git):
        assert naming.default_name(repo, _local(repo), "", naming.Run("ci")) == "fifo-proofs: ci @ main"


def test_a_byte_of_git_output_that_is_not_utf8_is_named_as_its_hex(repo: Path):
    real_run_git = scope._run_git
    commit = _output(repo, "rev-parse", "--short", "HEAD")

    def run_git(root: Path, *args: str, **kwargs) -> str:
        if args[0] == "symbolic-ref":
            return b"caf\xe9\n".decode("utf-8", "surrogateescape")
        return real_run_git(root, *args, **kwargs)

    with patch.object(scope, "_run_git", side_effect=run_git):
        name = naming.default_name(repo, _local(repo), b"r\xe9/".decode("utf-8", "surrogateescape"), naming.Run("ci"))

    assert name == f"fifo-proofs/r\\xe9: ci @ caf\\xe9 {commit}"
    name.encode("utf-8")


def test_a_bracketed_host_names_the_repository_on_every_python(repo: Path):
    git(repo, "remote", "set-url", "origin", "ssh://[git@gitserver]:2222/org/repo.git")
    commit = _output(repo, "rev-parse", "--short", "HEAD")

    assert naming.default_name(repo, _local(repo), "", naming.Run("ci")) == f"repo: ci @ main {commit}"


def test_without_git_the_run_is_named_after_the_folder(tmp_path: Path):
    with patch.object(scope, "_run_git", side_effect=scope.ScopeError("git is not installed")):
        assert naming.default_name(tmp_path, _local(tmp_path), "", naming.Run("ci")) == f"{tmp_path.name}: ci"


def test_the_default_manifest_is_left_out_of_a_ci_run(tmp_path: Path):
    root = tmp_path.resolve()

    assert naming.ci_run(root, root / "aristotle.toml") == naming.Run("ci")


def test_another_manifest_is_named_by_its_path_under_the_root(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    assert naming.ci_run(tmp_path.resolve(), Path("hw") / "advisory.toml") == naming.Run("ci", "hw/advisory.toml")


def test_a_manifest_outside_the_root_is_named_by_its_file_name(tmp_path: Path):
    root = tmp_path.resolve()

    assert naming.ci_run(root / "repo", root / "manifests" / "nightly.toml") == naming.Run("ci", "nightly.toml")


@pytest.mark.parametrize(
    ("scope_name", "paths", "run"),
    [
        (scope.Scope.CHANGED, None, "review changed"),
        (scope.Scope.ALL, None, "review all"),
        (scope.Scope.PATHS, ["rtl/core/**"], "review paths rtl/core/**"),
        (scope.Scope.CHANGED, ["a", "b", "c", "d", "e"], "review changed a, b, c and 2 more"),
    ],
)
def test_a_review_run_is_named_by_its_scope_and_first_globs(repo: Path, scope_name, paths, run):
    commit = _output(repo, "rev-parse", "--short", "HEAD")

    name = naming.default_name(repo, _local(repo), "", naming.review_run(scope_name, paths))

    assert name == f"fifo-proofs: {run} @ main {commit}"


def _named_on(repo: Path, branch: str, run: naming.Run = naming.Run("ci")) -> str:
    """The name of ``run`` in ``repo`` on a CI system that reports ``branch``."""
    return naming.default_name(repo, CIContext(system=CISystem.GITHUB, workspace=repo, branch=branch), "", run)


def test_a_long_repository_name_is_cut_to_fit_the_rest_whole(repo: Path):
    commit = _output(repo, "rev-parse", "--short", "HEAD")
    git(repo, "remote", "set-url", "origin", f"https://git.example.com/hw/{'r' * 300}.git")

    name = naming.default_name(repo, _local(repo), "", naming.Run("ci"))

    tail = f"…: ci @ main {commit}"
    assert name == "r" * (naming.MAX_NAME_CHARS - len(tail)) + tail


def test_a_long_subfolder_is_cut_to_fit(repo: Path):
    commit = _output(repo, "rev-parse", "--short", "HEAD")
    folder = "formal/" + "deep/" * 50

    name = naming.default_name(repo, _local(repo), folder, naming.Run("ci"))

    head, tail = "fifo-proofs/", f"…: ci @ main {commit}"
    assert name == head + folder[: naming.MAX_NAME_CHARS - len(head) - len(tail)] + tail


def test_a_long_manifest_path_is_cut_to_fit(repo: Path):
    commit = _output(repo, "rev-parse", "--short", "HEAD")
    path = "gates/" + "nightly/" * 30 + "advisory.toml"

    name = naming.default_name(repo, _local(repo), "", naming.Run("ci", path))

    head, tail = "fifo-proofs: ci ", f"… @ main {commit}"
    assert name == head + path[: naming.MAX_NAME_CHARS - len(head) - len(tail)] + tail


def test_a_part_as_long_as_the_others_are_cut_to_stays_whole(tmp_path: Path):
    """Without a commit, a 64-character subfolder is exactly the length a long repository and branch are cut to."""
    git(tmp_path, "init", "-q", "-b", "trunk")
    git(tmp_path, "remote", "add", "origin", f"https://git.example.com/hw/{'r' * 300}.git")
    build = CIContext(system=CISystem.GITHUB, workspace=tmp_path, branch="b" * 300)

    name = naming.default_name(tmp_path, build, "f" * 64, naming.Run("ci"))

    assert name == f"{'r' * 63}…/{'f' * 64}: ci @ {'b' * 63}…"


@pytest.mark.parametrize("over", [0, 1], ids=["200", "201"])
def test_a_name_of_200_characters_is_kept_whole_and_one_of_201_is_cut(repo: Path, over: int):
    commit = _output(repo, "rev-parse", "--short", "HEAD")
    tail = f": ci @ main {commit}"
    repository = "r" * (naming.MAX_NAME_CHARS - len(tail) + over)
    git(repo, "remote", "set-url", "origin", f"https://git.example.com/hw/{repository}.git")

    name = naming.default_name(repo, _local(repo), "", naming.Run("ci"))

    assert name == (repository[:-2] + "…" if over else repository) + tail
    assert len(name) == naming.MAX_NAME_CHARS


@pytest.mark.parametrize("over", [0, 1], ids=["200", "201"])
def test_a_review_name_of_200_characters_lists_every_glob_and_one_of_201_fewer(repo: Path, over: int):
    commit = _output(repo, "rev-parse", "--short", "HEAD")
    globs = ["rtl/" + "x" * 60, "tb/" + "y" * 60]
    fixed = len(f"fifo-proofs: review paths {globs[0]}, {globs[1]} @  {commit}")
    branch = "b" * (naming.MAX_NAME_CHARS - fixed + over)

    name = _named_on(repo, branch, naming.review_run(scope.Scope.PATHS, globs))

    listed = f"{globs[0]} and 1 more" if over else f"{globs[0]}, {globs[1]}"
    assert name == f"fifo-proofs: review paths {listed} @ {branch} {commit}"


def test_the_whitespace_around_a_name_doesnt_count(git_repo: Path):
    """Aristotle drops it before counting, as it stores the name without it."""
    commit = _output(git_repo, "rev-parse", "--short", "HEAD")
    branch = _output(git_repo, "symbolic-ref", "--short", "HEAD")
    tail = f": ci @ {branch} {commit}"
    repository = "r" * (naming.MAX_NAME_CHARS - len(tail))
    build = CIContext(system=CISystem.GITLAB, workspace=git_repo, repo_slug=f"group/  {repository}")

    assert naming.default_name(git_repo, build, "", naming.Run("ci")) == repository + tail


def test_whitespace_dropped_from_around_a_name_leaves_its_cut_as_long_as_fits(git_repo: Path):
    commit = _output(git_repo, "rev-parse", "--short", "HEAD")
    branch = _output(git_repo, "symbolic-ref", "--short", "HEAD")
    build = CIContext(system=CISystem.GITLAB, workspace=git_repo, repo_slug=f"group/{' ' * 100}{'r' * 250}")

    name = naming.default_name(git_repo, build, "", naming.Run("ci"))

    tail = f"…: ci @ {branch} {commit}"
    assert name == "r" * (naming.MAX_NAME_CHARS - len(tail)) + tail


def test_a_review_lists_fewer_of_its_globs_before_cutting_any(repo: Path):
    commit = _output(repo, "rev-parse", "--short", "HEAD")
    globs = [f"rtl/{'deep/' * 10}{index}/**/*.sv" for index in range(5)]

    name = naming.default_name(repo, _local(repo), "", naming.review_run(scope.Scope.PATHS, globs))

    assert name == f"fifo-proofs: review paths {globs[0]}, {globs[1]} and 3 more @ main {commit}"


@pytest.mark.parametrize("more", [[], ["rtl/core/**"]], ids=["one glob", "two globs"])
def test_a_glob_too_long_to_fit_alone_is_cut(repo: Path, more: list[str]):
    commit = _output(repo, "rev-parse", "--short", "HEAD")
    run = naming.review_run(scope.Scope.PATHS, ["g" * 300, *more])

    name = naming.default_name(repo, _local(repo), "", run)

    head, tail = "fifo-proofs: review paths ", f"…{' and 1 more' if more else ''} @ main {commit}"
    assert name == head + "g" * (naming.MAX_NAME_CHARS - len(head) - len(tail)) + tail


def test_a_short_glob_stays_whole_while_a_long_branch_is_cut(repo: Path):
    commit = _output(repo, "rev-parse", "--short", "HEAD")

    name = _named_on(repo, "b" * 300, naming.review_run(scope.Scope.PATHS, ["*.sv"]))

    head, tail = "fifo-proofs: review paths *.sv @ ", f"… {commit}"
    assert name == head + "b" * (naming.MAX_NAME_CHARS - len(head) - len(tail)) + tail


def test_a_review_lists_fewer_globs_before_cutting_a_longer_part(repo: Path):
    commit = _output(repo, "rev-parse", "--short", "HEAD")
    globs = ["rtl/arbiters/core/**", "tb/arbiters/core/**"]

    name = _named_on(repo, "b" * 300, naming.review_run(scope.Scope.CHANGED, globs))

    head, tail = f"fifo-proofs: review changed {globs[0]} and 1 more @ ", f"… {commit}"
    assert name == head + "b" * (naming.MAX_NAME_CHARS - len(head) - len(tail)) + tail


def test_a_review_lists_as_many_short_globs_as_dropping_one_wouldnt_shorten(repo: Path):
    """Each glob dropped adds to "and N more", which is longer than a glob this short."""
    commit = _output(repo, "rev-parse", "--short", "HEAD")

    name = _named_on(repo, "b" * 300, naming.review_run(scope.Scope.CHANGED, ["rtl/**", "tb/**", "sva/**"]))

    head, tail = "fifo-proofs: review changed rtl/**, tb/**, sva/** @ ", f"… {commit}"
    assert name == head + "b" * (naming.MAX_NAME_CHARS - len(head) - len(tail)) + tail


def test_a_long_glob_and_a_long_branch_are_cut_to_the_same_length(repo: Path):
    commit = _output(repo, "rev-parse", "--short", "HEAD")

    name = _named_on(repo, "b" * 300, naming.review_run(scope.Scope.PATHS, ["g" * 300, "h" * 300]))

    kept = (naming.MAX_NAME_CHARS - len(f"fifo-proofs: review paths  and 1 more @  {commit}")) // 2
    assert name == f"fifo-proofs: review paths {'g' * (kept - 1)}… and 1 more @ {'b' * (kept - 1)}… {commit}"


def test_the_commit_is_cut_only_once_every_other_part_is_an_ellipsis(repo: Path):
    """git gives no commit this long, but no part may take the name past the limit."""
    answers = {
        ("remote", "get-url", "origin"): f"https://git.example.com/hw/{'r' * 300}.git",
        ("rev-parse", "--short", "HEAD"): "f" * 300,
    }

    with patch.object(naming, "_git", side_effect=lambda root, *args: answers.get(args)):
        name = _named_on(repo, "b" * 300, naming.review_run(scope.Scope.PATHS, ["g" * 300]))

    head = "…: review paths … @ … "
    assert name == head + "f" * (naming.MAX_NAME_CHARS - len(head) - 1) + "…"


def test_long_parts_are_cut_to_the_same_length_and_short_ones_kept_whole(repo: Path):
    commit = _output(repo, "rev-parse", "--short", "HEAD")
    git(repo, "remote", "set-url", "origin", f"https://git.example.com/hw/{'r' * 300}.git")

    name = _named_on(repo, "b" * 300, naming.Run("ci", "gates/nightly.toml"))

    kept = (naming.MAX_NAME_CHARS - len(f": ci gates/nightly.toml @  {commit}")) // 2
    assert name == f"{'r' * (kept - 1)}…: ci gates/nightly.toml @ {'b' * (kept - 1)}… {commit}"


@pytest.mark.parametrize(
    ("character", "shown"),
    [
        pytest.param("é", "é", id="accented"),
        pytest.param("\U0001f642", "\U0001f642", id="emoji"),
        pytest.param("e\u0301", "e\u0301", id="combining mark"),
        pytest.param("\U0001f44d\U0001f3fd", "\U0001f44d\U0001f3fd", id="skin tone"),
        pytest.param("\u2764\ufe0f", "\u2764\ufe0f", id="variation selector"),
        pytest.param(
            "\U0001f468\u200d\U0001f469\u200d\U0001f467", "\U0001f468\u200d\U0001f469\u200d\U0001f467", id="joined"
        ),
        pytest.param("\U0001f1fa\U0001f1f8", "\U0001f1fa\U0001f1f8", id="flag"),
        pytest.param(
            "\U0001f3f4\U000e0067\U000e0062\U000e0073\U000e0063\U000e0074\U000e007f",
            "\U0001f3f4\U000e0067\U000e0062\U000e0073\U000e0063\U000e0074\U000e007f",
            id="tagged flag",
        ),
        pytest.param("\u1112\u1161\u11ab", "\u1112\u1161\u11ab", id="jamo"),
        pytest.param("\u1100\u1161\ud7cb", "\u1100\u1161\ud7cb", id="jamo extended"),
        pytest.param("\u0915\u093e", "\u0915\u093e", id="spacing mark"),
        pytest.param("1\ufe0f\u20e3", "1\ufe0f\u20e3", id="keycap"),
        pytest.param("\u0915\u094d\u0937", "\u0915\u094d\u0937", id="conjunct"),
        pytest.param("\u0e19\u0e49\u0e33", "\u0e19\u0e49\u0e33", id="thai sara am"),
        pytest.param("\u0e84\u0eb3", "\u0e84\u0eb3", id="lao am"),
        pytest.param("\uff76\uff9e", "\uff76\uff9e", id="halfwidth voiced"),
        pytest.param("\uff8a\uff9f", "\uff8a\uff9f", id="halfwidth semi-voiced"),
        pytest.param("\u06cc\u200c", "\u06cc\u200c", id="non-joiner"),
        pytest.param("\U00016d43\U00016d63\U00016d67", "\U00016d43\U00016d63\U00016d67", id="kirat rai vowel signs"),
        pytest.param(b"\xe9".decode("utf-8", "surrogateescape"), "\\xe9", id="not utf8"),
    ],
)
def test_a_non_ascii_name_is_counted_in_code_points_and_never_cut_inside_a_character(
    repo: Path, character: str, shown: str
):
    """As Aristotle counts a name: a code point is one character, however many bytes or UTF-16 units it takes."""
    commit = _output(repo, "rev-parse", "--short", "HEAD")
    head, tail = "fifo-proofs: ci @ ", f" {commit}"
    room = naming.MAX_NAME_CHARS - len(head) - len(tail)
    exact = shown * (room // len(shown))

    assert _named_on(repo, character * (room // len(shown))) == head + exact + tail
    assert _named_on(repo, character * 200) == head + shown * ((room - 1) // len(shown)) + "…" + tail


@pytest.mark.parametrize(
    "wide", ["\U0001f44d\U0001f3fd", b"\xe9".decode("utf-8", "surrogateescape")], ids=["skin tone", "not utf8"]
)
def test_a_cut_ends_before_a_character_too_wide_for_the_room_left(repo: Path, wide: str):
    commit = _output(repo, "rev-parse", "--short", "HEAD")
    head, tail = "fifo-proofs: ci @ ", f" {commit}"
    room = naming.MAX_NAME_CHARS - len(head) - len(tail)

    assert _named_on(repo, "b" * (room - 2) + wide + "b" * 50) == head + "b" * (room - 2) + "…" + tail


def test_a_flag_after_a_zero_width_joiner_stays_whole(repo: Path):
    """The joiner takes the flag's first half into its cluster, and the second half still pairs with it."""
    commit = _output(repo, "rev-parse", "--short", "HEAD")
    head, tail = "fifo-proofs: ci @ ", f" {commit}"
    room = naming.MAX_NAME_CHARS - len(head) - len(tail)
    unit = "x\u200d\U0001f1ec\U0001f1e7"
    # Leaves room for three of a unit's four characters, where a cut between the flag's halves would fall.
    lead = "a" * (room % 4)

    assert _named_on(repo, lead + unit * 60) == head + lead + unit * ((room - len(lead) - 1) // 4) + "…" + tail


def test_a_flag_after_a_lone_regional_indicator_stays_whole(repo: Path):
    """A flag's halves pair within their own run of regional indicators, whatever came before it."""
    commit = _output(repo, "rev-parse", "--short", "HEAD")
    head, tail = "fifo-proofs: ci @ ", f" {commit}"
    room = naming.MAX_NAME_CHARS - len(head) - len(tail)
    lead, flag = "\U0001f1fax", "\U0001f1ec\U0001f1e7"

    assert _named_on(repo, lead + flag * 100) == head + lead + flag * ((room - len(lead) - 1) // 2) + "…" + tail


def test_a_part_that_fits_until_escaped_is_cut_by_its_escaped_length(repo: Path):
    commit = _output(repo, "rev-parse", "--short", "HEAD")
    head, tail = "fifo-proofs: ci @ ", f" {commit}"
    room = naming.MAX_NAME_CHARS - len(head) - len(tail)
    byte = b"\xe9".decode("utf-8", "surrogateescape")

    kept = "b" * 40 + "\\xe9" * ((room - 41) // 4)
    assert _named_on(repo, "b" * 40 + byte * 40) == head + kept + "…" + tail


def test_a_cut_part_shows_a_crlf_as_the_uncut_name_does(repo: Path):
    commit = _output(repo, "rev-parse", "--short", "HEAD")
    head, tail = "fifo-proofs: ci @ ", f" {commit}"
    room = naming.MAX_NAME_CHARS - len(head) - len(tail)

    assert _named_on(repo, "ab\r\n" * 100) == head + ("ab\n" * 100)[: room - 1].rstrip() + "…" + tail


@pytest.mark.parametrize("space", [" ", "\t"], ids=["space", "tab"])
def test_a_cut_after_whitespace_leaves_it_out(repo: Path, space: str):
    commit = _output(repo, "rev-parse", "--short", "HEAD")
    head, tail = "fifo-proofs: ci @ ", f" {commit}"
    words = "w" * (naming.MAX_NAME_CHARS - len(head) - len(tail) - 2)

    assert _named_on(repo, f"{words}{space}and more") == f"{head}{words}…{tail}"
