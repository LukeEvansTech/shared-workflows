#!/usr/bin/env bash
# Summarize Claude Code usage from the action's execution file.
# Posts (or upserts) a sticky github-actions[bot] issue comment with the usage table.
#
# Invoked by .github/workflows/renovate-review.yml (the reusable), which checks
# this repository out at `job.workflow_sha` so the script always matches the
# pinned workflow. Do NOT copy it back into caller repositories — that
# duplication is what this extraction removed.
#
# The action writes JSON.stringify(messages) -> a JSON ARRAY, so the result
# record must be selected with map()/last, NOT a bare `select()` (that throws
# "Cannot index array with string", which silently broke earlier attempts).
#
# Required env:
#   EXEC_FILE    - path to execution file (steps.claude.outputs.execution_file)
#   MODEL        - model name (steps.model_tier.outputs.model)
#
# Optional env (sticky PR comment as github-actions[bot]):
#   PR           - PR number
#   REPO         - owner/repo
#   GH_TOKEN     - default GITHUB_TOKEN (github.token)
#   USAGE_ID    - sticky comment reserved by this attempt
#   FINGERPRINT - digest of the event diff
#   REVIEW_ID, REVIEW_COMMIT, SHA - resolved verdict and event head

set -u

MARKER="<!-- claude-renovate-usage -->"
out="${GITHUB_STEP_SUMMARY:-/dev/stdout}"

r=""
if [ -n "${EXEC_FILE:-}" ] && [ -f "$EXEC_FILE" ]; then
	r=$(jq -c 'map(select(.type=="result")) | last' "$EXEC_FILE" 2>/dev/null)
fi

if [ -z "$r" ] || [ "$r" = "null" ]; then
	echo "model=${MODEL:-unknown} (no usage data: execution file missing or unparsable)" >>"$out"
	exit 0
fi

# An API-error result (api_error_status set: 429 usage window, 5xx, ...) is a run
# that never reviewed anything, but it still has a result record - so it must be
# excluded here explicitly or its fingerprint gets stored and the next run skips
# Claude on the strength of a review that never happened (seen on 2026-08-17: a
# 429 run posted "Turns 1", all zeros, fingerprint stored). Max-turns overruns
# carry no api_error_status and keep storing theirs, since their verdict was
# posted before the overrun.
api_status=$(printf '%s' "$r" | jq -r '.api_error_status // empty')
if [ -n "$api_status" ]; then
	echo "model=${MODEL:-unknown} (run failed with API error $api_status: $(printf '%s' "$r" | jq -r '.result // "no message"' | head -c 120) - no usage recorded, fingerprint not stored)" >>"$out"
	exit 0
fi

# NOTE: computed fields must guard the source field INSIDE the expression. jq's //
# binds looser than / and *, so a trailing `// 0` does NOT prevent a null/number
# division or multiply error. Use `(.x // 0)/...` not `(.x/...) // 0`.
get() { printf '%s' "$r" | jq -r "$1 // 0"; }

table=$(
	cat <<EOF
| Metric | Value |
|---|---|
| Model | \`${MODEL:-unknown}\` |
| Turns | $(get '.num_turns') |
| Duration | $(get '(.duration_ms // 0)/1000 | floor')s |
| Input tokens | $(get '.usage.input_tokens') |
| Output tokens | $(get '.usage.output_tokens') |
| Cache read | $(get '.usage.cache_read_input_tokens') |
| Cache create | $(get '.usage.cache_creation_input_tokens') |
| Cost (USD) | \$$(get '(.total_cost_usd // 0)|(.*10000|round)/10000') |
EOF
)

# Write to Actions step summary
{
	echo "### Claude Review Usage"
	printf '%s\n' "$table"
} >>"$out"

# Only update the comment reserved by this attempt. Re-read it immediately
# before publication so a later run can take over even on the same head.
if [[ -n "${PR:-}" && -n "${REPO:-}" && "${USAGE_ID:-}" =~ ^[1-9][0-9]*$ ]]; then
	cache=""
	if [[ "${FINGERPRINT:-}" =~ ^[a-f0-9]{64}$ && "${REVIEW_ID:-}" =~ ^[1-9][0-9]*$ &&
		"${REVIEW_COMMIT:-}" =~ ^[a-f0-9]{40}$ && "$REVIEW_COMMIT" == "${SHA:-}" ]]; then
		cache="<!-- fingerprint:$FINGERPRINT review:$REVIEW_ID commit:$REVIEW_COMMIT -->"$'\n'
	fi
	body=$(printf '%s\n%s### Claude Review Usage\n%s' "$MARKER" "$cache" "$table")
	run="<!-- review-run:$GITHUB_RUN_ID:$GITHUB_RUN_ATTEMPT -->"
	path="repos/$REPO/issues/comments/$USAGE_ID"
	if [[ "$(gh pr view "$PR" --repo "$REPO" --json headRefOid --jq .headRefOid)" == "${SHA:-}" ]] &&
		gh api "$path" | jq -e --arg header "$MARKER"$'\n'"$run"$'\n' \
			'.user.login == "github-actions[bot]" and (.body | startswith($header))' >/dev/null; then
		gh api -X PATCH "$path" -f body="$body" >/dev/null || true
	fi
fi
