"""Tests for graduate-caller.py, run as a command on a temporary lint.yml."""

import subprocess
import sys
from pathlib import Path

import pytest  # pylint: disable=import-error  # present at runtime, not in the lint env

SCRIPT = Path(__file__).with_name("graduate-caller.py")
USES = "    uses: LukeEvansTech/shared-workflows/.github/workflows/super-linter.yml@abc # v1\n"
HEAD = "name: Lint\non:\n  pull_request:\n\njobs:\n  lint:\n"
OTHER = "  other:\n    uses: example/repo/.github/workflows/x.yml@abc\n    with:\n"


def graduate(tmp_path, content):
    path = tmp_path / "lint.yml"
    path.write_bytes(content.encode())
    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    return result, path.read_bytes().decode()


@pytest.mark.parametrize(
    "before, after",
    [
        (HEAD + USES, HEAD + USES + "    with:\n      soft-launch: false\n"),
        (
            HEAD + USES.rstrip("\n"),
            HEAD + USES + "    with:\n      soft-launch: false\n",
        ),
        (
            HEAD
            + USES
            + "    with:\n      soft-launch: true # for now\n      runner: x\n",
            HEAD
            + USES
            + "    with:\n      soft-launch: false # for now\n      runner: x\n",
        ),
        (
            HEAD + USES + "    with:\n      runner: x\n\n" + OTHER + "      a: b\n",
            HEAD
            + USES
            + "    with:\n      runner: x\n      soft-launch: false\n\n"
            + OTHER
            + "      a: b\n",
        ),
        (
            HEAD
            + USES
            + "    # Later: soft-launch: false\n    with:\n      runner: x\n",
            HEAD
            + USES
            + "    # Later: soft-launch: false\n    with:\n      runner: x\n"
            + "      soft-launch: false\n",
        ),
        (
            HEAD + USES + OTHER + "      soft-launch: false\n",
            HEAD
            + USES
            + "    with:\n      soft-launch: false\n"
            + OTHER
            + "      soft-launch: false\n",
        ),
        (
            HEAD + "    with:\n      soft-launch: true\n" + USES,
            HEAD + "    with:\n      soft-launch: false\n" + USES,
        ),
        (
            HEAD + USES + "    with: # Linter options\n      runner: x\n",
            HEAD
            + USES
            + "    with: # Linter options\n      runner: x\n      soft-launch: false\n",
        ),
        (
            HEAD + USES + "    with:\n      note: |\n        soft-launch: true\n",
            HEAD
            + USES
            + "    with:\n      note: |\n        soft-launch: true\n"
            + "      soft-launch: false\n",
        ),
        (
            (HEAD + USES + "    with:\n      soft-launch: true\n").replace(
                "\n", "\r\n"
            ),
            (HEAD + USES + "    with:\n      soft-launch: false\n").replace(
                "\n", "\r\n"
            ),
        ),
    ],
    ids=[
        "no-inputs",
        "no-final-newline",
        "explicit-true",
        "other-inputs",
        "comment-before-inputs",
        "setting-in-another-job",
        "inputs-before-uses",
        "comment-on-the-with-line",
        "same-text-in-a-value",
        "windows-line-endings",
    ],
)
def test_the_caller_is_graduated_once(tmp_path, before, after):
    result, content = graduate(tmp_path, before)
    assert result.returncode == 0, result.stderr
    assert content == after

    result, again = graduate(tmp_path, content)
    assert result.returncode == 0
    assert "already graduated" in result.stdout
    assert again == after


@pytest.mark.parametrize(
    "content",
    [
        HEAD + "    uses: example/repo/.github/workflows/x.yml@abc\n",
        HEAD + "    # uses: a/b/.github/workflows/super-linter.yml@abc\n",
        HEAD + USES + "  again:\n" + USES,
        HEAD + USES + "    with: { soft-launch: true }\n",
        HEAD
        + USES
        + "    with:\n      runner: x\n    with:\n      soft-launch: true\n",
        HEAD + USES + "    with:\n      soft-launch: true\n      soft-launch: false\n",
        HEAD + USES + "    with:\n      soft-launch: ${{ inputs.soft }}\n",
    ],
    ids=[
        "no-call",
        "call-in-a-comment",
        "two-calls",
        "inline-inputs",
        "two-input-blocks",
        "set-twice",
        "expression",
    ],
)
def test_an_unclear_file_is_refused_and_left_alone(tmp_path, content):
    result, after = graduate(tmp_path, content)

    assert result.returncode == 1
    assert "edit it by hand" in result.stderr
    assert after == content
