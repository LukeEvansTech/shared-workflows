#!/usr/bin/env python3
"""Propagate templates/.markdownlint.yml to all 18 zensical docs repos.

Run after editing the canonical template. Idempotent. Every repository is tried;
the exit code is 1 when at least one could not be read or updated.
"""

import base64
import json
import subprocess
import sys
from pathlib import Path

CANONICAL = Path(__file__).parent.parent / "templates" / ".markdownlint.yml"

REPOS = [
    "LukeEvansTech/PSReddit",
    "LukeEvansTech/copilot-kql-library",
    "LukeEvansTech/col-entra-id",
    "LukeEvansTech/acinfinity-exporter",
    "LukeEvansTech/github-infrastructure",
    "LukeEvansTech/entra-ca-templates",
    "LukeEvansTech/maester-copilot-tests",
    "LukeEvansTech/copilot-security-checker",
    "LukeEvansTech/purview-content-explorer-helpers",
    "LukeEvansTech/purview-content-explorer-export",
    "LukeEvansTech/purview-dlp-export",
    "LukeEvansTech/defender-device-control-unmanaged",
    "LukeEvansTech/lgwebos",
    "LukeEvansTech/stwt-m365-consolidation",
    "LukeEvansTech/M365LabelSync",
    "LukeEvansTech/dotfiles",
    "LukeEvansTech/network-ops",
    "LukeEvansTech/terraform-dns",
]


def gh(args):
    try:
        return subprocess.run(
            ["gh"] + args, capture_output=True, text=True, timeout=30, check=False
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 1, "", "gh timed out")


def sync(repo: str, canonical_text: str) -> bool:
    """Bring one repository in line; return False when that did not work."""
    path = f"repos/{repo}/contents/.markdownlint.yml"
    content = base64.b64encode(canonical_text.encode()).decode()
    fields = ["-f", f"content={content}"]

    r = gh(["api", path])
    if r.returncode == 0:
        data = json.loads(r.stdout)
        if base64.b64decode(data["content"]).decode() == canonical_text:
            print(f"{repo}: NO-CHANGE")
            return True
        fields += ["-f", "message=chore: sync canonical markdownlint config"]
        fields += ["-f", f"sha={data['sha']}"]
    elif "(HTTP 404)" in r.stderr:
        fields += ["-f", "message=chore: add canonical markdownlint config"]
    else:
        # Only a 404 says that the file is absent. Do not write after any other error.
        print(f"{repo}: FAIL — read: {r.stderr.strip()[:200]}", file=sys.stderr)
        return False

    r = gh(["api", "-X", "PUT", path, *fields])
    if r.returncode != 0:
        print(f"{repo}: FAIL — {r.stderr.strip()[:200]}", file=sys.stderr)
        return False
    print(f"{repo}: OK {json.loads(r.stdout)['commit']['sha'][:7]}")
    return True


def main() -> int:
    canonical_text = CANONICAL.read_text()
    failed = [repo for repo in REPOS if not sync(repo, canonical_text)]
    if failed:
        print(
            f"{len(failed)} of {len(REPOS)} not updated: {', '.join(failed)}",
            file=sys.stderr,
        )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
