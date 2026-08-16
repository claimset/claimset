# claimset

**Don't trust my freshness — check me.**

A claimset is a small JSON file that says, for every load-bearing fact you
published: *this exact sentence appeared at this exact URL on this date, and
after this date do not assume it still does.* Then anyone — you, a reader, a
competitor, a regulator, a crawler — can run one command and find out whether
that is still true.

```bash
claimset verify claims.json
```

Nothing to sign up for, nothing to host, no network effect to wait for. MIT
licensed, 800 lines of Python standard library, one file.

---

## The problem with every freshness signal so far

Content that goes stale does not break. That is the whole difficulty.

A link checker tells you a URL still resolves. It does not tell you the page
behind it now says 60 days where it used to say four months — the link is fine,
the citation is fine, and your published guide is now wrong. Nothing on the
internet checks whether a cited source **still says the thing**.

The signals that exist are all *self-attested*:

- **`llms.txt`** asks a reader to accept the publisher's own summary of their
  own site. Measured outcome: 97% of published files never received a single
  request. A claim you cannot check is not information, it is a request for
  trust.
- **"Last updated" badges** are a date the CMS wrote, not a check anyone ran.
- **ClaimReview** encodes fact-checkers' *verdicts* — a different job, no
  expiry, and Google deprecated the rich result.
- **C2PA** attests to how an asset was edited, not to whether an assertion in it
  is still supported.

claimset is the opposite move. It publishes the *falsifiable* version: here is
my sentence, here is the URL I took it from, here is the date I checked, here is
the date I stop vouching for it. **Go and check.** If I am wrong, the tool that
catches me is the one I shipped.

Falsifiable beats self-attested. That is the entire idea.

## What it looks like

```json
{
  "claimset": "1",
  "publisher": "Denial Facts",
  "claims": [
    {
      "claim_id": "external-review-deadline-four-months",
      "assertion": "you must file a written request for an external review within four months",
      "source_url": "https://www.healthcare.gov/appeal-insurance-company-decision/external-review/",
      "checked_on": "2026-08-14",
      "expires_on": "2027-02-14"
    }
  ]
}
```

```
$ claimset verify claims.json

  PASS         pass-internal-180-days    source still says it
  PASS         pass-number-words         source still says it
  PASS         pass-entities-and-dashes  source still says it
  DRIFT        drift-external-deadline   the source matches the first 86% of this assertion, then diverges
                                         you claim : "file a written request for an external review within 4 months"
                                         page says : "file a written request for an external review within 60 days after the date you
                                                      receive a notice or final determination from your insurer that your cla"
  DRIFT        drift-script-only         the source no longer contains this assertion
  EXPIRED      expired-urgent-72-hours   expired on 2024-06-01; re-verify and re-date it
  UNREACHABLE  unreachable-missing-page  HTTP 404 Not Found
  SUPERSEDED   superseded-old-deadline   replaced by pass-internal-180-days

  PASS 3  DRIFT 2  EXPIRED 1  UNREACHABLE 1  SUPERSEDED 1

FAIL: 4 claim(s) need attention.
```

Exit code 1. The DRIFT line prints the sentence that is on the page *now*, with
the new number in it, so the fix takes thirty seconds instead of an afternoon.

## Two things it gets right that a naive checker gets wrong

Both were found by running a first draft against a live product, not by
imagining them.

**1. "four months" and "4 months" are the same fact.** A first-pass checker
reported DRIFT because the guide wrote the digit and the source wrote the word.
That is a false alarm, and false alarms are how a checker dies — the second time
a green build turns red for nothing, people stop reading the output. claimset
normalises written cardinals to digits on both sides, including compounds
(`one hundred and eighty` → `180`), and deliberately leaves ordinals alone
because "second" is also a unit of time.

**2. `free` is not a claim.** The same first-pass checker reported PASS for the
assertion `free`, because the page contained that word in an unrelated sentence.
The claim happened to be true and the check was worthless. claimset refuses
assertions that are too vague to falsify — fewer than four significant words, or
no number and fewer than four, or under twelve characters — and marks them
`WEAK` **before** fetching anything. An unfalsifiable claim has nothing to
check, and reporting it green is worse than reporting nothing.

## Install

No package published yet — one file, no dependencies:

```bash
curl -O https://raw.githubusercontent.com/<org>/claimset/main/claimset.py
python claimset.py --version
```

Python 3.9+, standard library only.

## Usage

```
claimset verify claims.json     re-fetch every source, report per claim
claimset lint   claims.json     schema + falsifiability, makes no network requests
claimset extract <url>          print a source's normalised text
```

**Writing your first claimset.** Use `extract` to find spans that will actually
match, rather than guessing:

```bash
claimset extract https://example.gov/rules --grep "within four months"
```

It prints the normalised text around each hit, so you can copy a span that is
specific enough to be evidence and short enough to survive an editor's next
pass. A good assertion is one clause with a number in it.

**Options that matter**

| Option | Effect |
|---|---|
| `--json` | machine-readable report |
| `--only ID` | verify one claim (repeatable) |
| `--today YYYY-MM-DD` | pretend it is this date; makes runs reproducible |
| `--recheck-expired` | also fetch expired claims, to show whether they still hold |
| `--strict-source` | a `source_sha256` mismatch fails, even if the assertion still matches |
| `--allow-unreachable` | report but do not fail on unreachable sources |
| `--delay` / `--timeout` / `--user-agent` | fetch behaviour |

**Exit codes:** `0` all clear · `1` a claim needs attention · `2` the run could
not happen (bad file, schema violation).

`UNREACHABLE` fails by default, on purpose. "I could not check" is not "nothing
is wrong."

## Being a good citizen

This tool re-fetches other people's pages, forever, on a schedule, on behalf of
people who did not write it. So it:

- identifies itself as `claimset-verify/0.1` (append your contact URL — please),
- reads `robots.txt` and honours a disallow, following RFC 9309 including the
  rule that an *unreachable* robots.txt means assume disallow,
- rate-limits to one request per host per second by default,
- caches within a run, so ten claims against one page cost one fetch.

A verifier that behaves badly gets the whole format blocked. Do not remove the
brakes.

## CI

```yaml
# .github/workflows/claims.yml
name: claims
on:
  pull_request:
  schedule:
    - cron: "0 7 * * 1"     # Monday morning: sources change on their calendar
jobs:
  verify:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: <org>/claimset@v1
        with:
          file: claims.json
```

The scheduled run is the one that matters. A repository with no commits this
month is exactly the one whose facts have quietly rotted.

## A real one

[`examples/healthcare-appeals.claims.json`](examples/healthcare-appeals.claims.json)
pins five deadlines from a live consumer guide to the federal pages they came
from. Run it and you are checking that guide against healthcare.gov right now:

```
$ claimset verify examples/healthcare-appeals.claims.json
  PASS         internal-appeal-deadline-180-days      source still says it
  PASS         initial-denial-notice-72-hours-urgent  source still says it
  PASS         external-review-deadline-four-months   source still says it
  PASS         external-review-standard-45-days       source still says it
  PASS         external-review-decision-is-binding    source still says it
PASS: every live claim still matches its source.
```

Note claim three: the assertion is written "four months". It matches whether the
page spells the number as a word or a digit.

## What claimset is not

- **Not a fact-check.** It reports that a source still says a thing, never that
  the source is right.
- **Not provenance.** It says nothing about who made an asset or how it was
  edited.
- **Not a trust badge.** Someone can maintain a perfect claimset of true
  sentences and still mislead by omission. A green run means your citations
  resolve to the text you quoted. That is a real thing, and it is not
  everything.

## Format

[`SPEC.md`](SPEC.md) defines the file, the normalisation pipeline, the
falsifiability floor, status precedence and exit codes precisely enough to
reimplement. [`claims.schema.json`](claims.schema.json) is normative for
structure.

## Tests

```bash
python tests/test_claimset.py     # 55 tests, no public network access
```

Fixtures cover every status against local pages served from loopback, so
`robots.txt`, 404s and content-type handling are real code paths rather than
mocks. If `jsonschema` happens to be installed, six extra tests check that
`claims.schema.json` and the CLI's own validator agree on what to reject — the
CLI never needs the library, but the schema is normative and drift between the
two would be a silent bug.

The one example that touches the public internet is
`examples/healthcare-appeals.claims.json`, and it is not part of the suite.

## License

MIT. See [`LICENSE`](LICENSE).
