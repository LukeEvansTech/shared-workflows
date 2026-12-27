"""Tests for find_symlinked_path in rollout-lint-workflow.sh.

The function is cut out of the script and run on its own: the script itself
clones, pushes and opens pull requests, so no test may start it.
"""

import re
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).with_name("rollout-lint-workflow.sh")

CHECKED_PATHS = [
    ".github",
    ".github/workflows",
    ".github/workflows/lint.yml",
    ".github/workflows/terraform-lint.yml",
    ".github/workflows/other.yaml",
    ".github/linters",
    ".github/linters/.jscpd.json",
]


def _function_source() -> str:
    match = re.search(
        r"^find_symlinked_path\(\) \{\n.*?^\}\n",
        SCRIPT.read_text(encoding="utf-8"),
        re.MULTILINE | re.DOTALL,
    )
    assert match is not None
    return match.group(0)


def _find(repo: Path) -> tuple[int, str]:
    code = f'set -euo pipefail\n{_function_source()}\nfind_symlinked_path "$1"\n'
    result = subprocess.run(
        ["bash", "-c", code, "bash", str(repo)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.stderr == ""
    return result.returncode, result.stdout.strip()


def _git(repo: Path, *args: str) -> None:
    identity = ["-c", "user.name=test", "-c", "user.email=test@example.invalid"]
    subprocess.run(
        ["git", "-C", str(repo), *identity, "-c", "commit.gpgsign=false", *args],
        check=True,
        capture_output=True,
    )


def _new_repo(path: Path) -> Path:
    path.mkdir()
    _git(path, "init", "--quiet")
    return path


def _add_link(repo: Path, name: str) -> None:
    link = repo / name
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to("elsewhere")


@pytest.mark.parametrize("name", CHECKED_PATHS)
def test_link_in_existing_clone_is_reported(tmp_path, name):
    repo = _new_repo(tmp_path / "repo")
    _add_link(repo, name)
    assert _find(repo) == (0, name)


@pytest.mark.parametrize("name", CHECKED_PATHS)
def test_link_is_reported_when_cloned_with_links_turned_off(tmp_path, name):
    source = _new_repo(tmp_path / "source")
    _add_link(source, name)
    _git(source, "add", "--all")
    _git(source, "commit", "--quiet", "-m", "add link")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-c", "core.symlinks=false", str(source), str(clone))
    assert not (clone / name).is_symlink()
    assert _find(clone) == (0, name)


def test_regular_files_and_unrelated_links_pass(tmp_path):
    repo = _new_repo(tmp_path / "repo")
    for name in (".github/workflows/lint.yml", ".github/linters/.jscpd.json"):
        file = repo / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("name: Lint\n", encoding="utf-8")
    # This repository has such a link itself; the script never touches it.
    _add_link(repo, ".github/actionlint.yaml")
    _add_link(repo, "docs/latest.yml")
    _git(repo, "add", "--all")
    assert _find(repo) == (1, "")


def test_index_read_failure_requires_review(tmp_path):
    repo = _new_repo(tmp_path / "repo")
    (repo / ".git/index").write_bytes(b"incomplete")
    assert _find(repo) == (2, "")


def test_disk_scan_failure_requires_review(tmp_path, monkeypatch):
    repo = _new_repo(tmp_path / "repo")
    (repo / ".github/workflows").mkdir(parents=True)
    stub = tmp_path / "find"
    stub.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    assert _find(repo) == (2, "")


def test_repository_without_github_directory_passes(tmp_path):
    assert _find(_new_repo(tmp_path / "repo")) == (1, "")


@pytest.mark.parametrize("base", ["local repos", "local repos\n"])
def test_relative_base_survives_entering_the_checkout(tmp_path, base):
    source = SCRIPT.read_text(encoding="utf-8")
    setup = source[source.index('mkdir -p "$BASE_DIR"') : source.index("ONBOARDED=()")]
    code = f"""set -eu
BASE_DIR="$1"
{setup}
[[ "$BASE_DIR" -ef "$1" ]]
repo_dir="$BASE_DIR/demo"
mkdir -p "$repo_dir"
cd "$repo_dir"
[[ "$repo_dir" -ef . ]]
"""
    subprocess.run(["bash", "-c", code, "bash", base], cwd=tmp_path, check=True)
