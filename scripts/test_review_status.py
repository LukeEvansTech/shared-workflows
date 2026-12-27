"""Exercise the embedded status steps with a local status recorder."""

import json
import os
import subprocess
import textwrap
from pathlib import Path

WORKFLOW = Path(__file__).parents[1] / ".github/workflows/renovate-review.yml"
STUB = r"""
sleep() { :; }
gh() {
    case "$*" in
        *"-X POST"*)
            [[ "$FAIL_POST" != true ]] || return 1
            for arg; do
                case "$arg" in state=*) echo "${arg#state=}" >> "$LOG";; esac
            done
            echo 17 ;;
        *"/statuses"*) echo "[[{\"context\":\"claude/renovate-review\",\"id\":$LATEST}]]" ;;
        *"/reviews"*) echo "$REVIEWS" ;;
        *"pr view"*) echo "$LABEL" ;;
        *) return 1 ;;
    esac
}
"""


def step(name):
    block = WORKFLOW.read_text().split(f"      - name: {name}\n")[1]
    run = block.split("        run: |\n")[1].split("\n\n      - ")[0]
    return textwrap.dedent(run.split("\n      #")[0])


def statuses(tmp_path, payload="", **options):
    log = tmp_path / "states"
    log.write_text("")
    execution = tmp_path / "result"
    execution.write_text(payload)
    env = dict(
        os.environ,
        LOG=str(log),
        EXEC_FILE=str(execution),
        SHA="a" * 40,
        REPO="sample/project",
        PR="12",
        IS_RENOVATE="true",
        GATED="true",
        CLAUDE_OUTCOME="failure",
        SKIP="false",
        REVIEWS="[[]]",
        PENDING_ID="17",
        LATEST="17",
        RERUN="false",
        RERUN_LABEL="review-again",
        GITHUB_OUTPUT=str(tmp_path / "outputs"),
    )
    workflow = WORKFLOW.read_text()
    if "      REVIEW_QUERY: |" in workflow:
        query = workflow.split("      REVIEW_QUERY: |")[1].split("    steps:")[0]
        env["REVIEW_QUERY"] = textwrap.dedent(query)
    env.update(options)
    if env["GATED"] == "true":
        subprocess.run(
            ["bash", "-e", "-c", STUB + step("Mark gated review pending")],
            env=env,
            check=True,
        )
    subprocess.run(
        ["bash", "-e", "-c", STUB + step("Publish review status")],
        env=env,
        check=True,
    )
    return log.read_text().splitlines()


def result(code):
    return json.dumps([{"type": "result", "api_error_status": code}])


def test_only_final_numeric_server_errors_pass_without_a_verdict(tmp_path):
    for code in (None, 429, 499, "503", 502.5, 600):
        assert statuses(tmp_path, result(code)) == ["pending", "failure"]
    for code in (500, 503, 599):
        assert statuses(tmp_path, result(code)) == ["pending", "success"]
    turns = {"type": "result", "subtype": "error_max_turns"}
    earlier = json.loads(result(503))
    for data in ("", "{", "[]", json.dumps([turns]), json.dumps(earlier + [turns])):
        assert statuses(tmp_path, data) == ["pending", "failure"]
    assert statuses(tmp_path, result(503), RERUN="true") == ["pending", "failure"]


def test_cancellation_and_reopen(tmp_path):
    review = {
        "id": 5,
        "user": {"login": "claude[bot]"},
        "commit_id": "a" * 40,
        "state": "APPROVED",
        "submitted_at": "2025-01-02T00:00:00Z",
    }
    env = {"REVIEWS": json.dumps([[review]]), "STARTED": "2025-01-01T00:00:00Z"}
    assert statuses(tmp_path, **env) == ["pending", "success"]
    assert statuses(tmp_path, LATEST="18", **env) == ["pending"]
    for forced in ("true", "false"):
        assert statuses(
            tmp_path, result(503), RERUN=forced, CLAUDE_OUTCOME="cancelled", **env
        ) == ["pending"]
    assert statuses(tmp_path, LABEL="review-again", **env) == ["pending", "pending"]
    assert statuses(tmp_path, CLAUDE_OUTCOME="skipped", **env) == ["pending", "failure"]


def test_opening_order_and_pass_through(tmp_path):
    workflow = WORKFLOW.read_text()
    names = workflow.split("      - name: ")
    assert names[2].startswith("Mark gated review pending\n")
    assert "if: steps.gate.outputs.gated == 'true'\n" in names[2]
    assert statuses(tmp_path, GATED="false") == ["success"]
    assert statuses(tmp_path, WF_STALE="true") == ["pending", "pending"]
    try:
        statuses(tmp_path, FAIL_POST="true")
    except subprocess.CalledProcessError:
        assert (tmp_path / "states").read_text() == ""
    else:
        raise AssertionError("failed to open pending status")
