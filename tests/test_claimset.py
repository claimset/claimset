#!/usr/bin/env python3
"""claimset test suite. Standard library only:

    python tests/test_claimset.py     (or: python -m unittest discover tests)

Every status the spec defines is exercised against local fixture pages served
from a loopback HTTP server (so robots.txt, 404s and content types are real
code paths) and again over file:// URLs. Nothing reaches the public internet.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.request
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import claimset  # noqa: E402

FIXTURES = os.path.join(HERE, "fixtures")
TEMPLATE = os.path.join(FIXTURES, "claims_template.json")
WEAK_TEMPLATE = os.path.join(FIXTURES, "claims_weak.json")
FUTURE = "2026-06-01"  # before every fixture's expires_on except the expired one


def run_cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = claimset.main(list(argv))
    return code, out.getvalue(), err.getvalue()


class TestNormalisation(unittest.TestCase):
    def test_whitespace_and_case(self):
        self.assertEqual(claimset.normalise("  Within   180\nDAYS  "), "within 180 days")

    def test_html_tags_become_spaces_never_nothing(self):
        self.assertIn("180 days", claimset.normalise("<p>within <b>180</b> <i>days</i></p>"))
        self.assertNotIn("180days", claimset.normalise("<p>180<b>days</b></p>"))

    def test_script_and_style_content_is_not_page_text(self):
        text = claimset.normalise("<style>p{color:red}</style><script>var x='secret'</script><p>hello</p>")
        self.assertEqual(text, "hello")

    def test_entities_and_typography(self):
        self.assertEqual(
            claimset.normalise("the reviewer&rsquo;s decision &mdash; final&nbsp;now"),
            "the reviewer's decision - final now",
        )

    def test_number_words_become_digits(self):
        self.assertEqual(claimset.normalise("within four months"), "within 4 months")
        self.assertEqual(claimset.normalise("within 4 months"), "within 4 months")
        self.assertEqual(claimset.normalise("one hundred eighty days"), "180 days")
        self.assertEqual(claimset.normalise("one hundred and eighty days"), "180 days")
        self.assertEqual(claimset.normalise("twenty-five dollars"), "25 dollars")
        self.assertEqual(claimset.normalise("two thousand"), "2000")

    def test_number_words_do_not_over_merge(self):
        # "one two three" is not the number 6.
        self.assertEqual(claimset.normalise("one two three"), "1 2 3")
        self.assertEqual(claimset.normalise("twenty thirty"), "20 30")

    def test_ordinals_are_left_alone_because_second_is_also_a_unit(self):
        self.assertEqual(claimset.normalise("within 30 seconds"), "within 30 seconds")
        self.assertEqual(claimset.normalise("the second notice"), "the second notice")

    def test_digit_group_separators(self):
        self.assertEqual(claimset.normalise("1,000 claims"), "1000 claims")
        self.assertEqual(claimset.normalise("one thousand claims"), "1000 claims")

    def test_normalisation_is_symmetric(self):
        page = claimset.normalise("<p>within&nbsp;<b>four</b> months</p>")
        assertion = claimset.normalise("within 4 months")
        self.assertIn(assertion, page)


class TestWeakness(unittest.TestCase):
    def weak(self, text):
        return claimset.weakness(claimset.normalise(text))

    def test_the_measured_false_pass_is_rejected(self):
        self.assertIsNotNone(self.weak("free"))
        self.assertIsNotNone(self.weak("appeal"))

    def test_stopword_soup_is_rejected(self):
        self.assertIsNotNone(self.weak("you have the"))
        self.assertIsNotNone(self.weak("it is not"))

    def test_short_phrases_are_rejected(self):
        self.assertEqual(self.weak("appeal it")["code"], "too_short")

    def test_the_measured_false_alarm_case_is_accepted(self):
        self.assertIsNone(self.weak("file a written request within four months"))

    def test_a_number_plus_two_significant_words_is_enough(self):
        self.assertIsNone(self.weak("no later than 45 days"))
        self.assertIsNone(self.weak("within 180 days of the denial"))

    def test_four_significant_words_without_a_number_is_enough(self):
        self.assertIsNone(self.weak("required by law to accept the reviewer's decision"))

    def test_reason_codes_are_stable(self):
        self.assertEqual(self.weak("free")["code"], "too_short")
        self.assertEqual(self.weak("aardvarks notwithstanding")["code"], "under_specific")


class TestSchema(unittest.TestCase):
    def valid(self):
        return {
            "claimset": "1",
            "claims": [{
                "claim_id": "a", "assertion": "some verbatim span of text here",
                "source_url": "https://example.org/x", "checked_on": "2026-01-01",
                "expires_on": "2026-07-01",
            }],
        }

    def bad(self, mutate, needle):
        document = self.valid()
        mutate(document)
        with self.assertRaises(claimset.ClaimsetError) as caught:
            claimset.validate_claims(document)
        self.assertIn(needle, str(caught.exception))

    def test_valid_document_passes(self):
        claimset.validate_claims(self.valid())

    def test_missing_required_field(self):
        self.bad(lambda d: d["claims"][0].pop("source_url"), "source_url")

    def test_unknown_field_is_rejected(self):
        self.bad(lambda d: d["claims"][0].update(confidence=0.9), "confidence")

    def test_duplicate_claim_id(self):
        self.bad(lambda d: d["claims"].append(dict(d["claims"][0])), "duplicate claim_id")

    def test_bad_date(self):
        self.bad(lambda d: d["claims"][0].update(checked_on="01/01/2026"), "YYYY-MM-DD")
        self.bad(lambda d: d["claims"][0].update(checked_on="2026-02-30"), "not a real date")

    def test_expiry_must_follow_the_check(self):
        self.bad(lambda d: d["claims"][0].update(expires_on="2025-01-01"), "must be after")

    def test_unsupported_url_scheme(self):
        self.bad(lambda d: d["claims"][0].update(source_url="ftp://example.org/x"), "http, https or file")

    def test_dangling_supersede(self):
        self.bad(lambda d: d["claims"][0].update(superseded_by="nope"), "not a claim_id")

    def test_self_supersede(self):
        self.bad(lambda d: d["claims"][0].update(superseded_by="a"), "supersedes itself")

    def test_bad_source_digest(self):
        self.bad(lambda d: d["claims"][0].update(source_sha256="ABC"), "64 lowercase hex")

    def test_unknown_format_version(self):
        self.bad(lambda d: d.update(claimset="7"), "this CLI speaks")


try:
    import jsonschema
except ImportError:  # optional: the CLI never needs it
    jsonschema = None


@unittest.skipIf(jsonschema is None, "jsonschema not installed (optional)")
class TestJsonSchema(unittest.TestCase):
    """claims.schema.json is normative for structure; keep it and the CLI in step."""

    @classmethod
    def setUpClass(cls):
        with open(os.path.join(ROOT, "claims.schema.json"), encoding="utf-8") as handle:
            cls.schema = json.load(handle)

    def validate(self, document):
        jsonschema.validate(document, self.schema)

    def test_schema_is_itself_valid(self):
        jsonschema.Draft202012Validator.check_schema(self.schema)

    def test_the_real_example_validates(self):
        path = os.path.join(ROOT, "examples", "healthcare-appeals.claims.json")
        with open(path, encoding="utf-8") as handle:
            self.validate(json.load(handle))

    def test_the_embedded_example_validates(self):
        for example in self.schema.get("examples", []):
            self.validate(example)

    def test_fixture_files_validate(self):
        for template in (TEMPLATE, WEAK_TEMPLATE):
            with open(template, encoding="utf-8") as handle:
                document = json.loads(handle.read().replace("{BASE}", "https://example.org"))
            document.pop("_comment", None)
            self.validate(document)

    def test_falsifiability_is_a_verifier_rule_not_a_schema_rule(self):
        # A weak claim is structurally valid on purpose: the verifier must be
        # able to load the file and say *why* the claim is weak, rather than the
        # file failing to parse and the author being told nothing useful.
        document = {
            "claimset": "1",
            "claims": [{
                "claim_id": "weak", "assertion": "free",
                "source_url": "https://example.org/x",
                "checked_on": "2026-01-01", "expires_on": "2026-07-01",
            }],
        }
        self.validate(document)
        claimset.validate_claims(document)
        self.assertEqual(claimset.weakness(claimset.normalise("free"))["code"], "too_short")

    def test_schema_and_cli_agree_on_rejections(self):
        base = {
            "claimset": "1",
            "claims": [{
                "claim_id": "a", "assertion": "some verbatim span of text here",
                "source_url": "https://example.org/x", "checked_on": "2026-01-01",
                "expires_on": "2026-07-01",
            }],
        }
        self.validate(base)
        claimset.validate_claims(base)

        rejections = [
            ("unknown field", lambda d: d["claims"][0].update(confidence=0.9)),
            ("bad claim_id", lambda d: d["claims"][0].update(claim_id="has spaces")),
            ("bad date", lambda d: d["claims"][0].update(checked_on="01/01/2026")),
            ("bad url scheme", lambda d: d["claims"][0].update(source_url="ftp://example.org/x")),
            ("empty assertion", lambda d: d["claims"][0].update(assertion="")),
            ("bad digest", lambda d: d["claims"][0].update(source_sha256="ABC")),
            ("empty claims", lambda d: d.update(claims=[])),
        ]
        for label, mutate in rejections:
            with self.subTest(label):
                document = json.loads(json.dumps(base))
                mutate(document)
                with self.assertRaises(jsonschema.ValidationError):
                    self.validate(document)
                with self.assertRaises(claimset.ClaimsetError):
                    claimset.validate_claims(document)


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        return


class FixtureServerCase(unittest.TestCase):
    """Serves tests/fixtures over loopback HTTP, with a real robots.txt."""

    robots = "User-agent: *\nAllow: /\n"

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="claimset-test-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.web = os.path.join(self.dir, "web")
        shutil.copytree(FIXTURES, self.web)
        with open(os.path.join(self.web, "robots.txt"), "w", encoding="utf-8") as handle:
            handle.write(self.robots)

        handler = partial(_QuietHandler, directory=self.web)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def claims_file(self, template=TEMPLATE, base=None, name="claims.json"):
        with open(template, encoding="utf-8") as handle:
            text = handle.read()
        path = os.path.join(self.dir, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text.replace("{BASE}", base if base is not None else self.base))
        return path

    def report(self, *extra, template=TEMPLATE, base=None):
        path = self.claims_file(template=template, base=base)
        code, out, err = run_cli("verify", path, "--json", "--delay", "0",
                                 "--today", FUTURE, *extra)
        self.assertTrue(out.strip(), err)
        return code, json.loads(out)


class TestVerifyStatuses(FixtureServerCase):
    def test_every_status_appears_exactly_where_expected(self):
        code, report = self.report()
        self.assertEqual(code, 1)
        status = {r["claim_id"]: r["status"] for r in report["results"]}
        self.assertEqual(status, {
            "pass-internal-180-days": claimset.PASS,
            "pass-number-words": claimset.PASS,
            "pass-entities-and-dashes": claimset.PASS,
            "drift-external-deadline": claimset.DRIFT,
            "drift-script-only": claimset.DRIFT,
            "expired-urgent-72-hours": claimset.EXPIRED,
            "unreachable-missing-page": claimset.UNREACHABLE,
            "superseded-old-deadline": claimset.SUPERSEDED,
        })
        self.assertFalse(report["ok"])
        self.assertEqual(report["counts"][claimset.PASS], 3)

    def test_number_word_claim_passes_over_http(self):
        _, report = self.report()
        result = next(r for r in report["results"] if r["claim_id"] == "pass-number-words")
        self.assertEqual(result["status"], claimset.PASS)
        self.assertIn("within 4 months", result["normalised_assertion"])

    def test_unreachable_reports_the_http_status(self):
        _, report = self.report()
        result = next(r for r in report["results"] if r["claim_id"] == "unreachable-missing-page")
        self.assertIn("404", result["detail"])

    def test_superseded_claims_are_not_fetched_and_do_not_fail(self):
        _, report = self.report()
        result = next(r for r in report["results"] if r["claim_id"] == "superseded-old-deadline")
        self.assertEqual(result["status"], claimset.SUPERSEDED)
        self.assertNotIn("found", result)

    def test_expired_claim_can_be_rechecked(self):
        _, report = self.report("--recheck-expired")
        result = next(r for r in report["results"] if r["claim_id"] == "expired-urgent-72-hours")
        self.assertEqual(result["status"], claimset.EXPIRED)
        self.assertTrue(result["found"])
        self.assertIn("still present", result["detail"])

    def test_allow_unreachable_downgrades_only_that_status(self):
        code, report = self.report("--allow-unreachable")
        self.assertEqual(code, 1)  # drift and expiry still fail
        self.assertEqual(report["counts"][claimset.UNREACHABLE], 1)

    def test_a_clean_subset_exits_zero(self):
        path = self.claims_file()
        code, out, _ = run_cli("verify", path, "--delay", "0", "--today", FUTURE,
                               "--only", "pass-internal-180-days",
                               "--only", "pass-number-words")
        self.assertEqual(code, 0, out)
        self.assertIn("PASS: every live claim", out)

    def test_source_sha256_is_recorded_and_can_be_enforced(self):
        _, report = self.report()
        result = next(r for r in report["results"] if r["claim_id"] == "pass-internal-180-days")
        self.assertRegex(result["source_sha256"], r"^[0-9a-f]{64}$")

        path = self.claims_file()
        with open(path, encoding="utf-8") as handle:
            document = json.load(handle)
        for claim in document["claims"]:
            if claim["claim_id"] == "pass-internal-180-days":
                claim["source_sha256"] = "0" * 64
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(document, handle)

        code, out, _ = run_cli("verify", path, "--json", "--delay", "0", "--today", FUTURE,
                               "--strict-source", "--only", "pass-internal-180-days")
        self.assertEqual(code, 1)
        result = json.loads(out)["results"][0]
        self.assertEqual(result["status"], claimset.DRIFT)
        self.assertEqual(result["reason"], "source_sha256_mismatch")

        code, _, _ = run_cli("verify", path, "--delay", "0", "--today", FUTURE,
                             "--only", "pass-internal-180-days")
        self.assertEqual(code, 0, "a changed page whose assertion still holds is not drift by default")

    def test_human_output_shows_where_the_page_diverges(self):
        path = self.claims_file()
        code, out, _ = run_cli("verify", path, "--delay", "0", "--today", FUTURE,
                               "--only", "drift-external-deadline")
        self.assertEqual(code, 1)
        self.assertIn("DRIFT", out)
        self.assertIn("you claim :", out)
        self.assertIn("page says :", out)
        # The point of the diagnostic: it prints the *new* value from the page.
        self.assertIn("within 60 days", out)

    def test_divergence_reports_the_matching_prefix(self):
        _, report = self.report()
        result = next(r for r in report["results"] if r["claim_id"] == "drift-external-deadline")
        diverged = result["divergence"]
        self.assertTrue(diverged["matched_prefix"].endswith("within "))
        self.assertIn("within 60 days", diverged["source_excerpt"])
        self.assertGreater(diverged["matched_fraction"], 0.7)

    def test_no_divergence_reported_when_nothing_matches(self):
        _, report = self.report()
        result = next(r for r in report["results"] if r["claim_id"] == "drift-script-only")
        self.assertEqual(result["status"], claimset.DRIFT)
        self.assertNotIn("divergence", result)

    def test_file_urls_give_the_same_answers_as_http(self):
        base = "file:///" + self.web.replace("\\", "/").lstrip("/")
        _, http_report = self.report()
        _, file_report = self.report(base=base)
        http_status = {r["claim_id"]: r["status"] for r in http_report["results"]}
        file_status = {r["claim_id"]: r["status"] for r in file_report["results"]}
        self.assertEqual(http_status, file_status)

    def test_weak_claims_fail_before_any_fetch(self):
        path = self.claims_file(template=WEAK_TEMPLATE, name="weak.json")
        code, out, _ = run_cli("verify", path, "--json", "--delay", "0", "--today", FUTURE)
        self.assertEqual(code, 1)
        report = json.loads(out)
        self.assertEqual(report["counts"][claimset.WEAK], 3)
        for result in report["results"]:
            self.assertEqual(result["status"], claimset.WEAK)
            self.assertNotIn("source_sha256", result)  # never fetched


class TestRobots(FixtureServerCase):
    robots = "User-agent: *\nDisallow: /\n"

    def test_disallowed_paths_are_unreachable_not_fetched(self):
        _, report = self.report()
        # SUPERSEDED, WEAK and EXPIRED are all decided before any fetch, so they
        # keep their status. Everything that would have been fetched must not be.
        skipped = {claimset.SUPERSEDED, claimset.WEAK, claimset.EXPIRED}
        checked = 0
        for result in report["results"]:
            if result["status"] in skipped:
                continue
            self.assertEqual(result["status"], claimset.UNREACHABLE, result["claim_id"])
            self.assertIn("robots.txt disallows", result["detail"])
            checked += 1
        self.assertGreaterEqual(checked, 5)

    def test_the_user_agent_is_the_one_we_advertise(self):
        seen = []
        original = urllib.request.urlopen

        def spy(request, *args, **kwargs):
            seen.append(request.get_header("User-agent"))
            return original(request, *args, **kwargs)

        urllib.request.urlopen = spy
        try:
            self.report()
        finally:
            urllib.request.urlopen = original
        self.assertTrue(seen)
        self.assertTrue(all(agent == "claimset-verify/0.1" for agent in seen), seen)


class TestLint(FixtureServerCase):
    def test_lint_makes_no_network_requests(self):
        path = self.claims_file()
        original = urllib.request.urlopen
        urllib.request.urlopen = lambda *a, **k: self.fail("lint must not fetch anything")
        try:
            code, out, _ = run_cli("lint", path, "--today", FUTURE)
        finally:
            urllib.request.urlopen = original
        self.assertEqual(code, 1)  # the fixture deliberately contains an expired claim
        self.assertIn("EXPIRED", out)
        self.assertIn("schema      ok", out)

    def test_lint_rejects_unfalsifiable_claims(self):
        path = self.claims_file(template=WEAK_TEMPLATE, name="weak.json")
        code, out, _ = run_cli("lint", path, "--today", FUTURE)
        self.assertEqual(code, 1)
        self.assertEqual(out.count("WEAK"), 3)

    def test_lint_warns_before_expiry_rather_than_after(self):
        document = {
            "claimset": "1",
            "claims": [{
                "claim_id": "soon", "assertion": "a perfectly specific verbatim assertion here",
                "source_url": "https://example.org/x",
                "checked_on": "2026-01-01", "expires_on": "2026-06-10",
            }],
        }
        path = os.path.join(self.dir, "soon.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(document, handle)
        code, out, _ = run_cli("lint", path, "--today", FUTURE, "--warn-days", "30")
        self.assertEqual(code, 0)
        self.assertIn("EXPIRING", out)
        self.assertIn("9 day(s)", out)

    def test_bad_schema_is_exit_2(self):
        path = os.path.join(self.dir, "broken.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write('{"claimset":"1","claims":[]}')
        code, _, err = run_cli("lint", path)
        self.assertEqual(code, 2)
        self.assertIn("non-empty array", err)


class TestExtract(FixtureServerCase):
    def test_extract_prints_normalised_text(self):
        code, out, _ = run_cli("extract", f"{self.base}/external_review.html", "--delay", "0")
        self.assertEqual(code, 0)
        self.assertIn("within 4 months", out)
        self.assertNotIn("<p>", out)

    def test_extract_grep_finds_a_candidate_span(self):
        code, out, err = run_cli("extract", f"{self.base}/external_review.html",
                                 "--delay", "0", "--grep", "within four months")
        self.assertEqual(code, 0)
        self.assertIn("within 4 months", out)
        self.assertIn("1 occurrence", err)

    def test_extract_grep_exit_1_when_absent(self):
        code, _, err = run_cli("extract", f"{self.base}/external_review.html",
                               "--delay", "0", "--grep", "within ninety months")
        self.assertEqual(code, 1)
        self.assertIn("0 occurrence", err)


if __name__ == "__main__":
    unittest.main(verbosity=2)
