# AGENTS.md

## What this repository is

Central **reusable GitHub Actions workflows + a "zensical docs standard"** shared across repos in the `LukeEvansTech` and `codelooks-com` orgs. Nothing here runs on a server — repos consume it two ways:

1. **Reusable workflows** (`.github/workflows/*.yml` with `on: workflow_call`) that caller repos invoke via a thin `uses:` stub.
2. **A conformance standard** (canonical `templates/`, enforced by a drift check, propagated by rollout scripts).

The golden rule: **fix things in the reusable/template here, never by duplicating logic into caller repos.** Callers are deliberately thin.

## Architecture — the two-layer model

```text
shared-workflows (this repo, source of truth)
  .github/workflows/super-linter.yml      ← reusable: style/format lint
  .github/workflows/zensical.yml          ← reusable: build/deploy docs site (GitHub Pages)
  .github/workflows/zensical-drift-check.yml ← reusable: enforce the standard on a caller repo
  .github/workflows/security-scans.yml    ← reusable: Checkov + Trivy → SARIF
  .github/workflows/renovate-review.yml   ← reusable: Claude reviews Renovate PRs
  .github/workflows/release-v1.yml        ← self: force-moves the `v1` tag to main
        ▲ SHA-pinned `uses:` (with `# v1` comment)
        │
caller repo: .github/workflows/{lint,docs,docs-standard-check,renovate-review}.yml  ← thin stubs
```

- Callers **SHA-pin** the reusable with a trailing `# v1` comment (Renovate bumps both SHA and comment when the `v1` tag moves). Tag-pins fail the drift check.
- **Self-CI:** `lint-self.yml` runs `super-linter.yml` against this repository; `meta-actionlint.yml` actionlints the workflows. Both must stay green.
- **Versioning:** `release-v1.yml` moves the `v1` tag — never do it by hand (invariant 7). Breaking changes ship as `v2` (`README.md` § Pinning and versions).

### super-linter.yml (the most-used reusable)

- Pins the super-linter image by SHA (`super-linter/super-linter@<sha> # v8`). The image tag effectively floats unless SHA-pinned — that determinism is the whole point of this reusable.
- **v8 polarity rule:** every `VALIDATE_X` env var must be the same polarity (all true _or_ all false). That is why `VALIDATE_KUBERNETES_KUBECONFORM` defaults `false` — to keep all the explicit `VALIDATE_*: false` lines consistent. Don't mix.
- Disables `BIOME`, `JSCPD`, and the security scanners (`CHECKOV`/`TRIVY`/`GITLEAKS` — owned by `security-scans.yml` to avoid double-runs). Kubeconform is opt-in.
- Reads **per-repo linter configs** from the caller's `.github/linters/` (e.g. `.tflint.hcl`, `.ansible-lint.yml`, `.codespellrc`).
- **Ansible repos:** if the caller has `ansible/requirements.yml`, a step installs collections with `ansible-galaxy ... -p ansible/collections --force` so ansible-lint's `--syntax-check` can resolve them. `--force` is required because some collections ship preinstalled on the runner and would otherwise be skipped (not copied into the workspace the super-linter container mounts).
- `filter-regex-exclude` default excludes `collections/` so vendored collection files aren't linted.
- **Squash-merge pushes are skipped** unless a caller sets `lint-merged-pushes: true`: the
  job-level `if:` drops a push whose head commit GitHub committed (`web-flow`) with a `(#N)`
  reference, because the PR already linted those files. A web-editor commit straight to `main`
  that mentions `(#N)` would also be skipped; rulesets require a PR on `main`, so that takes a
  bypass, and checking the PR association would itself cost a hosted job per push. Every
  reusable job carries a `timeout-minutes` input so a hang can't bill GitHub's 360-minute default.

### renovate-review.yml (Claude reviews Renovate PRs)

Gates Renovate auto-merge on a `claude/renovate-review` commit status.

- Owns the mechanism AND the generic two-thirds of the review prompt. Callers pass `blast-regex` + `forbidden-commands` and keep a `.github/renovate-review-context.md`; everything else is here.
- **The context file is read from the PR's BASE commit**, not the checked-out head. It is part of the reviewer's instructions, so reading it from the head would let a PR rewrite the rules it is about to be judged by. Consequence: edits to a context file only take effect once merged.
- Keep the jobs separate. Preparation opens the pending status and examines the base
  checkout. Analysis gets only read permissions and an explicit workflow token. Publication
  uses a fresh runner and checks out nothing. The two other jobs stay on hosted runners unless a
  private caller sets `self-host-verdict`.
- **`scripts/review_verdict.py`** runs at `job.workflow_sha` in both of those jobs. Keep the
  event diff fingerprint, run reservation, selected comment and status checks together.
  Reuse only the current bot comment with a matching fingerprint, never a PR approval or
  the free text of the findings. Keep `pr-reviews` in sync with the comment format.
- Analysis returns `verdict` (`safe` or `changes`) and `comment` as JSON. The publisher takes
  the commit from the event and checks that it is still the PR head. Validate
  these fields and the bounded usage counters again on the publisher. A failed job,
  missing verdict, changed comment or failed comment update must block the check.
  Exercise these paths in `scripts/test_review_cache.py` and `scripts/test_review_status.py`.
- **`scripts/review-lookup.sh`** is the reviewer's helper for release notes, upstream files and
  history. The workflow fetches it at `job.workflow_sha` into `RUNNER_TEMP` before the review. Its
  subcommands use fixed read-only commands and take plain values, no options. When the
  prompt needs a new kind of lookup, add a subcommand (with a test in
  `scripts/test_review_lookup.py`); do not add a general command such as `gh api`, `git log` or
  `curl` to `--allowedTools`. Any command the prompt names must be on that list.
- `anthropics/claude-code-action` is pinned here, so Renovate bumps it once instead of four times.
- Keep the `renovate-review/rerun` label until the run publishes a fresh verdict.
  See `README.md` for caller permissions, stale workflows and failure handling.

### The "zensical docs standard" + drift check

`scripts/zensical_drift.py` is the enforcement engine (run by `zensical-drift-check.yml`). It checks a target repository for:

- **pin** — `docs/requirements.txt` is exactly `zensical==X.Y.Z`
- **palette** — `docs/zensical.toml` has light+dark palette with nested `[project.theme.palette.toggle]`
- **workflows** — the three required caller workflows exist and are 40-hex SHA-pinned to this repo's reusables
- **markdownlint** — the repo's root `.markdownlint.yml` is **byte-identical (SHA-256)** to `templates/.markdownlint.yml`
- **site_url** — lowercase host

Per-repo linter rule overrides go in the caller's `.github/linters/`; markdownlint is the exception — it's a single canonical file, drift-checked.

## Commands

No task runner. The tests need `pytest` from `requirements/test.lock`. Scripts are Python 3 stdlib + the authenticated `gh` CLI.

```bash
# Run the drift-check unit tests (fixtures: tests/fixtures/zensical/{good,bad-*})
python3 -m pytest scripts/test_zensical_drift.py -q
python3 -m pytest scripts/test_zensical_drift.py -q -k markdownlint   # single test

# Drift-check one repo locally (clone it first, point --repo-root at it)
python3 scripts/zensical_drift.py --repo-root /path/to/clone --repo owner/name [--allow-no-pages]

# Read-only drift audit across all listed repos (clones each shallow, runs the check)
python3 scripts/audit_zensical_standard.py

# Apply the full standard to ONE repo — commits DIRECTLY to its default branch via gh API
python3 scripts/rollout_zensical_standard.py --repo owner/name [--dry-run] [--no-publish] [--allow-no-pages]

# Propagate ONLY the markdownlint template to all listed repos (see invariant below before using)
python3 scripts/sync_markdownlint.py
```

- `actionlint` validates the workflows locally; CI does this via `meta-actionlint.yml`.
- Always run `gh` with a token that has `workflow` scope — the rollout writes `.github/workflows/*` via the contents API.

## Critical invariants & gotchas

1. **Never run `sync_markdownlint.py` alone.** Each caller's drift check compares against the
   template **at the SHA that repository is pinned to** — not `main`. Changing
   `templates/.markdownlint.yml` only drifts a repository once it's re-pinned to a newer SHA.
   `rollout_zensical_standard.py` is what binds the two together (re-pins the caller SHAs
   **and** syncs the config in the same pass). Syncing the config without bumping the pins
   makes the config disagree with the pinned template → drift fails. Editing the template
   therefore also means updating the matching `tests/fixtures/zensical/*/.markdownlint.yml`
   fixtures (all but `bad-markdownlint`).

2. **Repository classification lives in `scripts/audit_zensical_standard.py`** — `REPOS_PUBLISHING` (publish docs) vs `REPOS_BUILD_ONLY` (build-only, rolled out with `--allow-no-pages`). The rollout uses this classification to choose its flags. The markdownlint and Mermaid sync scripts use the same lists. Keep redirected names out of the lists so that each repository is processed once.

3. **`rollout_zensical_standard.py` commits straight to each repository's default branch** via GitHub's `createCommitOnBranch`. It pins templates to the shared `v1` SHA, reads the target at one commit and submits replacements and removals together. A changed branch head rejects the commit. Inspect the new head and rerun with `--dry-run` before retrying. A conforming repository needs no commit.

4. **Permissions:** every workflow uses top-level `permissions: contents: read` with job-level write scopes (zizmor `excessive-permissions`, CHECKOV `CKV2_GHA_1`). A caller must grant the lint job ≥ the perms the reusable needs, or the run fails with `startup_failure`.

5. **codespell scans the whole workspace tree** and ignores `FILTER_REGEX_EXCLUDE`. To stop it spell checking vendored/generated files (e.g. installed Ansible collections), add a per-repo `.github/linters/.codespellrc` with `skip = ...` (and `ignore-words-list` for domain false positives).

6. **All `uses:` must be 40-hex SHA-pinned** with a `# vN` comment — the drift check enforces this on callers, and zizmor/`unpinned-uses` enforces it here.

7. **`v1` is moved by CI, and only for the consumed surface.** `release-v1.yml`
   force-moves the annotated tag on any push to `main` touching
   `.github/workflows/**`, `scripts/**`, `templates/**` or `requirements/ansible.lock` —
   exactly what a pinned caller executes, installs from or is compared against (`scripts/`
   and the lock are read at `job.workflow_sha`; `templates/.markdownlint.yml` is compared
   at the pinned SHA). A documentation
   commit therefore leaves the tag behind on purpose, and it is still byte-identical
   to `main` for every caller. **Add a path there if a new reusable starts reading one
   at `job.workflow_sha`**, or `v1` goes stale and Renovate rewrites caller pins
   backwards onto it (`README.md` § Why it exists).

8. **Caller pins are stamped from the `v1` tag, not `main` HEAD.**
   `scripts/lib.sh` and `rollout_zensical_standard.py` both resolve `v1`.

9. **Python packages install from a lock.** Workflows here use `requirements/*.lock` with
   `--require-hashes --only-binary :all:`. The one exception is a docs caller without a
   `requirements.lock`. Change a version in the `.in` file and rebuild the lock with the
   command in its header; `scripts/test_requirement_locks.py` checks that both agree.
   The docs jobs install into a new virtual environment in `RUNNER_TEMP`, because pip checks
   only the hashes of what it installs. The `Install zensical` step is the same in both jobs;
   change both.

10. **Write nothing of ours into a caller's checkout to read it back.** The caller's tree can
    already hold any path there. Fetch a file of this repository at `job.workflow_sha` into
    `RUNNER_TEMP`, as `super-linter.yml` and `renovate-review.yml` do. A second checkout needs
    the caller's tree in a folder of its own, as in `zensical-drift-check.yml`.

## Where to look

- `docs/spec.md` — original design (goal, non-goals, soft-launch-then-graduate rollout philosophy).
- `README.md` — caller copy/paste snippets and input reference (note: its `filter-regex-exclude` default text predates the `collections` addition).
- `tests/fixtures/zensical/` — `good` (fully conformant) + one `bad-*` per drift dimension; the harness asserts each `bad-*` fails on its own axis only.
