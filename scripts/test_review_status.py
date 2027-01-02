"""Exercise the workflow's status transitions and job boundaries offline."""

import json
import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).parents[1]
WORKFLOW = (ROOT / ".github/workflows/renovate-review.yml").read_text()
STUB = r"""
record_gh() {
    case "$*" in
        *"-X POST"*)
            [[ "$FAIL_POST" != true ]] || return 1
            echo "$*" >> "$LOG"
            echo 17 ;;
        *"/statuses"*)
            echo "[[{\"context\":\"claude/renovate-review\",\"id\":$LATEST}]]" ;;
        *"/pulls/12"*) echo "$LABEL" ;;
        *) return 1 ;;
    esac
}
"""


def step(name):
    block = WORKFLOW.split(f"      - name: {name}\n")[1]
    run = block.split("        run: |\n")[1].split("\n\n      - ")[0]
    return textwrap.dedent(run.split("\n      #")[0].split("\n  publish:")[0])


class StatusTests(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        self.log = tmp / "states"
        self.output = tmp / "outputs"

    def statuses(self, **options):
        self.log.write_text("")
        self.output.write_text("")
        env = dict(
            os.environ,
            LOG=str(self.log),
            GITHUB_OUTPUT=str(self.output),
            GITHUB_REPOSITORY="sample/project",
            REPO="sample/project",
            PR="12",
            SHA="a" * 40,
            RUN_URL="run-url",
            GATED="true",
            STALE="false",
            PREPARED="success",
            MODE="fresh",
            RESULT="success",
            RESOLVED="success",
            DECISION="safe",
            RERUN="false",
            RERUN_LABEL="review-again",
            LABEL="",
            PENDING_ID="17",
            LATEST="17",
            FAIL_POST="false",
        )
        env.update(options)
        names = ["Publish review status"]
        if env["GATED"] == "true":
            names.insert(0, "Mark gated review pending")
        for name in names:
            script = step(name).replace("gh api ", "record_gh api ")
            subprocess.run(["bash", "-e", "-c", STUB + script], env=env, check=True)
        states = []
        for call in self.log.read_text().splitlines():
            self.assertIn("context=claude/renovate-review", call)
            self.assertIn("repos/sample/project/statuses/" + env["SHA"], call)
            states.append(call.split("state=")[1].split()[0])
        return states

    def test_classification(self):
        for author, labels, gated, rerun in (
            ("renovate[bot]", ["type/digest"], "false", "false"),
            ("renovate[bot]", ["renovate/github-action"], "false", "false"),
            ("renovate[bot]", ["type/patch", "again"], "true", "true"),
            ("renovate[bot]", [], "true", "false"),
            ("someone", [], "false", "false"),
        ):
            self.output.write_text("")
            env = dict(
                os.environ,
                GITHUB_REPOSITORY="sample/project",
                PR="12",
                PR_AUTHOR=author,
                RERUN_LABEL="again",
                UNGATED="type/digest|renovate/github-action",
                GITHUB_OUTPUT=str(self.output),
                FIXTURE=json.dumps({"labels": [{"name": label} for label in labels]}),
            )
            script = 'view_pr() { echo "$FIXTURE"; }\n' + step("Classify PR").replace(
                "gh pr view ", "view_pr "
            )
            subprocess.run(
                ["bash", "-e", "-c", script], env=env, check=True, capture_output=True
            )
            self.assertIn(f"gated={gated}\n", self.output.read_text())
            self.assertIn(f"rerun={rerun}\n", self.output.read_text())

    def test_missing_or_failed_never_passes(self):
        for options in (
            {"PREPARED": "failure"},
            {"RESULT": "failure"},
            {"RESULT": "cancelled"},
            {"RESULT": "skipped"},
            {"RESOLVED": "failure"},
            {"RESOLVED": "skipped"},
            {"DECISION": ""},
            {"DECISION": "unknown #7"},
            {"MODE": "reuse", "RESULT": "skipped", "RERUN": "true"},
        ):
            with self.subTest(options=options):
                self.assertEqual(self.statuses(**options), ["pending", "failure"])
                self.assertIn("No current verdict", self.log.read_text())
                self.assertNotIn("consume", self.output.read_text())
                self.assertNotIn("#7", self.log.read_text())

    def test_fresh_cached_and_forced(self):
        for decision, state in (("safe", "success"), ("changes", "failure")):
            for options in (
                {},
                {"MODE": "reuse", "RESULT": "skipped"},
                {"RERUN": "true"},
            ):
                self.assertEqual(
                    self.statuses(DECISION=decision, **options), ["pending", state]
                )
                self.assertEqual(
                    "consume=true" in self.output.read_text(),
                    bool(options.get("RERUN")),
                )

    def test_opening_order_and_supersession(self):
        names = WORKFLOW.split("      - name: ")
        self.assertTrue(names[2].startswith("Mark gated review pending\n"))
        self.assertEqual(self.statuses(GATED="false", RESULT="skipped"), ["success"])
        waiting = ["pending", "pending"]
        self.assertEqual(self.statuses(STALE="true", RESULT="skipped"), waiting)
        self.assertEqual(self.statuses(LABEL="review-again"), waiting)
        self.assertEqual(self.statuses(LATEST="18", RERUN="true"), ["pending"])
        self.assertNotIn("consume", self.output.read_text())
        with self.assertRaises(subprocess.CalledProcessError):
            self.statuses(FAIL_POST="true")
        self.assertFalse(self.log.read_text())

    def test_final_execution_record_only(self):
        result = {"type": "result", "num_turns": 2, "result": "private text"}
        error = dict(result, api_error_status=503)
        for rows, valid in (
            ([], False),
            ([result, error], False),
            ([result, dict(error, api_error_status=429)], False),
            ([dict(result, is_error=True)], False),
            ([error, result], True),
        ):
            execution = self.log.with_name("execution")
            execution.write_text(json.dumps(rows))
            self.output.write_text("")
            env = dict(
                os.environ,
                EXEC_FILE=str(execution),
                OUTCOME="success",
                RAW='{"head":"value"}',
                MODEL="model-1",
                GITHUB_OUTPUT=str(self.output),
            )
            proc = subprocess.run(
                ["bash", "-e", "-c", step("Collect verdict and usage")],
                env=env,
                check=False,
            )
            self.assertEqual(proc.returncode == 0, valid)
            if valid:
                verdict, usage = self.output.read_text().splitlines()
                self.assertEqual(verdict, "verdict=" + env["RAW"])
                data = json.loads(usage.removeprefix("usage="))
                self.assertEqual(data["usage"], [2, 0, 0, 0, 0, 0, 0])
                self.assertNotIn("private text", self.output.read_text())
            else:
                self.assertFalse(self.output.read_text())

    def test_transport_rejects_large_or_multiline_data(self):
        for raw in ("", "a" * 65537, "a\rx", "a\nusage=fake"):
            env = dict(os.environ, OUTCOME="success", RAW=raw)
            process = subprocess.run(
                ["bash", "-e", "-c", step("Collect verdict and usage")],
                env=env,
                capture_output=True,
                check=False,
            )
            self.assertEqual(process.returncode, 1)
            self.assertFalse(process.stderr)

    def test_permissions_inputs_and_output_boundary(self):
        before, rest = WORKFLOW.split("\n  review:\n")
        review, publish = rest.split("\n  publish:\n")
        self.assertIn("ref: ${{ github.event.pull_request.base.sha }}", before)
        self.assertIn("if: needs.prepare.outputs.mode == 'fresh'", review)
        self.assertIn("contents: read\n      pull-requests: read", review)
        self.assertIn("github_token: ${{ github.token }}", review)
        self.assertNotIn(": write", review)
        self.assertNotIn("id-token:", WORKFLOW)
        self.assertNotIn("gh pr review", WORKFLOW)
        self.assertNotIn("/reviews", WORKFLOW)
        self.assertNotIn("show_full_output: true", WORKFLOW)
        tools = review.split("--allowedTools ")[1].splitlines()[0]
        for command in ("gh api", "curl", "git ", "comment", "review:", "mcp__"):
            self.assertNotIn(command, tools)
        schema = json.loads(review.split("--json-schema '")[1].split("'")[0])
        self.assertEqual(set(schema["required"]), {"verdict", "comment"})
        self.assertFalse(schema["additionalProperties"])
        self.assertIn("steps.claude.outputs.structured_output", review)
        self.assertIn("needs: [prepare, review]", publish)
        self.assertIn("if: always()", publish)
        runs_on = (
            "runs-on: ${{ github.event.repository.private && inputs.self-host-verdict "
            "&& inputs.runner || 'ubuntu-latest' }}"
        )
        self.assertIn(runs_on, publish)
        self.assertEqual(WORKFLOW.count(runs_on), 2)
        option = WORKFLOW.split("self-host-verdict:\n")[1].split("timeout-minutes:")[0]
        self.assertIn("default: false", option)
        self.assertIn("pull-requests: write\n      statuses: write", publish)
        self.assertIn("RESULT: ${{ needs.review.result }}", publish)
        self.assertIn("SHA: ${{ github.event.pull_request.head.sha }}", publish)
        self.assertIn("WORKFLOW_SHA: ${{ job.workflow_sha }}", publish)
        for forbidden in (" uses:", "checkout", "contents:", "secrets.", "fromJSON"):
            self.assertNotIn(forbidden, publish)
        for name in ("verdict", "usage"):
            output = "needs.review.outputs." + name
            self.assertEqual(publish.count(output), 1)
            self.assertIn(f"{name.upper()}: " + "${{ " + output + " }}", publish)
