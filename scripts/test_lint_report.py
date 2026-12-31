"""Check the saved summary and the separate reporter without a GitHub client."""

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).parents[1]
WORKFLOW = (ROOT / ".github/workflows/super-linter.yml").read_text()
HEADER = """# Super-linter summary

| Language | Validation result |
| -------- | ----------------- |
"""
TABLE = HEADER + "| ANSIBLE  | Pass ✅           |\n| YAML     | Fail ❌           |\n"
SUCCESS = "\nAll files and directories linted successfully\n"
STUB = """
import json
import subprocess
def record(args, check):
    assert check
    print(json.dumps(args))
subprocess.run = record
"""


def execute(tmp, step, **env):
    block = WORKFLOW.split(f"      - name: {step}\n")[1]
    program = block.split("<<'PYTHON'\n")[1].split("          PYTHON\n")[0]
    return subprocess.run(
        [sys.executable, "-I", "-c", STUB + textwrap.dedent(program)],
        env={**os.environ, **env},
        cwd=tmp,
        capture_output=True,
        text=True,
        check=False,
    )


def collect(tmp, content):
    folder = tmp / "super-linter-output"
    folder.mkdir(exist_ok=True)
    (folder / "super-linter-summary.md").write_text(content)
    return execute(tmp, "Collect lint rows", GITHUB_OUTPUT=str(tmp / "out"))


def publish(tmp, rows, pr="42"):
    return execute(
        tmp,
        "Publish lint results",
        ROWS=rows,
        PR=pr,
        SHA="a" * 40,
        GITHUB_REPOSITORY="sample/project",
        DETAILS="run-link",
    )


def test_summary_and_targets(tmp_path):
    result = collect(tmp_path, TABLE + "\nSuper-linter detected linting errors\nextra")
    assert result.returncode == 0, result.stderr
    rows = (tmp_path / "out").read_text().strip().removeprefix("rows=")
    assert rows == "v1:ANSIBLE=Pass,YAML=Fail"
    result = publish(tmp_path, rows)
    assert result.returncode == 0, result.stderr
    passed, failed, comment = map(json.loads, result.stdout.splitlines())
    assert "context=--> Linted: ANSIBLE" in passed and "state=success" in passed
    assert "context=--> Linted: YAML" in failed and "state=error" in failed
    for status in (passed, failed):
        assert "repos/sample/project/statuses/" + "a" * 40 in status
        assert "target_url=run-link" in status
    assert "repos/sample/project/issues/42/comments" in comment
    assert "extra" not in comment[-1] and "run-link" in comment[-1]
    assert len(publish(tmp_path, rows, pr="").stdout.splitlines()) == 2


def test_windows_line_endings(tmp_path):
    summary = TABLE + "\nSuper-linter detected linting errors\n"
    result = collect(tmp_path, summary.replace("\n", "\r\n"))
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "out").read_text().strip() == "rows=v1:ANSIBLE=Pass,YAML=Fail"


def test_soft_launch_and_runner_setup():
    flag = "continue-on-error: ${{ inputs.soft-launch }}"
    for name in ("Super-Linter", "Collect lint rows", "Publish lint results"):
        step = WORKFLOW.split(f"      - name: {name}\n")[1].split("      - name:")[0]
        assert flag in step
    assert "command -v python3" in WORKFLOW
    assert "|| steps.python.outputs.missing == 'true'" in WORKFLOW


def test_bad_or_empty_results(tmp_path):
    assert collect(tmp_path, HEADER + SUCCESS).returncode == 0
    assert publish(tmp_path, "v1:").returncode == 0
    for data in ("", HEADER + "invalid\n\nfooter", HEADER + " " * 17000 + SUCCESS):
        assert collect(tmp_path, data).returncode != 0
    for rows in (
        "",
        "v1:YAML=Pass,UNKNOWN=Pass",
        "v1:BIOME_LINT=Pass",
        "v1:YAML=Pass,YAML=Fail",
        "v1:ANSIBLE=Maybe",
        "v1:" + "x" * 8192,
    ):
        result = publish(tmp_path, rows)
        assert result.returncode != 0 and not result.stdout


def test_collection_caller_uses_split_jobs_before_review():
    lint, report = WORKFLOW.split("\n  report:\n")
    assert "ansible/requirements.yml" in lint and "contents: read" in lint
    assert ": write" not in lint
    assert "MULTI_STATUS: false" in lint
    assert "ENABLE_GITHUB_PULL_REQUEST_SUMMARY_COMMENT: false" in lint
    assert "SAVE_SUPER_LINTER_SUMMARY: true" in lint
    assert "continue-on-error: ${{ inputs.soft-launch }}" in lint
    option = lint.split("self-host-report:\n")[1].split("timeout-minutes:")[0]
    assert "type: boolean" in option and "default: false" in option
    assert (
        "runs-on: ${{ github.event.repository.private && inputs.self-host-report "
        "&& inputs.runner || 'ubuntu-latest' }}" in report
    )
    assert "checkout" not in report
    assert "needs.lint.result == 'success'" in report
    assert "needs.lint.result == 'failure'" in report
    assert (
        "github.event.pull_request.head.repo.full_name == github.repository" in report
    )
    assert "github.event.pull_request.head.sha || github.sha" in report
    assert "PR: ${{ github.event.pull_request.number }}" in report
    assert "github.run_id" in report and "needs.lint.outputs.rows" in report
    assert "needs.lint.outputs." not in report.replace("needs.lint.outputs.rows", "")
    assert "contents:" not in report


def test_caller_rollout(tmp_path):
    # Model a caller with collections, first lint alone, then both pins.
    (tmp_path / "ansible").mkdir()
    (tmp_path / "ansible/requirements.yml").write_text("collections: []\n")
    workflows = tmp_path / ".github/workflows"
    workflows.mkdir(parents=True)
    pin = "a" * 40
    caller = (ROOT / "templates/lint.yml").read_text().replace("<SHA>", pin)
    (workflows / "lint.yml").write_text(caller)
    lint, report = WORKFLOW.split("\n  report:\n")
    assert f"super-linter.yml@{pin}" in caller and "contents: read" in caller
    assert "Install Ansible collections" in lint and ": write" not in lint
    for permission in ("statuses: write", "pull-requests: write"):
        assert permission in caller and permission in report
    assert "before** enabling" in (ROOT / "README.md").read_text()

    review = (ROOT / "templates/renovate-review.yml").read_text().replace("<SHA>", pin)
    (workflows / "review.yml").write_text(review)
    assert f"renovate-review.yml@{pin}" in review
    assert "id-token:" not in review and "id-token:" not in WORKFLOW
    result = publish(tmp_path, "v1:ANSIBLE=Fail")
    assert result.returncode == 0
    assert "context=--> Linted: ANSIBLE" in result.stdout
    assert "claude/renovate-review" not in result.stdout
