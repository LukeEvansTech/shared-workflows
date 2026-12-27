#!/usr/bin/env python3
"""Apply the zensical docs standard to one repo.

Usage:
    python3 scripts/rollout_zensical_standard.py --repo owner/name [--publish/--no-publish] [--allow-no-pages] [--dry-run]

Idempotent: re-running produces no commits if everything is already conformant.
"""

from __future__ import annotations

import argparse
import base64
import json
import subprocess
import sys
from pathlib import Path

TEMPLATES = Path(__file__).parent.parent / "templates"
SHARED_WORKFLOWS_REPO = "LukeEvansTech/shared-workflows"

# Single source of truth for which repos are build-only. Build-only repos must
# roll out with publish=false + allow-no-pages=true; forgetting the flags
# silently regressed 5 of 6 of them on 2026-06-07 (the publishing default ran
# Configure Pages, which fails when Pages is disabled). resolve_publish_flags()
# auto-applies the right defaults so an operator can't forget.
from audit_zensical_standard import REPOS_BUILD_ONLY
from zensical_drift import _strip_jsonc

# Renovate config filenames: `.renovaterc.json5` is the house standard, with the
# legacy `renovate.json` migrated away on next rollout.
RENOVATE_TARGET = ".renovaterc.json5"
RENOVATE_LEGACY = "renovate.json"


def resolve_publish_flags(
    repo: str, publish_arg: bool | None, allow_no_pages_arg: bool
) -> tuple[bool, bool]:
    """Resolve the effective (publish, allow_no_pages) for a repo.

    Build-only repos (REPOS_BUILD_ONLY) default to publish=false and always get
    allow-no-pages=true. An explicit --publish/--no-publish (publish_arg is not
    None) still wins. Unknown repos preserve the historical publish=true default.
    """
    is_build_only = repo in REPOS_BUILD_ONLY
    publish = (not is_build_only) if publish_arg is None else publish_arg
    allow_no_pages = bool(allow_no_pages_arg) or is_build_only
    return publish, allow_no_pages


def gh(args: list[str], stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["gh"] + args,
        capture_output=True,
        text=True,
        input=stdin,
        timeout=30,
        check=False,
    )


def get_v1_sha() -> str:
    """Get the commit SHA that the shared-workflows `v1` tag points at.

    Not `main`. The pins this script writes carry a trailing `# v1`
    comment, and Renovate resolves that comment against the real tag. A
    main SHA therefore hands callers a pin that Renovate later rewrites
    BACKWARDS to wherever `v1` sits -- which on 2026-08-20 was a tree
    without renovate-review.yml in it, so the caller's workflow died at
    startup and posted no commit status. scripts/lib.sh has always
    resolved the tag; this is the same rule for the zensical rollout.

    .github/workflows/release-v1.yml keeps `v1` level with `main`, so in
    practice the two agree -- this makes the pin correct by construction
    rather than by timing.
    """
    r = gh(["api", f"repos/{SHARED_WORKFLOWS_REPO}/commits/v1"])
    if r.returncode != 0:
        raise SystemExit(f"could not fetch shared-workflows v1 SHA: {r.stderr}")
    return json.loads(r.stdout)["sha"]


def render_template(name: str, sha: str, publish: bool, allow_no_pages: bool) -> str:
    text = (TEMPLATES / name).read_text()
    text = text.replace("<SHA>", sha)
    if name == "docs.yml" and not publish:
        # The reusable build jobs only need the caller's read grant.
        text = text.replace("      pages: write\n      id-token: write\n", "")
        text = text.replace("build, then deploy to GitHub Pages.", "build only.")
        text = text.replace(
            "with:\n      publish: ${{ github.event_name != 'pull_request' }}",
            "with:\n      publish: false",
        )
    if name == "docs-standard-check.yml" and allow_no_pages:
        text = text.replace(
            f"uses: LukeEvansTech/shared-workflows/.github/workflows/zensical-drift-check.yml@{sha} # v1",
            f"uses: LukeEvansTech/shared-workflows/.github/workflows/zensical-drift-check.yml@{sha} # v1\n    with:\n      allow-no-pages: true",
        )
    return text


def _failure(endpoint: str, detail: str) -> SystemExit:
    # A server message can echo submitted file contents. Report only known causes.
    text = detail.lower()
    for hint, reason in (
        ("rate limit", "rate limit reached"),
        ("rate_limited", "rate limit reached"),
        ("expectedheadoid", "branch head changed"),
        ("stale_data", "branch head changed"),
        ("protected branch", "branch protection"),
        ("workflow scope", "workflow permission required"),
        ("forbidden", "access denied"),
        ("http 403", "access denied"),
        ("http 401", "authentication required"),
        ("http 404", "resource not found or inaccessible"),
    ):
        if hint in text:
            return SystemExit(f"{endpoint} failed ({reason})")
    return SystemExit(
        f"{endpoint} failed. Check permissions and the branch head before retrying."
    )


def _api(endpoint: str, payload: dict | None = None) -> dict:
    args = ["api", endpoint]
    if payload is not None:
        args.extend(["--input", "-"])
    result = gh(args, stdin=json.dumps(payload) if payload is not None else None)
    if result.returncode:
        raise _failure(endpoint, result.stderr + result.stdout)
    response = json.loads(result.stdout)
    if response.get("errors"):
        raise _failure(endpoint, json.dumps(response["errors"]))
    return response


def _snapshot(repo: str) -> tuple[str, str, dict]:
    """Only a complete tree at the observed head can establish absence."""
    owner, name = repo.split("/")
    response = _api(
        "graphql",
        {
            "query": """query($owner: String!, $name: String!) {
          repository(owner: $owner, name: $name) {
            defaultBranchRef { id target { oid } }
          }
        }""",
            "variables": {"owner": owner, "name": name},
        },
    )
    ref = response["data"]["repository"]["defaultBranchRef"]
    if not ref or not ref.get("id") or not ref.get("target", {}).get("oid"):
        raise SystemExit(f"Cannot identify the default branch for {repo}")
    head = ref["target"]["oid"]
    tree = _api(f"repos/{repo}/git/trees/{head}?recursive=1")
    if tree.get("truncated") is not False or not isinstance(tree.get("tree"), list):
        raise SystemExit(f"Incomplete tree for {repo} at {head}")
    entries = {entry["path"]: entry for entry in tree["tree"]}
    for directory in (".github", ".github/workflows"):
        if directory in entries and entries[directory]["type"] != "tree":
            raise SystemExit(f"Expected a directory at {directory}")
    return ref["id"], head, entries


def _read_blob(repo: str, entry: dict) -> str:
    blob = _api(f"repos/{repo}/git/blobs/{entry['sha']}")
    if blob["encoding"] != "base64" or blob["sha"] != entry["sha"]:
        raise SystemExit(f"Unexpected blob for {entry['path']}")
    raw = base64.b64decode("".join(blob["content"].split()), validate=True)
    if len(raw) != entry["size"]:
        raise SystemExit(f"Incomplete blob for {entry['path']}")
    return raw.decode()


def _commit(branch: str, head: str, writes: dict[str, str], deletes: list[str]) -> str:
    """Apply replacements and removals together, or reject the entire stale plan."""
    changes = {
        "additions": [
            {"path": path, "contents": base64.b64encode(text.encode()).decode()}
            for path, text in writes.items()
        ],
        "deletions": [{"path": path} for path in deletes],
    }
    result = _api(
        "graphql",
        {
            "query": """mutation($input: CreateCommitOnBranchInput!) {
          createCommitOnBranch(input: $input) { commit { oid } }
        }""",
            "variables": {
                "input": {
                    "branch": {"id": branch},
                    "expectedHeadOid": head,
                    "message": {
                        "headline": "ci: apply the shared docs, lint and Renovate standard"
                    },
                    "fileChanges": changes,
                }
            },
        },
    )
    oid = result["data"]["createCommitOnBranch"]["commit"]["oid"]
    if not oid:
        raise SystemExit("GitHub did not confirm the rollout commit")
    return oid


SUPERSEDED_DEPLOY_WORKFLOWS = [
    ".github/workflows/deploy-docs.yml",
    ".github/workflows/psreddit-deploy-docs.yml",
    ".github/workflows/ddcu-deploy-docs.yml",
]
SUPERSEDED_LINT_WORKFLOWS = [
    ".github/workflows/ddcu-lint.yml",
]


OBSOLETE = SUPERSEDED_DEPLOY_WORKFLOWS + SUPERSEDED_LINT_WORKFLOWS + [RENOVATE_LEGACY]


def apply(repo: str, publish: bool, allow_no_pages: bool, dry_run: bool) -> None:
    sha = get_v1_sha()
    print(f"shared-workflows v1 SHA: {sha}")
    print(
        f"Applying standard to {repo} (publish={publish}, allow_no_pages={allow_no_pages})"
    )
    desired = {
        f".github/workflows/{name}": render_template(name, sha, publish, allow_no_pages)
        for name in ("docs.yml", "lint.yml", "docs-standard-check.yml")
    }
    for name in (".markdownlint.yml", ".editorconfig"):
        desired[name] = (TEMPLATES / name).read_text()

    branch, head, entries = _snapshot(repo)
    for path in [*desired, RENOVATE_TARGET, *OBSOLETE]:
        if path in entries and entries[path]["mode"] != "100644":
            raise SystemExit(f"Unexpected file mode for {path}")
    if RENOVATE_TARGET in entries and RENOVATE_LEGACY in entries:
        raise SystemExit("Both Renovate configs exist. Reconcile them before rollout.")

    current = {
        path: _read_blob(repo, entries[path])
        for path in [*desired, RENOVATE_TARGET, RENOVATE_LEGACY]
        if path in entries
    }
    desired[RENOVATE_TARGET] = _renovate(current)
    writes = {path: text for path, text in desired.items() if current.get(path) != text}
    deletes = [path for path in OBSOLETE if path in entries]
    for path in desired:
        if path not in writes:
            print(f"  {path}: NO-CHANGE")
        elif dry_run:
            print(
                f"  {path}: WOULD WRITE ({'update' if path in entries else 'create'})"
            )
    if dry_run:
        for path in deletes:
            print(f"  {path}: WOULD DELETE")
    elif writes or deletes:
        oid = _commit(branch, head, writes, deletes)
        print(f"  OK {oid} ({len(writes)} written, {len(deletes)} removed)")


def _renovate(current: dict[str, str]) -> str:
    canonical_text = (TEMPLATES / RENOVATE_TARGET).read_text()
    canonical = json.loads(_strip_jsonc(canonical_text))
    existing_raw = current.get(RENOVATE_TARGET, current.get(RENOVATE_LEGACY))
    if existing_raw is None:
        return canonical_text
    try:
        existing = json.loads(_strip_jsonc(existing_raw))
    except ValueError as exc:
        raise SystemExit("Cannot parse the existing Renovate config") from exc
    if not isinstance(existing, dict) or not isinstance(
        existing.get("extends", []), list
    ):
        raise SystemExit("Invalid Renovate config or extends list")
    extends = existing.setdefault("extends", [])
    missing = [item for item in canonical["extends"] if item not in extends]
    if not missing and RENOVATE_TARGET in current:
        return existing_raw
    extends.extend(missing)
    if existing == canonical:
        return canonical_text
    return _format_renovate(existing)


def _format_renovate(data: dict) -> str:
    """Format .renovaterc.json5 matching prettier defaults: 2-space indent, short arrays inline.

    Specifically inlines top-level `extends` array since prettier collapses arrays
    that fit within the default print width (80 chars).
    """
    # Build manually: each top-level key on its own line, extends inline if short
    lines = ["{"]
    keys = list(data.keys())
    for i, k in enumerate(keys):
        v = data[k]
        # Format value
        if (
            k == "extends"
            and isinstance(v, list)
            and all(isinstance(x, str) for x in v)
        ):
            inline = "[" + ", ".join(json.dumps(x) for x in v) + "]"
            line = f"  {json.dumps(k)}: {inline}"
        else:
            # Generic JSON encode, indent=2 then re-indent
            encoded = json.dumps(v, indent=2)
            # Re-indent every line by 2 spaces after the first
            encoded_lines = encoded.splitlines()
            encoded_lines = [encoded_lines[0]] + ["  " + ln for ln in encoded_lines[1:]]
            line = f"  {json.dumps(k)}: " + "\n".join(encoded_lines)
        if i < len(keys) - 1:
            line += ","
        lines.append(line)
    lines.append("}")
    return "\n".join(lines) + "\n"


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--repo", required=True, help="owner/name")
    publish_group = p.add_mutually_exclusive_group()
    publish_group.add_argument(
        "--publish",
        dest="publish",
        action="store_const",
        const=True,
        default=None,
        help="force publish=true. Default: auto (false for build-only repos)",
    )
    publish_group.add_argument(
        "--no-publish",
        dest="publish",
        action="store_const",
        const=False,
        help="force publish=false (build-only)",
    )
    p.add_argument(
        "--allow-no-pages",
        action="store_true",
        help="add `allow-no-pages: true` to drift-check caller (auto-enabled for build-only repos)",
    )
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    publish, allow_no_pages = resolve_publish_flags(
        args.repo, args.publish, args.allow_no_pages
    )
    if args.repo in REPOS_BUILD_ONLY and args.publish is None:
        print(
            f"note: {args.repo} is build-only -> publish=false, allow-no-pages=true (auto)"
        )
    elif args.repo in REPOS_BUILD_ONLY and args.publish is True:
        print(
            f"WARNING: --publish forced on build-only repo {args.repo}; "
            "Configure Pages will fail unless Pages is enabled"
        )
    apply(args.repo, publish, allow_no_pages, args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
