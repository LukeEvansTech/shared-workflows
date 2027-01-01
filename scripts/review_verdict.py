"""Reserve or resolve the single Renovate verdict comment for a workflow run."""

import hashlib
import json
import os
import re
import subprocess
import sys
import unicodedata
from pathlib import Path

MARKER = "<!-- claude-renovate-usage -->"
BOT = "github-actions[bot]"
CONTEXT = "claude/renovate-review"
SHA = r"[0-9a-f]{40}"
DIFF = r"[0-9a-f]{64}"
RUN = r"[1-9][0-9]*:[1-9][0-9]*"
RECORD = re.compile(
    rf"<!-- renovate-verdict:({RUN}) (safe|changes) ({SHA}) ({DIFF}|none) -->"
)
LIMIT = 8000
SHORTENED = "\n\n[Shortened: this review was longer than the comment allows.]"
LABELS = {"safe": "Safe to merge", "changes": "Changes required before merge"}
# A fixed fence, with no fence delimiters, mentions or references in its text.
PLAIN = str.maketrans({"`": "ˋ", "@": "＠", "#": "＃", "<": "＜", ">": "＞"})

# Match the complete usage table from usage_table, including its end. A
# partial table or a second record must send this PR back through analysis.
COUNT = r"(?:0|[1-9][0-9]{0,11}|1000000000000)"
COST = r"(?:(?:0|[1-9][0-9]{0,7})\.[0-9]{4}|100000000\.0000)"
USAGE_ROWS = re.compile(
    r"\| Metric \| Value \|\n\|---\|---\|\n"
    r"\| Model \| `[a-zA-Z0-9._:/-]{1,128}` \|\n"
    rf"\| Turns \| {COUNT} \|\n"
    rf"\| Duration \| {COUNT}s \|\n"
    rf"\| Input tokens \| {COUNT} \|\n"
    rf"\| Output tokens \| {COUNT} \|\n"
    rf"\| Cache read \| {COUNT} \|\n"
    rf"\| Cache create \| {COUNT} \|\n"
    rf"\| Cost \(USD\) \| \${COST} \|"
)


def require(condition):
    if not condition:
        raise ValueError("Invalid or outdated review data")


def unique_object(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


def printable(text):
    return bool(text.strip()) and all(
        c == "\n" or unicodedata.category(c)[0] != "C" for c in text
    )


def valid_text(text):
    return len(text) <= LIMIT and printable(text)


def shorten(text):
    """Cut long findings to the limit. Their length says nothing about the verdict."""
    if len(text) <= LIMIT:
        return text
    return text[: LIMIT - len(SHORTENED)].rstrip() + SHORTENED


def validate(raw, head):
    require(len(raw.encode()) <= 65536)
    data = json.loads(raw, object_pairs_hook=unique_object)
    require(isinstance(data, dict) and set(data) == {"verdict", "comment"})
    require(all(isinstance(value, str) for value in data.values()))
    require(re.fullmatch(SHA, head))
    require(data["verdict"] in LABELS)
    require(printable(data["comment"]))
    comment = shorten(data["comment"].strip())
    require(valid_text(comment))
    # The commit comes from the event: a reviewer can miscopy a SHA.
    return {"head": head, "verdict": data["verdict"], "comment": comment}


def is_integer(value):
    # JSON booleans are int subclasses in Python.
    return isinstance(value, int) and not isinstance(value, bool)


def usage_table(raw):
    require(len(raw) <= 512)
    data = json.loads(raw, object_pairs_hook=unique_object)
    require(isinstance(data, dict) and set(data) == {"model", "usage"})
    model, usage = data["model"], data["usage"]
    require(isinstance(model, str) and re.fullmatch(r"[a-zA-Z0-9._:/-]{1,128}", model))
    require(isinstance(usage, list) and len(usage) == 7)
    require(all(is_integer(x) and 0 <= x <= 10**12 for x in usage))
    turns, seconds, inputs, outputs, reads, creates, cost = usage
    return (
        "### Claude Review Usage\n"
        "| Metric | Value |\n|---|---|\n"
        f"| Model | `{model}` |\n| Turns | {turns} |\n| Duration | {seconds}s |\n"
        f"| Input tokens | {inputs} |\n| Output tokens | {outputs} |\n"
        f"| Cache read | {reads} |\n| Cache create | {creates} |\n"
        f"| Cost (USD) | ${cost / 10000:.4f} |"
    )


def render(data, run, fingerprint, table):
    verdict = data["verdict"]
    head = data["head"]
    text = data["comment"].translate(PLAIN)
    return (
        f"{MARKER}\n<!-- renovate-verdict:{run} {verdict} {head} {fingerprint} -->\n"
        f"**Verdict**: {LABELS[verdict]}\n\nReviewed commit `{head}`\n\n"
        f"```text\n{text}\n```\n\n{table}"
    )


def latest(pages):
    comment = None
    for page in pages:
        for row in page:
            if row["user"]["login"] == BOT and row["body"].startswith(MARKER + "\n"):
                comment = row
    if comment is not None:
        require(is_integer(comment["id"]) and comment["id"] > 0)
    return comment


def previous_result(body):
    lines = body.split("\n", 7)
    if len(lines) != 8 or lines[0] != MARKER:
        return None
    record = RECORD.fullmatch(lines[1])
    if not record:
        return None
    _, verdict, head, fingerprint = record.groups()
    if lines[2:7] != [
        f"**Verdict**: {LABELS[verdict]}",
        "",
        f"Reviewed commit `{head}`",
        "",
        "```text",
    ]:
        return None
    text, fence, rows = lines[7].partition("\n```\n\n### Claude Review Usage\n")
    if not fence or not USAGE_ROWS.fullmatch(rows):
        return None
    if text != text.translate(PLAIN) or not valid_text(text):
        return None
    return verdict, head, fingerprint, text


def cached(body, fingerprint):
    prior = previous_result(body)
    if prior and re.fullmatch(DIFF, fingerprint) and prior[2] == fingerprint:
        return prior[0]
    return None


def api(path, *options, body=None):
    args = ["gh", "api", f"repos/{os.environ['GITHUB_REPOSITORY']}/{path}", *options]
    payload = None
    if body is not None:
        args.extend(["--input", "-"])
        payload = json.dumps({"body": body})
    response = subprocess.run(
        args, input=payload, capture_output=True, text=True, check=True
    )
    return json.loads(response.stdout)


def check_current(env):
    pr = api(f"pulls/{env['PR']}")
    require(pr["head"]["sha"] == env["SHA"])
    pages = api(f"commits/{env['SHA']}/statuses", "--paginate", "--slurp")
    rows = (s for page in pages for s in page if s["context"] == CONTEXT)
    current = next(rows, None)
    require(current and str(current["id"]) == env["PENDING_ID"])
    require(current["state"] == "pending")


def identity(comment):
    # Also bind a cache hit to the complete selected body across the two jobs.
    return f"{comment['id']}:{hashlib.sha256(comment['body'].encode()).hexdigest()}"


def resolve(env, comment, slot, fingerprint):
    mode = env["MODE"]
    require(comment and identity(comment) == env["SELECTED"])
    if mode == "reuse":
        require(env["RESULT"] == "skipped" and env["RERUN"] == "false")
        verdict = cached(comment["body"], fingerprint)
        require(verdict)
        check_current(env)
        return verdict

    require(mode == "fresh" and env["RESULT"] == "success")
    require(comment["body"].startswith(f"{MARKER}\n{slot}\n"))
    data = validate(env["VERDICT"], env["SHA"])
    table = usage_table(env["USAGE"])
    run = f"{env['GITHUB_RUN_ID']}:{env['GITHUB_RUN_ATTEMPT']}"
    body = render(data, run, fingerprint, table)
    check_current(env)
    saved = api(f"issues/comments/{comment['id']}", "-X", "PATCH", body=body)
    require(saved["user"]["login"] == BOT and saved["id"] == comment["id"])
    require(saved["body"] == body)
    Path(env["GITHUB_STEP_SUMMARY"]).write_text(table + "\n", encoding="utf-8")
    return data["verdict"]


def comparison_text(body):
    prior = previous_result(body)
    if prior:
        verdict, head, _, text = prior
        return f"\n\nPrevious result: {verdict} at `{head}`\n\n```text\n{text}\n```"

    # An interrupted attempt has already replaced the result with a reservation.
    # Carry the comparison forward without restoring a reusable fingerprint.
    pending = re.fullmatch(
        rf"{re.escape(MARKER)}\n<!-- review-run:{RUN} -->\nNo current verdict\."
        rf"(\n\nPrevious result: (?:safe|changes) at `{SHA}`\n\n```text\n"
        r"(.{1,8000})\n```)",
        body,
        re.DOTALL,
    )
    if pending:
        text = pending.group(2)
        if valid_text(text) and text == text.translate(PLAIN):
            return pending.group(1)
    return ""


def prepare(env, path, comment, slot, fingerprint):
    check_current(env)
    if comment and env["RERUN"] == "false" and cached(comment["body"], fingerprint):
        return "reuse", comment

    # Retire the cache key before starting work. Keep a plain copy of the
    # prior findings for comparison only, outside the cache header.
    body = f"{MARKER}\n{slot}\nNo current verdict."
    if comment:
        body += comparison_text(comment["body"])
        saved = api(f"issues/comments/{comment['id']}", "-X", "PATCH", body=body)
        require(saved["id"] == comment["id"])
    else:
        saved = api(path, "-X", "POST", body=body)
    require(latest([[saved]]) and saved["body"] == body)
    return "fresh", saved


def main(command, env):
    run = f"{env['GITHUB_RUN_ID']}:{env['GITHUB_RUN_ATTEMPT']}"
    fingerprint = env["FINGERPRINT"]
    require(re.fullmatch(RUN, run) and re.fullmatch(SHA, env["SHA"]))
    require(re.fullmatch(r"[1-9][0-9]*", env["PR"]))
    require(re.fullmatch(DIFF, fingerprint) or fingerprint == "none")
    require(env["RERUN"] in ("true", "false"))
    slot = f"<!-- review-run:{run} -->"
    path = f"issues/{env['PR']}/comments"
    comment = latest(api(path, "--paginate", "--slurp"))
    if command == "prepare":
        mode, saved = prepare(env, path, comment, slot, fingerprint)
        result = f"mode={mode}\nselected={identity(saved)}"
    else:
        verdict = resolve(env, comment, slot, fingerprint)
        result = f"verdict={verdict}"
    with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print(result, file=output)


if __name__ == "__main__":
    try:
        main(sys.argv[1], os.environ)
    except (
        KeyError,
        TypeError,
        ValueError,
        RecursionError,
        subprocess.SubprocessError,
    ):
        sys.exit("Could not confirm a current Renovate verdict. Check this run.")
