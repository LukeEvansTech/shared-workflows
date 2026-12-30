"""Tests for the exit code and the writes of sync_markdownlint.py.

`gh` is replaced by a stand-in, so nothing is sent.
"""

import base64
import json
import subprocess

import pytest  # pylint: disable=import-error  # present at runtime, not in the lint env
import sync_markdownlint

CANONICAL = sync_markdownlint.CANONICAL.read_text()
NOT_FOUND = "gh: Not Found (HTTP 404)"


def answer(data=None, error=""):
    return subprocess.CompletedProcess(
        [], 1 if error else 0, json.dumps(data or {}), error
    )


def holds(text):
    content = base64.b64encode(text.encode()).decode()
    return answer({"content": content, "sha": "old-sha"})


SAVED = answer({"commit": {"sha": "0123456789"}})
REJECTED = answer(error="gh: Repository rule violations found (HTTP 409)")


@pytest.fixture(name="run")
def fixture_run(monkeypatch):
    """Run main() with a (read, write) answer per repository; return code and writes."""

    def run(*answers):
        repos = [f"example/{n}" for n in range(len(answers))]
        monkeypatch.setattr(sync_markdownlint, "REPOS", repos)
        writes = []

        def gh(args):
            path = next(arg for arg in args if arg.startswith("repos/"))
            index = int(path.split("/")[2])
            if "PUT" in args:
                writes.append((index, args))
            result = answers[index][1 if "PUT" in args else 0]
            assert result is not None, f"unexpected call: {args}"
            return result

        monkeypatch.setattr(sync_markdownlint, "gh", gh)
        return sync_markdownlint.main(), writes

    return run


def test_nothing_is_written_when_all_match(run):
    assert run((holds(CANONICAL), None), (holds(CANONICAL), None)) == (0, [])


def test_an_old_file_is_replaced_and_a_missing_one_added(run):
    code, writes = run((holds("old"), SAVED), (answer(error=NOT_FOUND), SAVED))

    assert code == 0
    assert [index for index, _ in writes] == [0, 1]
    assert "sha=old-sha" in writes[0][1]
    assert not any(arg.startswith("sha=") for arg in writes[1][1])


@pytest.mark.parametrize("second", [REJECTED, SAVED], ids=["both", "first-only"])
def test_a_rejected_write_fails_the_run_after_all_were_tried(run, second, capsys):
    code, writes = run((holds("old"), REJECTED), (holds("old"), second))

    assert code == 1
    assert [index for index, _ in writes] == [0, 1]
    assert "example/0" in capsys.readouterr().err.splitlines()[-1]


def test_a_read_error_is_a_failure_and_not_an_absent_file(run):
    code, writes = run(
        (answer(error="gh: Bad credentials (HTTP 401)"), None), (holds("old"), SAVED)
    )

    assert code == 1
    assert [index for index, _ in writes] == [1]


def test_a_timeout_counts_as_a_failed_call(monkeypatch):
    def slow(*_args, **_kwargs):
        raise subprocess.TimeoutExpired("gh", 30)

    monkeypatch.setattr(sync_markdownlint.subprocess, "run", slow)

    assert sync_markdownlint.gh(["api", "x"]).returncode == 1
