#!/usr/bin/env bash
# Roll out the super-linter caller workflow to all eligible repos in a
# given GitHub owner.
#
# Usage:
#   scripts/rollout-lint-workflow.sh <owner> <local-base-dir> [flags]
#
# Flags:
#   --dry-run            Don't clone, branch, push, or open PRs. Just classify.
#   --include-forks      Include forks (default: skip).
#   --include-empty      Include repos with no primaryLanguage (default: skip).
#   --only <name>        Only process this single repo.
#
# Example:
#   scripts/rollout-lint-workflow.sh LukeEvansTech /Users/luke.evans/GIT/LukeEvansTech --dry-run

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
source "$SCRIPT_DIR/lib.sh"

OWNER=""
BASE_DIR=""
DRY_RUN=0
INCLUDE_FORKS=0
INCLUDE_EMPTY=0
ONLY_REPO=""

while [[ $# -gt 0 ]]; do
	case "$1" in
	--dry-run)
		DRY_RUN=1
		shift
		;;
	--include-forks)
		INCLUDE_FORKS=1
		shift
		;;
	--include-empty)
		INCLUDE_EMPTY=1
		shift
		;;
	--only)
		ONLY_REPO="$2"
		shift 2
		;;
	-h | --help)
		sed -n '2,/^set -euo pipefail/p' "$0" | sed 's/^# \?//' | head -n -1
		exit 0
		;;
	-*)
		echo "Unknown flag: $1" >&2
		exit 2
		;;
	*)
		if [[ -z "$OWNER" ]]; then
			OWNER="$1"
		elif [[ -z "$BASE_DIR" ]]; then
			BASE_DIR="$1"
		else
			echo "Unexpected arg: $1" >&2
			exit 2
		fi
		shift
		;;
	esac
done

if [[ -z "$OWNER" || -z "$BASE_DIR" ]]; then
	echo "Usage: $0 <owner> <local-base-dir> [--dry-run] [--include-forks] [--include-empty] [--only <repo>]" >&2
	exit 2
fi

mkdir -p "$BASE_DIR"
# Keep trailing newlines in the directory name through command substitution.
BASE_DIR=$(CDPATH='' cd -P -- "$BASE_DIR" && printf '%s.' "$PWD")
BASE_DIR=${BASE_DIR%.}

ONBOARDED=()
SKIPPED_ARCHIVED=()
SKIPPED_FORK=()
SKIPPED_EMPTY=()
SKIPPED_ALREADY_HAS=()
NEEDS_REVIEW=()
ERRORS=()

# Pick a descriptive filename for a renamed bespoke lint workflow,
# based on its content. Echoes the new basename (no path).
classify_bespoke_filename() {
	local file="$1"
	if grep -qiE '\b(tflint|terraform|terragrunt|terraform-docs|tfsec|terrascan)\b' "$file"; then
		echo "terraform-lint.yml"
	elif grep -qiE '\b(bicep|az[[:space:]]+bicep|psrule)\b' "$file"; then
		echo "bicep-lint.yml"
	elif grep -qiE '\b(psscriptanalyzer|powershell)\b' "$file"; then
		echo "powershell-lint.yml"
	elif grep -qiE '\b(eslint|prettier|stylelint)\b' "$file"; then
		echo "js-lint.yml"
	elif grep -qiE '\b(pylint|ruff|black|flake8|mypy)\b' "$file"; then
		echo "python-lint.yml"
	elif grep -qiE '\b(hadolint|dockerfile)\b' "$file"; then
		echo "dockerfile-lint.yml"
	elif grep -qiE '\b(markdownlint)\b' "$file"; then
		echo "markdown-lint.yml"
	elif grep -qiE '\b(ansible-lint|ansible)\b' "$file"; then
		echo "ansible-lint.yml"
	else
		echo "bespoke-lint.yml"
	fi
}

# Pick a descriptive workflow `name:` for a renamed bespoke workflow,
# based on the new filename.
classify_bespoke_name() {
	case "$1" in
	terraform-lint.yml) echo "Terraform Lint" ;;
	bicep-lint.yml) echo "Bicep Lint" ;;
	powershell-lint.yml) echo "PowerShell Lint" ;;
	js-lint.yml) echo "JavaScript Lint" ;;
	python-lint.yml) echo "Python Lint" ;;
	dockerfile-lint.yml) echo "Dockerfile Lint" ;;
	markdown-lint.yml) echo "Markdown Lint" ;;
	ansible-lint.yml) echo "Ansible Lint" ;;
	*) echo "Bespoke Lint" ;;
	esac
}

# Echo the first path this script reads or writes in a clone that is a symbolic
# link, relative to the clone. Return 0 for a link, 1 for clean, 2 for an incomplete scan.
# Checks the files on disk and the Git index: a clone made with
# core.symlinks=false holds a link as a plain text file, and only the index
# still says what it is.
find_symlinked_path() {
	local repo_dir="$1"
	local path entry
	for path in .github .github/workflows .github/workflows/lint.yml \
		.github/linters .github/linters/.jscpd.json; do
		if [[ -L "$repo_dir/$path" ]]; then
			echo "$path"
			return 0
		fi
	done
	# Every workflow file: the detection helpers in lib.sh read them all, and a
	# renamed lint.yml gets one of these names.
	# A final empty entry marks successful completion of each NUL-delimited scan.
	if [[ -d "$repo_dir/.github" && ! -x "$repo_dir/.github" ]]; then
		return 2
	fi
	if [[ -e "$repo_dir/.github/workflows" ]]; then
		if ! IFS= read -r -d '' path < <(find "$repo_dir/.github/workflows" -maxdepth 1 -type l \
			\( -iname '*.yml' -o -iname '*.yaml' \) -print0 2>/dev/null && printf '\0'); then
			return 2
		fi
		if [[ -n "$path" ]]; then
			echo "${path#"$repo_dir"/}"
			return 0
		fi
	fi
	while IFS= read -r -d '' entry; do
		[[ -n "$entry" ]] || return 1
		[[ "$entry" == "120000 "* ]] || continue
		path="${entry#*$'\t'}"
		case "${path,,}" in
		.github/workflows/*/*) ;;
		.github | .github/workflows | .github/workflows/*.yml | .github/workflows/*.yaml | .github/linters | .github/linters/.jscpd.json)
			echo "$path"
			return 0
			;;
		esac
	done < <(git -C "$repo_dir" ls-files --stage -z 2>/dev/null && printf '\0')
	return 2
}

echo "Listing repos for $OWNER..."
mapfile -t REPOS < <(gh repo list "$OWNER" --limit 200 \
	--json name,isArchived,isFork,defaultBranchRef,primaryLanguage \
	--jq '.[] | "\(.name)\t\(.isArchived)\t\(.isFork)\t\(.defaultBranchRef.name // "")\t\(.primaryLanguage.name // "")"')

echo "Found ${#REPOS[@]} repos."

# Central repo is special — it IS the workflow target, not a caller.
readonly CENTRAL_REPO="shared-workflows"

for line in "${REPOS[@]}"; do
	IFS=$'\t' read -r name archived fork default_branch primary_lang <<<"$line"

	if [[ -n "$ONLY_REPO" && "$name" != "$ONLY_REPO" ]]; then
		continue
	fi

	if [[ "$name" == "$CENTRAL_REPO" ]]; then
		SKIPPED_ALREADY_HAS+=("$name (central repo — uses local self-reference)")
		continue
	fi
	if [[ "$archived" == "true" ]]; then
		SKIPPED_ARCHIVED+=("$name")
		continue
	fi
	if [[ "$fork" == "true" && "$INCLUDE_FORKS" -ne 1 ]]; then
		SKIPPED_FORK+=("$name")
		continue
	fi
	if [[ -z "$primary_lang" && "$INCLUDE_EMPTY" -ne 1 ]]; then
		SKIPPED_EMPTY+=("$name")
		continue
	fi
	if [[ -z "$default_branch" ]]; then
		ERRORS+=("$name (no default branch — repo possibly empty?)")
		continue
	fi

	repo_dir="$BASE_DIR/$name"
	echo "--- $name (default branch: $default_branch, primary: ${primary_lang:-none})"

	# Clone if missing. Symbolic links are turned off, so Git writes a link in the
	# repository as a small text file. The setting stays in the new clone.
	if [[ ! -d "$repo_dir" ]]; then
		if [[ "$DRY_RUN" -eq 1 ]]; then
			echo "  [dry-run] would clone $OWNER/$name to $repo_dir"
			ONBOARDED+=("$name (dry-run, would clone)")
			continue
		fi
		if ! gh repo clone "$OWNER/$name" "$repo_dir" -- --quiet -c core.symlinks=false; then
			ERRORS+=("$name (clone failed)")
			continue
		fi
	fi

	# Sync default branch
	if [[ "$DRY_RUN" -eq 0 ]]; then
		sync_err=$(
			cd "$repo_dir" &&
				git fetch origin 2>&1 &&
				git checkout "$default_branch" 2>&1 &&
				git branch --set-upstream-to="origin/$default_branch" "$default_branch" 2>/dev/null
			git merge --ff-only "origin/$default_branch" 2>&1
		) || sync_rc=$?
		if [[ "${sync_rc:-0}" -ne 0 ]]; then
			ERRORS+=("$name (sync failed: $(echo "$sync_err" | tail -1))")
			sync_rc=0
			continue
		fi
	fi

	# Stop before the first read of the repository's files if one of the paths
	# used below is a symbolic link. This also covers clones that already existed.
	if link_path=$(find_symlinked_path "$repo_dir"); then
		echo "  ERROR: $link_path is a symbolic link — manual review required"
		NEEDS_REVIEW+=("$name :: $link_path is a symbolic link — manual review")
		continue
	elif [[ $? -ne 1 ]]; then
		NEEDS_REVIEW+=("$name :: incomplete link scan — manual review")
		continue
	fi

	# Already onboarded?
	if has_super_linter_caller "$repo_dir"; then
		SKIPPED_ALREADY_HAS+=("$name")
		continue
	fi

	# Detect replaceable meta-linter workflows (read-only — safe in dry-run)
	replaceable=$(detect_replaceable_lint_workflows "$repo_dir" || true)

	# Dry-run summary path: classify but don't act
	if [[ "$DRY_RUN" -eq 1 ]]; then
		classification="would onboard cleanly"
		actions=()
		if [[ -n "$replaceable" ]]; then
			while IFS= read -r f; do
				[[ -z "$f" ]] && continue
				actions+=("delete $(basename "$f")")
			done <<<"$replaceable"
		fi
		if [[ -f "$repo_dir/.github/workflows/lint.yml" ]] &&
			! grep -q 'LukeEvansTech/shared-workflows' "$repo_dir/.github/workflows/lint.yml"; then
			if workflow_has_deploy_steps "$repo_dir/.github/workflows/lint.yml"; then
				actions+=("MANUAL: lint.yml has deploy steps")
			else
				new_name=$(classify_bespoke_filename "$repo_dir/.github/workflows/lint.yml")
				actions+=("rename lint.yml -> $new_name")
			fi
		fi
		if [[ ${#actions[@]} -gt 0 ]]; then
			classification="${actions[*]}"
		fi
		ONBOARDED+=("$name :: $classification")
		continue
	fi

	# Process: branch, replace MegaLinter, rename other bespoke, write caller
	(
		set -e
		cd "$repo_dir"

		# Reset any leftover branch state
		if git show-ref --verify --quiet refs/heads/chore/add-super-linter; then
			git checkout chore/add-super-linter --quiet
			git reset --hard "origin/$default_branch" --quiet
		else
			git checkout -b chore/add-super-linter --quiet
		fi

		# The checkout above can change the files, so check them again
		if link_path=$(find_symlinked_path "$repo_dir"); then
			echo "  ERROR: $link_path is a symbolic link — manual review required"
			exit 99
		elif [[ $? -ne 1 ]]; then
			echo "  ERROR: incomplete link scan — manual review required"
			exit 98
		fi

		mkdir -p .github/workflows

		# Auto-delete MegaLinter and other replaceable meta-linters
		if [[ -n "$replaceable" ]]; then
			while IFS= read -r f; do
				[[ -z "$f" ]] && continue
				# Safety: never delete a workflow that ALSO contains deploy steps
				if workflow_has_deploy_steps "$f"; then
					echo "  WARN: $f contains deploy steps — leaving alone, will be flagged for review"
				else
					echo "  removing replaceable meta-linter: $f"
					git rm "$f" --quiet
				fi
			done <<<"$replaceable"
		fi

		# Handle filename collision at .github/workflows/lint.yml
		target_lint="$repo_dir/.github/workflows/lint.yml"
		if [[ -f "$target_lint" ]] && ! grep -q 'LukeEvansTech/shared-workflows' "$target_lint"; then
			if workflow_has_deploy_steps "$target_lint"; then
				echo "  ERROR: existing lint.yml contains deploy steps — manual review required"
				exit 99
			fi
			new_name=$(classify_bespoke_filename "$target_lint")
			new_path="$repo_dir/.github/workflows/$new_name"
			if [[ -e "$new_path" ]]; then
				new_name="bespoke-${new_name}"
				new_path="$repo_dir/.github/workflows/$new_name"
			fi
			echo "  renaming existing lint.yml -> $new_name"
			git mv "$target_lint" "$new_path"
			# Update its top-level name: to be distinguishable
			new_display_name=$(classify_bespoke_name "$new_name")
			# Replace exactly the first 'name:' line
			tmp=$(mktemp)
			awk -v new_name="$new_display_name" '
        BEGIN { replaced = 0 }
        /^name:/ && !replaced { print "name: " new_name; replaced = 1; next }
        { print }
      ' "$new_path" >"$tmp"
			mv "$tmp" "$new_path"
			git add "$new_path"
		fi

		# Write the caller
		render_caller_workflow "$default_branch" >"$repo_dir/.github/workflows/lint.yml"
		git add "$repo_dir/.github/workflows/lint.yml"

		# Write per-repo .jscpd.json (threshold 10) if not already present.
		# JSCPD's default 0% threshold is too noisy; super-linter only reads
		# the config from the linted repo, so we ship a stock config per
		# caller. Repo owners can edit it freely.
		mkdir -p "$repo_dir/.github/linters"
		if [[ ! -f "$repo_dir/.github/linters/.jscpd.json" ]]; then
			render_jscpd_config >"$repo_dir/.github/linters/.jscpd.json"
			git add "$repo_dir/.github/linters/.jscpd.json"
		fi

		# Commit
		if git diff --cached --quiet; then
			echo "  nothing to commit (already up-to-date)"
			exit 0
		fi
		if [[ -n "$replaceable" ]]; then
			git commit -m "ci: replace meta-linter with shared super-linter (soft launch)" --quiet
		else
			git commit -m "ci: add super-linter (soft launch via shared reusable workflow)" --quiet
		fi

		git push -u origin chore/add-super-linter --force-with-lease --quiet

		# Open PR (idempotent)
		pr_url=$(gh pr view chore/add-super-linter --json url --jq '.url' 2>/dev/null || true)
		if [[ -z "$pr_url" ]]; then
			pr_url=$(gh pr create \
				--title "ci: add super-linter (soft launch)" \
				--body "Adds soft-launched super-linter via the shared reusable workflow at \`LukeEvansTech/shared-workflows@v1\`. Lint findings appear in the workflow step summary and as a PR comment; failures do not block merges. See https://github.com/LukeEvansTech/shared-workflows/blob/main/docs/spec.md.")
		fi
		echo "  PR: $pr_url"
	) || rc=$?
	rc=${rc:-0}

	if [[ $rc -eq 98 ]]; then
		NEEDS_REVIEW+=("$name :: incomplete link scan — manual review")
		rc=0
		continue
	fi
	if [[ $rc -eq 99 ]]; then
		if link_path=$(find_symlinked_path "$repo_dir"); then
			NEEDS_REVIEW+=("$name :: $link_path is a symbolic link — manual review")
		elif [[ $? -ne 1 ]]; then
			NEEDS_REVIEW+=("$name :: incomplete link scan — manual review")
		else
			NEEDS_REVIEW+=("$name :: lint.yml has deploy steps — manual review")
		fi
		rc=0
		continue
	fi
	if [[ $rc -ne 0 ]]; then
		ERRORS+=("$name (rollout failed with rc=$rc)")
		rc=0
		continue
	fi

	ONBOARDED+=("$name")
	rc=0
done

echo
echo "================ ROLLOUT SUMMARY ($OWNER) ================"
printf "Onboarded (%d):\n" "${#ONBOARDED[@]}"
printf "  %s\n" "${ONBOARDED[@]:-(none)}"
printf "\nSkipped — archived (%d):\n" "${#SKIPPED_ARCHIVED[@]}"
printf "  %s\n" "${SKIPPED_ARCHIVED[@]:-(none)}"
printf "\nSkipped — fork (%d):\n" "${#SKIPPED_FORK[@]}"
printf "  %s\n" "${SKIPPED_FORK[@]:-(none)}"
printf "\nSkipped — empty (%d):\n" "${#SKIPPED_EMPTY[@]}"
printf "  %s\n" "${SKIPPED_EMPTY[@]:-(none)}"
printf "\nSkipped — already onboarded (%d):\n" "${#SKIPPED_ALREADY_HAS[@]}"
printf "  %s\n" "${SKIPPED_ALREADY_HAS[@]:-(none)}"
printf "\nNeeds manual review (%d):\n" "${#NEEDS_REVIEW[@]}"
printf "  %s\n" "${NEEDS_REVIEW[@]:-(none)}"
printf "\nErrors (%d):\n" "${#ERRORS[@]}"
printf "  %s\n" "${ERRORS[@]:-(none)}"
echo "==========================================================="
