"""Exercise cache selection and publication against paginated local fixtures."""

import hashlib
import json
import os
import subprocess
import textwrap
from pathlib import Path

ROOT = Path(__file__).parents[1]
WORKFLOW = (ROOT / ".github/workflows/renovate-review.yml").read_text()
MARKER = "<!-- claude-renovate-usage -->"
HEAD = "a" * 40
OLD = "b" * 40
KEY = hashlib.sha256(b"diff\n").hexdigest()
RECORD = f"<!-- fingerprint:{KEY} review:7 commit:{OLD} -->"
SLOT = "<!-- review-run:11:2 -->"
STUB = r"""
sleep() { :; }
git() { echo diff; }
gh() {
    case "$*" in
        *"-X PATCH"*)
            [[ "$FAIL" != true ]] || return 1
            for arg; do
                case "$arg" in body=*) echo "${arg#body=}" > "$RUNNER_TEMP/body";; esac
            done ;;
        *"/statuses "*) echo '[[{"context":"claude/renovate-review","id":1}]]' ;;
        *"-X POST"*) echo "$*" > "$RUNNER_TEMP/status" ;;
        *"pr view"*"headRefOid"*) echo "$SHA" ;;
        *"pr view"*) : ;;
        *"/reviews"*) echo "$REVIEWS" ;;
        *"/comments/9"*) echo "$COMMENT" ;;
        *"/comments"*) echo "$PAGES" ;;
        *) return 1 ;;
    esac
}
"""


def review(**fields):
    return {
        "id": 7,
        "user": {"login": "claude[bot]"},
        "state": "APPROVED",
        "commit_id": OLD,
        "submitted_at": "2025-01-01T00:00:00Z",
        **fields,
    }


def run(tmp, name, rows, record=RECORD, **options):
    if name == "usage":
        script = (ROOT / "scripts/report-claude-usage.sh").read_text()
    else:
        block = WORKFLOW.split(f"      - name: {name}\n")[1].split("      - name:")[0]
        script = textwrap.dedent(
            block.split("        run: |\n")[1].split("\n      #")[0]
        )
    query = WORKFLOW.split("      REVIEW_QUERY: |")[1].split("    steps:")[0]
    bot = {"login": "github-actions[bot]"}
    sticky = {"user": bot, "id": 9, "body": f"{MARKER}\n{record}\nusage"}
    older = {"user": bot, "id": 8, "body": f"{MARKER}\n{RECORD}\nusage"}
    (tmp / "output").write_text("")
    (tmp / "result").write_text('[{"type":"result","num_turns":2}]')
    env = dict(
        os.environ,
        REVIEW_QUERY=textwrap.dedent(query),
        GITHUB_OUTPUT=str(tmp / "output"),
        GITHUB_STEP_SUMMARY=str(tmp / "summary"),
        GITHUB_RUN_ID="11",
        GITHUB_RUN_ATTEMPT="2",
        RUNNER_TEMP=str(tmp),
        REPO="sample/project",
        PR="1",
        SHA=HEAD,
        BASE=OLD,
        FAIL="false",
        RERUN="false",
        RERUN_LABEL="review-again",
        USAGE_MARKER=MARKER,
        REVIEWS=json.dumps([rows[:1], rows[1:]]),
        COMMENT=json.dumps(sticky),
        PAGES=json.dumps([[older], [sticky]]),
        IS_RENOVATE="true",
        GATED="true",
        PENDING_ID="1",
        SKIP="true",
        CACHE_ID="7",
        CACHE_COMMIT=OLD,
        USAGE_ID="9",
        EXEC_FILE=str(tmp / "result"),
        FINGERPRINT=KEY,
        STARTED="2024-12-31T00:00:00Z",
    )
    env.update(options)
    subprocess.run(["bash", "-e", "-c", STUB + script], env=env, check=True)
    return (tmp / "output").read_text()


def test_rebase_and_superseded_records(tmp_path):
    for verdict in ("Safe to merge", "Changes required"):
        row = review(state="DISMISSED", body=f"**Verdict**: {verdict}")
        output = run(tmp_path, "Fingerprint check", [row])
        assert "skip_claude=true" in output and "cache_id=7" in output
        run(tmp_path, "Publish review status", [row])
        expected = "success" if verdict == "Safe to merge" else "failure"
        assert f"state={expected}" in (tmp_path / "status").read_text()
    for rows in (
        [],
        [review(commit_id=HEAD)],
        [review(user={"login": "other"})],
        [review(state="DISMISSED")],
        [review(), review(id=8)],
    ):
        assert "skip_claude=false" in run(tmp_path, "Fingerprint check", rows)
        run(tmp_path, "Publish review status", rows)
        assert "state=failure" in (tmp_path / "status").read_text()


def test_invalidation_keeps_usage_and_must_succeed(tmp_path):
    for record in (RECORD.replace(KEY, "1" * 64), SLOT, f"<!-- fingerprint:{KEY} -->"):
        output = run(tmp_path, "Fingerprint check", [review()], record)
        assert "skip_claude=false" in output
        assert (tmp_path / "body").read_text() == f"{MARKER}\n{SLOT}\nusage\n"
    try:
        run(tmp_path, "Fingerprint check", [review()], RERUN="true", FAIL="true")
    except subprocess.CalledProcessError:
        return
    raise AssertionError("continued after comment update failed")


def test_usage_and_review_identity(tmp_path):
    rows = [review(commit_id=HEAD)]
    out = run(tmp_path, "Publish review status", rows, SKIP="false")
    assert "review_id=7" in out and f"review_commit={HEAD}" in out
    body = tmp_path / "body"
    verdict = {"REVIEW_ID": "7", "REVIEW_COMMIT": HEAD}
    for args in (
        {},
        dict(verdict, FINGERPRINT="none"),
        dict(verdict, REVIEW_COMMIT=OLD),
    ):
        run(tmp_path, "usage", [], SLOT, **args)
        assert "Turns" in body.read_text() and "fingerprint:" not in body.read_text()
    run(tmp_path, "usage", [], SLOT, **verdict)
    assert RECORD.replace(OLD, HEAD) in body.read_text()
    body.unlink()
    run(tmp_path, "usage", [], "<!-- review-run:12:1 -->", **verdict)
    assert not body.exists()
