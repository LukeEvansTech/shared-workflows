#!/usr/bin/env bash
# Fixed-purpose, read-only lookups for the Renovate reviewer.
#
# Invoked by the reviewer session in .github/workflows/renovate-review.yml (the
# reusable), which fetches this file at `job.workflow_sha` so it always matches
# the pinned workflow. It is the one helper on that session's tool list: each
# subcommand uses fixed `gh api` GETs or a `git` command. Arguments are plain
# values checked against a pattern, never options that are passed on. A new kind
# of lookup is a new subcommand here, not a wider pattern.
#
# Required env (all present by default in the action's session):
#   GH_TOKEN           - token for `gh`
#   GITHUB_REPOSITORY  - owner/repo under review (pr-reviews, pr-changes)

set -euo pipefail
export LC_ALL=C

usage() {
	cat <<'USAGE'
usage: review-lookup.sh <lookup> <arguments>

This repository and pull request:
  pr-reviews <pr number>                    previous workflow verdict, if any
  pr-changes <old commit> <new commit>      files and patches between two commits (full SHAs)
  history <package>                         last 10 commits that mention the package
  show <commit>                             one commit with its patch
  tags                                      newest 50 tags

Upstream repositories on GitHub:
  releases <owner/repo> <old tag> <new tag> release notes after old, up to and including new
  commits <owner/repo> <old ref> <new ref>  commit subjects between two refs
  list <owner/repo> <ref> [<directory>]     file names in a directory (default: root)
  file <owner/repo> <ref> <path>            content of one file
  issues <owner/repo> <word>                issues that mention one word, such as a version
USAGE
}

die() {
	echo "review-lookup: $1" >&2
	exit 2
}

# need <count> <actual>: exact number of arguments after the subcommand.
need() {
	[ "$1" -eq "$2" ] || die "wrong number of arguments (run without arguments for usage)"
}

# check <label> <value> <pattern>: the whole value must match.
check() {
	[[ "$2" =~ ^($3)$ ]] || die "invalid $1"
	[[ "/$2/" != *"/../"* && "/$2/" != *"/./"* ]] || die "invalid $1"
}

check_repo() { check "repository, expected owner/repo" "$1" '[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+'; }
check_ref() { check "tag or ref" "$1" '[A-Za-z0-9@][A-Za-z0-9._/+@-]*'; }
check_path() { check "path" "$1" '[A-Za-z0-9._][A-Za-z0-9._/-]*'; }
check_word() { check "search word" "$1" '[A-Za-z0-9@][A-Za-z0-9._/+@-]*'; }
check_sha() { check "commit, expected a full SHA" "$1" '[0-9a-f]{40}'; }

# Percent-encode one value for use as a single URL path segment.
encode() { jq -rn --arg v "$1" '$v | @uri'; }

get() { gh api --method GET "$@"; }

if [ "$#" -eq 0 ]; then
	usage
	exit 2
fi

lookup="$1"
shift

case "$lookup" in
pr-reviews)
	need 1 "$#"
	check "pull request number" "$1" '[0-9]+'
	get --paginate --slurp "repos/${GITHUB_REPOSITORY:?}/issues/$1/comments" | jq -r '
		[(add // [])[] | select(.user.login == "github-actions[bot]"
		  and (.body | startswith("<!-- claude-renovate-usage -->\n")))]
		| last | select(. != null) | .body | split("\n") as $lines
		| if ($lines[1] | test("^<!-- review-run:[1-9][0-9]*:[1-9][0-9]* -->$")) then
		    ($lines[4] // "" | capture("^Previous result: (?<verdict>safe|changes) at `(?<head>[a-f0-9]{40})`$"))
		  else
		    ($lines[1] | capture("^<!-- renovate-verdict:[1-9][0-9]*:[1-9][0-9]* (?<verdict>safe|changes) (?<head>[a-f0-9]{40}) ([a-f0-9]{64}|none) -->$"))
		  end
		| "=== \(.verdict) commit_id=\(.head)\n\($lines[7:] | join("\n"))"'
	;;
pr-changes)
	need 2 "$#"
	check_sha "$1"
	check_sha "$2"
	get "repos/${GITHUB_REPOSITORY:?}/compare/$1...$2" --jq '
		"status=\(.status) ahead_by=\(.ahead_by) behind_by=\(.behind_by)",
		(.files[]? | "=== \(.filename) (\(.status))\n\(.patch // "(no text patch)")")'
	;;
history)
	need 1 "$#"
	check_word "$1"
	git --no-pager log --oneline --regexp-ignore-case --fixed-strings --grep="$1" -n 10
	;;
show)
	need 1 "$#"
	check "commit, expected a SHA" "$1" '[0-9a-f]{7,40}'
	git --no-pager show --no-ext-diff --no-textconv --stat --patch "$1" --
	;;
tags)
	need 0 "$#"
	git --no-pager for-each-ref --sort=-creatordate --count=50 --format='%(refname:short)' refs/tags
	;;
releases)
	need 3 "$#"
	check_repo "$1"
	check_ref "$2"
	check_ref "$3"
	# The API lists newest first, so the wanted range starts at the new tag and
	# stops before the old one. Releases of other lines published in between are
	# included.
	for page in 1 2 3; do
		rows=$(get "repos/$1/releases?per_page=100&page=$page") || exit 1
		printf '%s\n' "$rows"
		if jq -e --arg old "$2" 'length < 100 or any(.[]; .tag_name == $old)' <<<"$rows" >/dev/null; then
			break
		fi
	done | jq -rs --arg old "$2" --arg new "$3" '
		def show: "=== \(.tag_name) (\(.published_at // "unpublished"))\(if .prerelease then " pre-release" else "" end)\n\(.html_url)\n\(.body // "")\n";
		add | map(.tag_name) as $tags
		| ($tags | index($new)) as $first
		| ($tags | index($old)) as $last
		| if $first == null then
			error("No release tagged \($new) in the newest \(length). Newest tags: \($tags[:30] | join(", ")). Use full review.")
		elif $last == null then
			(.[$first] | show), error("No release tagged \($old) in the newest \(length). Use full review.")
		elif $last <= $first then
			error("Release tags out of order. Use full review.")
		else
			(.[$first:$last][] | show)
		end'
	;;
commits)
	need 3 "$#"
	check_repo "$1"
	check_ref "$2"
	check_ref "$3"
	old=$(encode "$2")
	new=$(encode "$3")
	get "repos/$1/compare/$old...$new" --jq '
		"status=\(.status) total_commits=\(.total_commits) shown=\(.commits | length)",
		(.commits[] | "\(.sha[:12]) \(.commit.message | split("\n")[0])")'
	;;
list)
	[ "$#" -eq 2 ] || [ "$#" -eq 3 ] || die "wrong number of arguments (run without arguments for usage)"
	check_repo "$1"
	check_ref "$2"
	[ "$#" -eq 2 ] || check_path "$3"
	get "repos/$1/contents/${3:-}" -f ref="$2" --jq '
		if type == "array" then .[] | "\(.type) \(.path)" else "\(.type) \(.path)" end'
	;;
file)
	need 3 "$#"
	check_repo "$1"
	check_ref "$2"
	check_path "$3"
	get "repos/$1/contents/$3" -H 'Accept: application/vnd.github.raw+json' -f ref="$2"
	;;
issues)
	need 2 "$#"
	check_repo "$1"
	check_word "$2"
	get search/issues -f q="repo:$1 is:issue \"$2\"" -f per_page=30 --jq '
		"total=\(.total_count)",
		(.items[] | "#\(.number) [\(.state)] \(.title) (\(.created_at[:10]); labels: \([.labels[].name] | join(", ")))")'
	;;
*)
	die "unknown lookup (run without arguments for usage)"
	;;
esac
