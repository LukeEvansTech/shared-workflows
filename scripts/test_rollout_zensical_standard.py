"""Tests for atomic rollouts and resolve_publish_flags in rollout_zensical_standard.py.

Guards against the 2026-06-07 regression where a rollout without --no-publish
silently flipped build-only repos to publish=true (Configure Pages then fails
because Pages is disabled). See memory project_buildonly_rollout_gotcha.
"""

import base64
import json
import subprocess

import pytest
import rollout_zensical_standard as rollout
import sync_markdownlint
from audit_zensical_standard import REPOS_BUILD_ONLY, REPOS_PUBLISHING
from rollout_zensical_standard import render_template, resolve_publish_flags

BUILD_ONLY = REPOS_BUILD_ONLY[0]
PUBLISHING = REPOS_PUBLISHING[0]


def test_docs_caller_permissions_follow_publication():
    for publish in (False, True):
        text = render_template("docs.yml", "a" * 40, publish, not publish)
        main, pull_request = text.split("  docs-pr:")
        assert ("pages: write" in main) == publish
        assert ("id-token: write" in main) == publish
        assert ("publish: ${{" in main) == publish
        assert ("\n      publish: false" in main) != publish
        assert "contents: read" in main
        assert "publish: false" in pull_request
        assert "contents: read" in pull_request
        assert ": write" not in pull_request


def test_build_only_defaults_to_no_publish_and_allow_no_pages():
    # No flags given: build-only repo must NOT publish and must allow no pages.
    assert resolve_publish_flags(BUILD_ONLY, None, False) == (False, True)


def test_publishing_repo_defaults_to_publish():
    assert resolve_publish_flags(PUBLISHING, None, False) == (True, False)


def test_explicit_no_publish_on_publishing_repo_is_honored():
    assert resolve_publish_flags(PUBLISHING, False, False) == (False, False)


def test_explicit_publish_on_build_only_is_honored_but_still_allows_no_pages():
    # Operator override wins for publish, but allow-no-pages stays true (harmless;
    # only relaxes the drift Pages check) so the combo can't half-break.
    assert resolve_publish_flags(BUILD_ONLY, True, False) == (True, True)


def test_allow_no_pages_flag_respected_for_publishing_repo():
    assert resolve_publish_flags(PUBLISHING, None, True) == (True, True)


def test_unknown_repo_preserves_historical_publish_default():
    assert resolve_publish_flags("LukeEvansTech/some-brand-new-repo", None, False) == (
        True,
        False,
    )


def test_every_build_only_repo_resolves_to_no_publish_by_default():
    for repo in REPOS_BUILD_ONLY:
        assert resolve_publish_flags(repo, None, False) == (False, True), repo


def test_docs_targets_follow_renames_and_retirements():
    targets = REPOS_PUBLISHING + REPOS_BUILD_ONLY
    assert len(targets) == len(set(targets))
    assert sorted(sync_markdownlint.REPOS) == sorted(targets)
    assert "LukeEvansTech/purview-sensitivity-label-sync" in REPOS_PUBLISHING
    assert "codelooks-com/terraform-github" in REPOS_BUILD_ONLY
    assert set(targets).isdisjoint(
        {
            "LukeEvansTech/M365LabelSync",
            "LukeEvansTech/github-infrastructure",
            "LukeEvansTech/purview-content-explorer-helpers",
            "LukeEvansTech/terraform-dns",
        }
    )


@pytest.mark.parametrize(
    "repo",
    [
        "codelooks-com/terraform-github",
        "CodeLooks-com/terraform-github",
        "LukeEvansTech/github-infrastructure",
    ],
)
def test_transferred_repository_stays_build_only(repo):
    assert resolve_publish_flags(repo, None, False) == (False, True)
    assert resolve_publish_flags(repo, True, False) == (True, True)


TARGET = rollout.RENOVATE_TARGET
LEGACY = rollout.RENOVATE_LEGACY
OLD = ".github/workflows/deploy-docs.yml"
DOCS = ".github/workflows/docs.yml"
CUSTOM = """{extends: ['local'], labels: ['custom'], enabled: false}"""


class Repository:
    """An immutable read snapshot and a branch that can move before commit."""

    def __init__(self, monkeypatch, files):
        self.files = files
        self.commits = []
        self.head = "a" * 40
        self.blobs = {}
        self.fail = None
        self.edit = None
        monkeypatch.setattr(rollout, "gh", self.request)

    def request(self, args, stdin=None):
        assert args[0] == "api"
        url = args[1]
        if url == "graphql":
            assert args[2:] == ["--input", "-"]
            result = self.graphql(json.loads(stdin))
        elif url == f"repos/{rollout.SHARED_WORKFLOWS_REPO}/commits/v1":
            result = {"sha": "c" * 40}
        elif url == f"repos/demo/project/git/trees/{self.head}?recursive=1":
            self.blobs = {f"{i:040x}": path for i, path in enumerate(self.files, 1)}
            result = {
                "truncated": self.fail == "tree",
                "tree": [
                    {
                        "path": path,
                        "sha": sha,
                        "size": len(self.files[path].encode()),
                        "mode": "120000" if self.fail == "link" else "100644",
                        "type": "blob",
                    }
                    for sha, path in self.blobs.items()
                ],
            }
        else:
            assert url.startswith("repos/demo/project/git/blobs/")
            sha = url.split("/")[-1]
            path = self.blobs[sha]
            if self.fail == path:
                self.fail = None  # A second read would succeed.
                return subprocess.CompletedProcess(args, 1, "", "unavailable")
            content = base64.b64encode(self.files[path].encode()).decode()
            result = {"sha": sha, "encoding": "base64", "content": content}
        return subprocess.CompletedProcess(args, 0, json.dumps(result), "")

    def graphql(self, request):
        variables = request["variables"]
        if "input" not in variables:
            assert variables == {"owner": "demo", "name": "project"}
            ref = {"id": "branch", "target": {"oid": self.head}}
            return {"data": {"repository": {"defaultBranchRef": ref}}}
        assert "createCommitOnBranch" in request["query"]
        plan = variables["input"]
        self.commits.append(plan)
        assert plan["branch"] == {"id": "branch"}
        if self.edit:
            self.files[TARGET] = self.edit
            self.head = "b" * 40
        if plan["expectedHeadOid"] != self.head or self.fail == "commit":
            return {"errors": [{"message": "Rejected"}]}
        changes = plan["fileChanges"]
        for item in changes["deletions"]:
            del self.files[item["path"]]
        for item in changes["additions"]:
            self.files[item["path"]] = base64.b64decode(item["contents"]).decode()
        self.head = "d" * 40
        return {"data": {"createCommitOnBranch": {"commit": {"oid": self.head}}}}


def run_rollout(dry_run=False):
    rollout.apply("demo/project", publish=True, allow_no_pages=False, dry_run=dry_run)


@pytest.mark.parametrize("failure", [TARGET, LEGACY, "tree", "link"])
def test_uncertain_reads_never_write(monkeypatch, failure):
    files = {LEGACY if failure == LEGACY else TARGET: CUSTOM, OLD: "still needed"}
    repo = Repository(monkeypatch, files.copy())
    repo.fail = failure
    with pytest.raises(SystemExit):
        run_rollout()
    assert repo.files == files
    assert not repo.commits


@pytest.mark.parametrize("before", [{TARGET: CUSTOM}, {LEGACY: CUSTOM}, {}])
def test_concurrent_edit_rejects_entire_commit(monkeypatch, before):
    files = {**before, OLD: "still needed"}
    repo = Repository(monkeypatch, files.copy())
    repo.edit = '{"labels": ["added later"]}'
    with pytest.raises(SystemExit):
        run_rollout()
    assert len(repo.commits) == 1
    assert repo.commits[0]["expectedHeadOid"] == "a" * 40
    assert repo.files == {**files, TARGET: repo.edit}


@pytest.mark.parametrize(
    "config", [{TARGET: "{"}, {TARGET: "[]"}, {TARGET: CUSTOM, LEGACY: CUSTOM}]
)
def test_invalid_or_ambiguous_config_aborts_before_cleanup(monkeypatch, config):
    repo = Repository(monkeypatch, {**config, OLD: "keep"})
    with pytest.raises(SystemExit):
        run_rollout()
    assert not repo.commits
    assert repo.files == {**config, OLD: "keep"}


@pytest.mark.parametrize("source", [LEGACY, TARGET])
def test_atomic_retry_preserves_custom_settings(monkeypatch, source, capsys):
    files = {source: CUSTOM, OLD: "old", ".github/workflows/ddcu-lint.yml": "lint"}
    repo = Repository(monkeypatch, files.copy())
    run_rollout(dry_run=True)
    preview = capsys.readouterr().out
    assert f"{OLD}: WOULD DELETE" in preview and f"{DOCS}: WOULD WRITE" in preview
    assert not repo.commits
    repo.fail = "commit"
    with pytest.raises(SystemExit):
        run_rollout()
    assert repo.files == files
    assert len(repo.commits) == 1
    repo.fail = None
    run_rollout()
    assert len(repo.commits) == 2
    assert OLD not in repo.files and LEGACY not in repo.files
    assert ".github/workflows/ddcu-lint.yml" not in repo.files
    assert ".github/workflows/lint.yml" in repo.files
    assert "c" * 40 in repo.files[DOCS]
    config = json.loads(repo.files[TARGET])
    assert config == {
        "labels": ["custom"],
        "enabled": False,
        "extends": ["local", "github>LukeEvansTech/renovate-config"],
    }
    run_rollout()
    assert len(repo.commits) == 2


def test_absent_config_converges_and_conforming_comments_survive(monkeypatch):
    repo = Repository(monkeypatch, {})
    run_rollout()
    assert repo.files[TARGET] == (rollout.TEMPLATES / TARGET).read_text()
    repo.files[TARGET] = "// Keep this comment\n" + repo.files[TARGET]
    run_rollout()
    assert len(repo.commits) == 1
    assert repo.files[TARGET].startswith("// Keep")


def test_cleanup_alone_is_a_checked_commit(monkeypatch):
    repo = Repository(monkeypatch, {})
    run_rollout()
    repo.files[OLD] = "superseded"
    repo.fail = "commit"
    with pytest.raises(SystemExit):
        run_rollout()
    assert repo.files[OLD] == "superseded"
    repo.fail = None
    run_rollout()
    assert OLD not in repo.files
    assert repo.commits[-1]["fileChanges"]["additions"] == []


def test_migration_keeps_comment_like_text_in_strict_json(monkeypatch):
    strings = [
        "https://example.org/key:",
        "/* not a comment */, ]",
        r"(?<value>\S+)//",
        """a'b"c""",
    ]
    managers = [{"matchStrings": strings}]
    repo = Repository(monkeypatch, {LEGACY: json.dumps({"customManagers": managers})})
    run_rollout()
    assert json.loads(repo.files[TARGET])["customManagers"] == managers
    assert LEGACY not in repo.files


def test_cli_write_failure_reports_cause_without_echoing_payload(monkeypatch):
    repo = Repository(monkeypatch, {OLD: "keep"})

    def reject(args, stdin=None):
        if stdin and "mutation" in stdin:
            return subprocess.CompletedProcess(
                args, 1, "", "gh: private details (HTTP 403)"
            )
        return repo.request(args, stdin)

    monkeypatch.setattr(rollout, "gh", reject)
    with pytest.raises(SystemExit, match="access denied") as error:
        run_rollout()
    assert "private details" not in str(error.value)
    assert repo.files == {OLD: "keep"}
