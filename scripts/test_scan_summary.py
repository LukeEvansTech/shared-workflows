"""Run the private-repository scan summaries on a small SARIF file."""

import json
import os
import subprocess
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
WORKFLOW = (ROOT / ".github/workflows/security-scans.yml").read_text()


def summary(tmp_path, tool):
    step = WORKFLOW.split(f"      - name: {tool} result summary (private repos)\n")[1]
    lines = step.split("        run: |\n")[1].splitlines()
    block = []
    for line in lines:
        if line and not line.startswith(" " * 10):
            break
        block.append(line)
    out = tmp_path / "summary.md"
    run = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", textwrap.dedent("\n".join(block))],
        cwd=tmp_path,
        env={**os.environ, "GITHUB_STEP_SUMMARY": str(out), "TRIVY_SEVERITY": "HIGH"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert run.stdout == out.read_text()
    return run.stdout


def result(rule, *places, **extra):
    spots = [
        {
            "physicalLocation": {
                "artifactLocation": {"uri": uri},
                "region": {"startLine": line},
            }
        }
        for uri, line in places
    ]
    text = {"text": "Match: matched-value"}
    return {"ruleId": rule, "message": text, "locations": spots, **extra}


def write(tmp_path, tool, *results):
    report = {"runs": [{"results": list(results)}]}
    (tmp_path / f"{tool.lower()}-results.sarif").write_text(json.dumps(report))


@pytest.mark.parametrize("tool", ["Trivy", "Checkov"])
def test_names_rule_and_every_place_but_never_the_message(tmp_path, tool):
    write(tmp_path, tool, result("github-pat", ("a/b.env", 3), ("c.env", 9)))
    text = summary(tmp_path, tool)
    assert "**1**" in text
    assert "- github-pat a/b.env:3" in text
    assert "- github-pat c.env:9" in text
    assert "matched-value" not in text


@pytest.mark.parametrize("tool", ["Trivy", "Checkov"])
def test_report_text_cannot_form_a_workflow_command(tmp_path, tool):
    write(tmp_path, tool, result("x\n::error::y", ("##[error]z", 1)))
    text = summary(tmp_path, tool)
    assert "- x?::error::y ##?error?z:1" in text
    assert not any(line.startswith("::") for line in text.splitlines())


def test_skipped_checkov_results_are_not_findings(tmp_path):
    skipped = result("CKV_1", ("a.tf", 1), suppressions=[{"kind": "external"}])
    write(tmp_path, "Checkov", skipped, result("CKV_2", ("a.tf", 2)))
    text = summary(tmp_path, "Checkov")
    assert "**1**" in text
    assert "CKV_1" not in text


@pytest.mark.parametrize("tool", ["Trivy", "Checkov"])
def test_missing_report_still_writes_a_summary(tmp_path, tool):
    assert "**?**" in summary(tmp_path, tool)
