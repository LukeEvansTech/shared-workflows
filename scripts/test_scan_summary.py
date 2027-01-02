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


@pytest.mark.parametrize("tool", ["Trivy", "Checkov"])
def test_names_rule_and_place_but_never_the_message(tmp_path, tool):
    place = {"artifactLocation": {"uri": "a/b.env"}, "region": {"startLine": 3}}
    finding = {
        "ruleId": "github-pat",
        "message": {"text": "Match: matched-value"},
        "locations": [{"physicalLocation": place}],
    }
    report = {"runs": [{"results": [finding]}]}
    (tmp_path / f"{tool.lower()}-results.sarif").write_text(json.dumps(report))
    text = summary(tmp_path, tool)
    assert "**1**" in text
    assert "- github-pat a/b.env:3" in text
    assert "matched-value" not in text


@pytest.mark.parametrize("tool", ["Trivy", "Checkov"])
def test_missing_report_still_writes_a_summary(tmp_path, tool):
    assert "**?**" in summary(tmp_path, tool)
