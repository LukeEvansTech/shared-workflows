"""Tests for review-lookup.sh.

`gh` is replaced by a stub that records its arguments, so nothing here touches
the network. The history lookups run real Git in a throwaway repository.
"""

import json
import os
import shlex
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).with_name("review-lookup.sh")
SHA_A = "a" * 40
SHA_B = "b" * 40


def _release(tag, prerelease=False):
    return {
        "tag_name": tag,
        "published_at": "2026-01-01T00:00:00Z",
        "prerelease": prerelease,
        "html_url": f"https://example.invalid/{tag}",
        "body": f"notes for {tag}",
    }


RELEASES = [_release(tag) for tag in ("v1.3.0", "v1.2.0", "v1.1.0", "v1.0.0")]


@pytest.fixture(name="lookup")
def _lookup(tmp_path):
    """Return a runner giving (completed process, recorded `gh` arguments)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    response = tmp_path / "response"
    response.write_text(json.dumps(RELEASES), encoding="utf-8")
    stub = bin_dir / "gh"
    stub.write_text(
        '#!/usr/bin/env bash\nprintf "%s\\n" "$@" >>"$GH_CALLS"\ncase "$*" in *"&page=2"*) cat "$GH_RESPONSE.2" ;; *) cat "$GH_RESPONSE" ;; esac\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    script = tmp_path / SCRIPT.name
    script.write_text(
        SCRIPT.read_text(encoding="utf-8").replace(
            "gh api --method", f"{shlex.quote(str(stub))} api --method"
        ),
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "GH_CALLS": str(calls),
        "GH_RESPONSE": str(response),
        "GITHUB_REPOSITORY": "octo/demo",
    }

    def run(*args, cwd=tmp_path):
        result = subprocess.run(
            ["bash", str(script), *args],
            capture_output=True,
            text=True,
            env=env,
            cwd=cwd,
        )
        recorded = calls.read_text(encoding="utf-8") if calls.exists() else ""
        return result, recorded.splitlines()

    return run


@pytest.mark.parametrize(
    "args, endpoint",
    [
        (["pr-reviews", "12"], "repos/octo/demo/issues/12/comments"),
        (
            ["pr-changes", SHA_A, SHA_B],
            f"repos/octo/demo/compare/{SHA_A}...{SHA_B}",
        ),
        (
            ["releases", "org/app", "v1.0.0", "v1.3.0"],
            "repos/org/app/releases?per_page=100&page=1",
        ),
        (
            ["commits", "org/app", "chart/v1", "v2+build"],
            "repos/org/app/compare/chart%2Fv1...v2%2Bbuild",
        ),
        (["list", "org/app", "v1"], "repos/org/app/contents/"),
        (["list", "org/app", "v1", "docs"], "repos/org/app/contents/docs"),
        (["file", "org/app", "v1", "a/B.md"], "repos/org/app/contents/a/B.md"),
        (["issues", "org/app", "v1.2.0"], "search/issues"),
    ],
)
def test_small_lookups_use_one_fixed_get(lookup, args, endpoint, tmp_path):
    if args[0] == "pr-reviews":
        (tmp_path / "response").write_text("[[]]", encoding="utf-8")
    result, calls = lookup(*args)
    assert result.returncode == 0, result.stderr
    assert calls[:3] == ["api", "--method", "GET"]
    assert endpoint in calls
    assert calls.count("api") == 1


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["unknown"],
        ["pr-reviews"],
        ["pr-reviews", "12", "extra"],
        ["pr-reviews", "12/files"],
        ["pr-changes", "main", SHA_B],
        ["releases", "org/app", "v1.0.0"],
        ["releases", "org", "v1.0.0", "v1.1.0"],
        ["releases", "org/..", "v1.0.0", "v1.1.0"],
        ["releases", "org/app/extra", "v1.0.0", "v1.1.0"],
        ["releases", "https://example.invalid/org/app", "v1", "v2"],
        ["commits", "org/app", "--input", "v2"],
        ["commits", "org/app", "v1", "v2?page=2"],
        ["list", "org/app", "v1", "../other"],
        ["file", "org/app", "v1", "docs/../../other"],
        ["file", "org/app", "v1", "-X"],
        ["file", "org/app", "v1\nv2", "README.md"],
        ["issues", "org/app", "two words"],
        ["issues", "org/app", "repo:other/app"],
        ["history", "--all"],
        ["show", "HEAD"],
        ["show", "--stat"],
        ["tags", "--all"],
    ],
)
def test_anything_but_the_expected_arguments_is_refused(lookup, args):
    result, calls = lookup(*args)
    assert result.returncode == 2
    assert not calls


def test_previous_workflow_comment(lookup, tmp_path):
    marker = "<!-- claude-renovate-usage -->"
    bot = {"login": "github-actions[bot]"}
    prior = f"Previous result: changes at `{SHA_A}`"
    slot = f"{marker}\n<!-- review-run:12:1 -->\nNo current verdict.\n\n{prior}"
    record = f"<!-- renovate-verdict:11:1 changes {SHA_A} {'a' * 64} -->"
    current = f"{marker}\n{record}\n**Verdict**: Changes required before merge"
    current += f"\n\nReviewed commit `{SHA_A}`"
    for start in (slot, current):
        row = {"user": bot, "body": start + "\n\n```text\nNotes\n```"}
        older = {"user": bot, "body": start.replace("changes", "safe")}
        other = dict(older, user={"login": "someone"})
        pages = [[older], [row, other]]
        (tmp_path / "response").write_text(json.dumps(pages), encoding="utf-8")
        result, calls = lookup("pr-reviews", "12")
        assert result.returncode == 0, result.stderr
        assert "--paginate" in calls and "--slurp" in calls
        assert result.stdout.startswith(f"=== changes commit_id={SHA_A}\n")
        assert "Notes" in result.stdout and "safe" not in result.stdout


def test_releases_span_pages(lookup, tmp_path):
    rows = [_release(f"v{i}") for i in range(102, 0, -1)]
    (tmp_path / "response").write_text(json.dumps(rows[:100]), encoding="utf-8")
    (tmp_path / "response.2").write_text(json.dumps(rows[100:]), encoding="utf-8")
    result, calls = lookup("releases", "org/app", "v1", "v102")
    assert result.returncode == 0, result.stderr
    assert calls.count("api") == 2
    assert result.stdout.count("notes for ") == 101
    assert "notes for v2\n" in result.stdout
    assert "notes for v1\n" not in result.stdout


def test_releases_stop_before_the_old_version(lookup):
    result, _ = lookup("releases", "org/app", "v1.1.0", "v1.3.0")
    assert "notes for v1.3.0" in result.stdout
    assert "notes for v1.2.0" in result.stdout
    assert "notes for v1.1.0" not in result.stdout


def test_releases_name_the_known_tags_when_the_new_one_is_missing(lookup):
    result, _ = lookup("releases", "org/app", "v1.1.0", "1.3.0")
    assert result.returncode != 0
    assert "No release tagged 1.3.0" in result.stderr
    assert "v1.3.0, v1.2.0" in result.stderr


def test_releases_still_show_the_new_one_when_the_old_is_missing(lookup):
    result, _ = lookup("releases", "org/app", "v0.1.0", "v1.2.0")
    assert result.returncode != 0
    assert "No release tagged v0.1.0" in result.stderr
    assert "notes for v1.2.0" in result.stdout
    assert "notes for v1.3.0" not in result.stdout


def test_history_show_and_tags_read_the_checkout(lookup, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.run(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    git("init", "-q")
    (repo / "app.txt").write_text("v2\n", encoding="utf-8")
    git("add", "app.txt")
    git("commit", "-q", "-m", "feat: update Traefik to v2")
    git("commit", "-q", "--allow-empty", "-m", "docs: unrelated")
    git("tag", "v2")
    head = git("rev-parse", "HEAD~1")

    history, _ = lookup("history", "traefik", cwd=repo)
    assert "update Traefik to v2" in history.stdout
    assert "unrelated" not in history.stdout

    show, _ = lookup("show", head, cwd=repo)
    assert "+v2" in show.stdout

    tags, _ = lookup("tags", cwd=repo)
    assert tags.stdout.split() == ["v2"]
