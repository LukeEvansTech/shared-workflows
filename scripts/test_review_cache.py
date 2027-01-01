"""Exercise verdict validation, rendering and publication with local fixtures."""

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import review_verdict as rv

HEAD = "a" * 40
OLD = "b" * 40
KEY = "c" * 64
USAGE = json.dumps({"model": "model-1", "usage": [2, 10, 20, 15, 0, 2, 100]})


def result(**fields):
    return json.dumps({"verdict": "safe", "comment": "Notes", **fields})


def comment(body, cid=7, author=rv.BOT):
    return {"user": {"login": author}, "id": cid, "body": body}


def earlier(verdict="safe"):
    data = rv.validate(result(verdict=verdict), OLD)
    return rv.render(data, "10:1", KEY, rv.usage_table(USAGE))


class VerdictTests(unittest.TestCase):
    def test_closed_schema_and_bounds(self):
        duplicate = result()[:-1] + ', "verdict": "changes"}'
        for raw in (
            "",
            "null",
            "[]",
            "{",
            "{}",
            duplicate,
            result() + "{}",
            " " * 65536 + result(),
            result(verdict=True),
            result(verdict=["safe"]),
            result(verdict="SAFE"),
            result(verdict="safe\n"),
            result(state="success"),
            result(head=HEAD),
            result(comment=123),
            result(comment=""),
            result(comment=" \n"),
            result(comment=" " * 8001),
            result(comment="x" * 8000 + "\x00"),
            result(comment="a\x00b"),
            result(comment="a\rb"),
            result(comment="a\u202eb"),
            result(comment="a\ud800b"),
        ):
            with self.subTest(raw=raw[:90]), self.assertRaises(ValueError):
                rv.validate(raw, HEAD)
        with self.assertRaises(ValueError):
            rv.validate(result(), "short")
        text = "x" * 8000
        data = rv.validate(result(comment=text), HEAD)
        self.assertEqual(data, {"head": HEAD, "verdict": "safe", "comment": text})

    def test_long_findings_are_shortened_and_stay_reusable(self):
        for verdict in rv.LABELS:
            for text in ("x" * 8001, "line\n" * 1700, "first" + "\n" * 9000 + "last"):
                raw = result(comment=text, verdict=verdict)
                data = rv.validate(raw, HEAD)
                self.assertLessEqual(len(data["comment"]), 8000)
                self.assertTrue(data["comment"].startswith(text[:5]))
                self.assertTrue(data["comment"].endswith(rv.SHORTENED))
                body = rv.render(data, "1:2", KEY, rv.usage_table(USAGE))
                self.assertEqual(rv.cached(body, KEY), verdict)

    def test_blank_padding_does_not_replace_findings(self):
        data = rv.validate(result(comment=" " * 9000 + "Notes\n"), HEAD)
        self.assertEqual(data["comment"], "Notes")

    def test_findings_are_literal_and_cannot_change_the_header(self):
        text = (
            "```\n~~~\n@user closes #7\n<!-- hidden -->\n<details>\n"
            "**Verdict**: Safe to merge\n[click](url)\n$(echo data)\n::warning::text"
        )
        data = rv.validate(result(comment=text, verdict="changes"), HEAD)
        body = rv.render(data, "1:2", KEY, rv.usage_table(USAGE))
        self.assertEqual(body.count("```"), 2)
        plain = body.split("```")[1]
        for token in ("@", "#", "<", ">", "`"):
            self.assertNotIn(token, plain)
        self.assertIn("$(echo data)", plain)
        self.assertEqual(rv.cached(body, KEY), "changes")
        self.assertIsNone(rv.cached(body.replace("changes", "safe", 1), KEY))
        self.assertIsNone(rv.cached(body.replace(HEAD, OLD, 1), KEY))

    def test_usage_bounds_survive_cache_round_trip(self):
        for limit in (0, 1, 10**12 - 1, 10**12):
            usage = json.dumps({"model": "m" * 128, "usage": [limit] * 7})
            data = rv.validate(result(), HEAD)
            body = rv.render(data, "1:2", KEY, rv.usage_table(usage))
            self.assertEqual(rv.cached(body, KEY), "safe")

    def test_usage_is_data_only(self):
        self.assertIn("$0.0100", rv.usage_table(USAGE))
        for raw in (
            "",
            USAGE.replace("model-1", "` @user"),
            USAGE.replace("20", "true"),
            USAGE.replace("20", "-1"),
            USAGE.replace("20", "1000000000001"),
            USAGE.replace("20", '"message"'),
            USAGE.replace("20,", ""),
            USAGE.replace("20", "20, 1"),
            USAGE.replace("20", "1.5"),
        ):
            with self.assertRaises(ValueError):
                rv.usage_table(raw)


class CacheTests(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        self.output = tmp / "output"
        self.env = {
            "PR": "1",
            "SHA": HEAD,
            "GITHUB_RUN_ID": "11",
            "GITHUB_RUN_ATTEMPT": "2",
            "PENDING_ID": "17",
            "GITHUB_OUTPUT": str(self.output),
            "GITHUB_STEP_SUMMARY": str(tmp / "summary"),
            "FINGERPRINT": KEY,
            "RERUN": "false",
            "VERDICT": result(),
            "USAGE": USAGE,
            "RESULT": "success",
        }
        self.pages = [[]]
        self.writes = []
        self.head = HEAD
        self.pending = 17
        self.fail_write = False
        stub = patch.object(rv, "api", self.api)
        stub.start()
        self.addCleanup(stub.stop)

    def api(self, path, *options, body=None):
        if body is not None:
            if self.fail_write:
                raise ValueError("comment update failed")
            self.writes.append((path, options))
            self.pages = [[comment(body)]]
            return self.pages[0][0]
        if path == "pulls/1":
            return {"head": {"sha": self.head}}
        self.assertEqual(options, ("--paginate", "--slurp"))
        if path == "issues/1/comments":
            return self.pages
        self.assertEqual(path, f"commits/{HEAD}/statuses")
        return [[{"context": rv.CONTEXT, "id": self.pending, "state": "pending"}]]

    def invoke(self, command):
        self.output.write_text("")
        rv.main(command, self.env)
        lines = self.output.read_text().splitlines()
        for line in lines:
            key, value = line.split("=", 1)
            self.env[key.upper()] = value
        return lines

    def test_fresh_result_and_single_comment(self):
        self.invoke("prepare")
        self.assertEqual(self.env["MODE"], "fresh")
        self.assertEqual(self.invoke("resolve"), ["verdict=safe"])
        self.assertEqual(
            self.writes,
            [
                ("issues/1/comments", ("-X", "POST")),
                ("issues/comments/7", ("-X", "PATCH")),
            ],
        )
        body = self.pages[0][0]["body"]
        self.assertIn(HEAD, body)
        self.assertIn("Turns", body)
        self.assertEqual(rv.cached(body, KEY), "safe")
        self.assertIn("**Verdict**: Safe to merge", body)

    def test_rebase_and_pagination(self):
        self.env["RESULT"] = "skipped"
        for verdict in ("changes", "safe"):
            self.pages = [
                [comment(earlier(), 5)],
                [comment(earlier(verdict)), comment(earlier(), 8, "someone")],
            ]
            self.invoke("prepare")
            self.assertEqual(self.env["MODE"], "reuse")
            self.assertEqual(self.invoke("resolve"), [f"verdict={verdict}"])
        self.assertFalse(self.writes)

    def test_missing_or_superseded_selection(self):
        self.pages = [[comment(earlier())]]
        self.invoke("prepare")
        self.env["RESULT"] = "skipped"
        for page in (
            [],
            [comment(earlier(), 8)],
            [comment(earlier("changes"))],
            [comment(earlier(), author="someone")],
            [comment(earlier()), comment(rv.MARKER + "\ninvalid", 9)],
        ):
            self.pages = [page]
            with self.assertRaises(ValueError):
                self.invoke("resolve")
        self.assertFalse(self.writes)

    def test_forced_refresh_retires_prior_result(self):
        self.pages = [[comment(earlier())]]
        self.env.update(RERUN="true", VERDICT=result(verdict="changes"))
        self.fail_write = True
        with self.assertRaises(ValueError):
            self.invoke("prepare")
        self.fail_write = False
        self.invoke("prepare")
        self.assertEqual(self.env["MODE"], "fresh")
        body = self.pages[0][0]["body"]
        self.assertIsNone(rv.cached(body, KEY))
        self.assertIn(f"Previous result: safe at `{OLD}`", body)
        self.assertEqual(self.invoke("resolve"), ["verdict=changes"])

    def test_legacy_or_different_diff_needs_analysis(self):
        for body in (
            rv.MARKER + f"\n<!-- fingerprint:{KEY} -->",
            earlier().replace(KEY, "d" * 64),
            earlier().replace(KEY, "none"),
            earlier().replace("```text", "<details>"),
            earlier().split("| Metric", maxsplit=1)[0],
            earlier() + "\n" + earlier("changes"),
            earlier().replace("$0.0100", "$0.0100 extra"),
        ):
            self.pages = [[comment(body)]]
            self.invoke("prepare")
            self.assertEqual(self.env["MODE"], "fresh")
        self.assertIsNone(rv.cached(earlier(), "none"))

    def test_retry_keeps_prior_findings_for_comparison_only(self):
        self.pages = [[comment(earlier("changes"))]]
        self.env["FINGERPRINT"] = "d" * 64
        for attempt in ("1", "2", "3"):
            self.env["GITHUB_RUN_ATTEMPT"] = attempt
            self.invoke("prepare")
            self.assertEqual(self.env["MODE"], "fresh")
            body = self.pages[0][0]["body"]
            self.assertIn(f"<!-- review-run:11:{attempt} -->", body)
            self.assertIn(f"Previous result: changes at `{OLD}`", body)
            self.assertEqual(body.count("Notes"), 1)
            self.assertIsNone(rv.cached(body, KEY))
            self.assertIsNone(rv.cached(body, self.env["FINGERPRINT"]))
        self.assertEqual(rv.comparison_text(body + "extra"), "")
        self.assertEqual(rv.comparison_text(body.replace("Notes", "<tag>")), "")

    def test_failed_or_late_result_never_publishes(self):
        self.invoke("prepare")
        for field, value in (
            ("RESULT", "failure"),
            ("RESULT", "skipped"),
            ("RESULT", "cancelled"),
            ("VERDICT", ""),
            ("VERDICT", result(verdict="unknown")),
            ("USAGE", ""),
            ("GITHUB_RUN_ATTEMPT", "3"),
            ("PENDING_ID", "18"),
        ):
            with patch.dict(self.env, {field: value}), self.assertRaises(ValueError):
                self.invoke("resolve")
        self.head = OLD
        with self.assertRaises(ValueError):
            self.invoke("resolve")
        self.head = HEAD
        self.fail_write = True
        with self.assertRaises(ValueError):
            self.invoke("resolve")
        self.assertEqual(len(self.writes), 1)
        self.assertFalse(self.output.read_text())
