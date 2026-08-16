#!/usr/bin/env python3
"""claimset - re-check every fact you published against the source you cited.

Single-file CLI. Python 3.9+, standard library only.

    claimset verify claims.json    PASS / DRIFT / EXPIRED / UNREACHABLE per claim
    claimset lint   claims.json    schema + falsifiability checks, no network
    claimset extract <url>         print the normalised text, to help write spans

Spec: SPEC.md in this directory. License: MIT.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import html
import io
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

__version__ = "0.1.0"

CLAIMSET_FORMAT = "1"
DEFAULT_USER_AGENT = "claimset-verify/0.1"
DEFAULT_TIMEOUT = 20.0
DEFAULT_DELAY = 1.0
MAX_BYTES = 8 * 1024 * 1024

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_ERROR = 2

PASS = "PASS"
DRIFT = "DRIFT"
EXPIRED = "EXPIRED"
UNREACHABLE = "UNREACHABLE"
WEAK = "WEAK"
SUPERSEDED = "SUPERSEDED"

FAILING = {DRIFT, EXPIRED, UNREACHABLE, WEAK}
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
CLAIM_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


class ClaimsetError(Exception):
    """Fatal, user-facing error (exit code 2)."""


# ---------------------------------------------------------------------------
# 1. Normalisation  (see SPEC.md section "Normalisation")
# ---------------------------------------------------------------------------

_TAG_RE = re.compile(r"<[^>]*>")
_DROP_ELEMENTS_RE = re.compile(
    r"<(script|style|noscript|svg|template)\b[^>]*>.*?</\1\s*>", re.IGNORECASE | re.DOTALL
)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_LOOKS_LIKE_HTML_RE = re.compile(r"<\s*(html|body|head|div|p|span|meta|!doctype)\b", re.IGNORECASE)

# Typographic folding: characters that mean the same thing and are chosen by a CMS.
TYPOGRAPHIC = {
    "‘": "'", "’": "'", "‚": "'", "‛": "'",
    "“": '"', "”": '"', "„": '"', "‟": '"',
    "‐": "-", "‑": "-", "‒": "-", "–": "-",
    "—": "-", "―": "-", "−": "-",
    "…": "...",
    " ": " ", " ": " ", " ": " ", " ": " ", " ": " ",
    " ": " ", " ": " ", " ": " ", " ": " ", " ": " ",
    " ": " ", " ": " ", " ": " ", " ": " ", "　": " ",
    "​": "", "‌": "", "‍": "", "﻿": "",
    "­": "",  # soft hyphen
}
_TYPOGRAPHIC_RE = re.compile("|".join(re.escape(k) for k in TYPOGRAPHIC))

# Number words. Deliberately small, and deliberately cardinal-only:
# ordinals are excluded because "second" is also a unit of time, and
# mis-normalising "30 seconds" into "30 2s" would be worse than not trying.
UNITS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
    "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
    "seventeen": 17, "eighteen": 18, "nineteen": 19,
}
TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
        "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90}
SCALES = {"hundred": 100, "thousand": 1000, "million": 1000000, "billion": 1000000000}

NUMBER_WORDS: Dict[str, Tuple[int, str]] = {}
for _word, _value in UNITS.items():
    NUMBER_WORDS[_word] = (_value, "unit")
for _word, _value in TENS.items():
    NUMBER_WORDS[_word] = (_value, "ten")
for _word, _value in SCALES.items():
    NUMBER_WORDS[_word] = (_value, "scale")

_WORD_SPLIT_RE = re.compile(r"([a-z]+)")
_RUN_GAP_RE = re.compile(r"^[ \-]*$")


def html_to_text(raw: str) -> str:
    """Flatten HTML to text. Tags become spaces so words never fuse."""
    text = _COMMENT_RE.sub(" ", raw)
    text = _DROP_ELEMENTS_RE.sub(" ", text)
    text = _TAG_RE.sub(" ", text)
    return html.unescape(text)


def _can_extend(previous_kind: str, next_kind: str) -> bool:
    """Is `<previous> <next>` a well-formed English number phrase?"""
    if next_kind == "scale":
        return True                     # five hundred, twenty thousand
    if previous_kind == "scale":
        return True                     # hundred eighty, thousand five
    if previous_kind == "ten" and next_kind == "unit":
        return True                     # twenty five
    return False                        # "one two", "twenty thirty": not a number


def _evaluate_run(words: Sequence[str]) -> int:
    total = 0
    current = 0
    for word in words:
        if word == "and":
            continue
        value, kind = NUMBER_WORDS[word]
        if kind in ("unit", "ten"):
            current += value
        elif value == 100:
            current = (current or 1) * 100
        else:
            total += (current or 1) * value
            current = 0
    return total + current


def numbers_to_digits(text: str) -> str:
    """Rewrite written cardinals as digits: `four months` -> `4 months`.

    Applied identically to the assertion and to the source, so "four months"
    and "4 months" compare equal in either direction. This is the fix for the
    measured false-alarm case that motivated the format.
    """
    tokens = _WORD_SPLIT_RE.split(text)  # words land on odd indices
    out: List[str] = []
    index = 0
    count = len(tokens)
    while index < count:
        if index % 2 == 1 and tokens[index] in NUMBER_WORDS:
            run = [tokens[index]]
            last_kind = NUMBER_WORDS[tokens[index]][1]
            cursor = index + 1
            while cursor + 1 < count:
                gap = tokens[cursor]
                word = tokens[cursor + 1]
                if not _RUN_GAP_RE.match(gap):
                    break
                if word == "and":
                    # "one hundred and eighty": only a connector if a number follows
                    if cursor + 3 < count and _RUN_GAP_RE.match(tokens[cursor + 2]) \
                            and tokens[cursor + 3] in NUMBER_WORDS \
                            and _can_extend(last_kind, NUMBER_WORDS[tokens[cursor + 3]][1]):
                        run.append("and")
                        cursor += 2
                        continue
                    break
                if word not in NUMBER_WORDS:
                    break
                kind = NUMBER_WORDS[word][1]
                if not _can_extend(last_kind, kind):
                    break
                run.append(word)
                last_kind = kind
                cursor += 2
            out.append(str(_evaluate_run(run)))
            index = cursor
            continue
        out.append(tokens[index])
        index += 1
    return "".join(out)


def normalise(text: str, is_html: bool = False) -> str:
    """The full normalisation pipeline. Order is normative; see SPEC.md."""
    if is_html or _LOOKS_LIKE_HTML_RE.search(text[:4000]):
        text = html_to_text(text)
    else:
        text = html.unescape(text)
    text = unicodedata.normalize("NFKC", text)
    text = _TYPOGRAPHIC_RE.sub(lambda m: TYPOGRAPHIC[m.group(0)], text)
    text = text.casefold()
    text = re.sub(r"(?<=\d),(?=\d)", "", text)   # 1,000 -> 1000
    text = numbers_to_digits(text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


# ---------------------------------------------------------------------------
# 2. Falsifiability lint  (the measured false-pass guard)
# ---------------------------------------------------------------------------

STOPWORDS = {
    "a", "an", "the", "of", "to", "in", "on", "at", "for", "and", "or", "is",
    "are", "be", "been", "being", "was", "were", "by", "with", "as", "it",
    "its", "that", "this", "these", "those", "from", "you", "your", "yours",
    "we", "our", "us", "they", "their", "them", "he", "she", "his", "her",
    "not", "no", "if", "but", "than", "then", "so", "such", "any", "all",
    "can", "may", "will", "would", "should", "do", "does", "did", "have",
    "has", "had", "there", "here", "what", "which", "who", "when", "how",
}

_TOKEN_RE = re.compile(r"[a-z0-9]+(?:[.'-][a-z0-9]+)*")


def tokens_of(normalised: str) -> List[str]:
    return _TOKEN_RE.findall(normalised)


def weakness(assertion_normalised: str) -> Optional[Dict[str, Any]]:
    """Return a reason dict if this assertion is too vague to falsify, else None.

    Motivation, measured: a naive checker "verified" the claim `free` against a
    page containing the word `free` in an unrelated sentence. An assertion that
    matches by luck is not evidence; the format has to refuse it up front rather
    than report a green PASS nobody can rely on.
    """
    words = tokens_of(assertion_normalised)
    numeric = [w for w in words if any(c.isdigit() for c in w)]
    significant = [w for w in words if w not in STOPWORDS]

    if len(assertion_normalised) < 12:
        return {"code": "too_short",
                "detail": f"normalised assertion is {len(assertion_normalised)} characters, minimum is 12"}
    if len(words) < 2:
        return {"code": "single_token",
                "detail": "a one-word assertion matches by coincidence, not by evidence"}
    if not (len(significant) >= 4 or (numeric and len(significant) >= 2)):
        return {"code": "under_specific",
                "detail": (f"{len(significant)} significant word(s), {len(numeric)} number(s); "
                           "need 4+ significant words, or a number plus 2+ significant words")}
    return None


# ---------------------------------------------------------------------------
# 3. Schema validation
# ---------------------------------------------------------------------------

ALLOWED_CLAIM_KEYS = {
    "claim_id", "assertion", "source_url", "checked_on", "expires_on",
    "superseded_by", "source_sha256", "note", "tags",
}
REQUIRED_CLAIM_KEYS = ["claim_id", "assertion", "source_url", "checked_on", "expires_on"]


def _parse_date(value: str, where: str) -> date:
    if not isinstance(value, str) or not DATE_RE.match(value):
        raise ClaimsetError(f"{where}: expected a date as YYYY-MM-DD, got {value!r}")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ClaimsetError(f"{where}: {value!r} is not a real date") from exc


def load_claims(path: str) -> Dict[str, Any]:
    if not os.path.exists(path):
        raise ClaimsetError(f"claims file not found: {path}")
    with open(path, "r", encoding="utf-8") as handle:
        try:
            document = json.load(handle)
        except json.JSONDecodeError as exc:
            raise ClaimsetError(f"{path} is not valid JSON: {exc}") from exc
    validate_claims(document, path)
    return document


def validate_claims(document: Any, path: str = "<document>") -> None:
    """Enforce claims.schema.json. Raises ClaimsetError on the first problem."""
    if not isinstance(document, dict):
        raise ClaimsetError(f"{path}: top level must be a JSON object")
    version = str(document.get("claimset", CLAIMSET_FORMAT))
    if version != CLAIMSET_FORMAT:
        raise ClaimsetError(f"{path}: claimset format {version!r}, this CLI speaks {CLAIMSET_FORMAT!r}")
    claims = document.get("claims")
    if not isinstance(claims, list) or not claims:
        raise ClaimsetError(f"{path}: `claims` must be a non-empty array")

    seen: Dict[str, int] = {}
    for index, claim in enumerate(claims):
        where = f"{path}: claims[{index}]"
        if not isinstance(claim, dict):
            raise ClaimsetError(f"{where}: must be an object")
        for key in REQUIRED_CLAIM_KEYS:
            if key not in claim:
                raise ClaimsetError(f"{where}: missing required field {key!r}")
        unknown = set(claim) - ALLOWED_CLAIM_KEYS
        if unknown:
            raise ClaimsetError(f"{where}: unknown field(s) {sorted(unknown)}")

        claim_id = claim["claim_id"]
        if not isinstance(claim_id, str) or not CLAIM_ID_RE.match(claim_id):
            raise ClaimsetError(f"{where}: claim_id must match {CLAIM_ID_RE.pattern}")
        if claim_id in seen:
            raise ClaimsetError(f"{where}: duplicate claim_id {claim_id!r} (also at index {seen[claim_id]})")
        seen[claim_id] = index

        if not isinstance(claim["assertion"], str) or not claim["assertion"].strip():
            raise ClaimsetError(f"{where}: assertion must be a non-empty string")

        url = claim["source_url"]
        parsed = urllib.parse.urlparse(url if isinstance(url, str) else "")
        if parsed.scheme not in ("http", "https", "file"):
            raise ClaimsetError(f"{where}: source_url must be http, https or file, got {url!r}")

        checked = _parse_date(claim["checked_on"], f"{where}.checked_on")
        expires = _parse_date(claim["expires_on"], f"{where}.expires_on")
        if expires <= checked:
            raise ClaimsetError(f"{where}: expires_on ({expires}) must be after checked_on ({checked})")

        digest_value = claim.get("source_sha256")
        if digest_value is not None and not re.fullmatch(r"[0-9a-f]{64}", str(digest_value)):
            raise ClaimsetError(f"{where}: source_sha256 must be 64 lowercase hex characters")

    for index, claim in enumerate(claims):
        successor = claim.get("superseded_by")
        if successor is not None and successor not in seen:
            raise ClaimsetError(
                f"{path}: claims[{index}].superseded_by points at {successor!r}, "
                "which is not a claim_id in this file"
            )
        if successor == claim["claim_id"]:
            raise ClaimsetError(f"{path}: claims[{index}] supersedes itself")


# ---------------------------------------------------------------------------
# 4. Fetching  (robots-respecting, rate-limited, identified)
# ---------------------------------------------------------------------------


class Fetcher:
    def __init__(
        self,
        user_agent: str = DEFAULT_USER_AGENT,
        timeout: float = DEFAULT_TIMEOUT,
        delay: float = DEFAULT_DELAY,
        respect_robots: bool = True,
    ) -> None:
        self.user_agent = user_agent
        self.timeout = timeout
        self.delay = delay
        self.respect_robots = respect_robots
        self._robots: Dict[str, Tuple[Optional[urllib.robotparser.RobotFileParser], Optional[str]]] = {}
        self._last_request: Dict[str, float] = {}
        self._cache: Dict[str, Tuple[Optional[bytes], Optional[str]]] = {}

    def _throttle(self, host: str) -> None:
        last = self._last_request.get(host)
        if last is not None:
            wait = self.delay - (time.monotonic() - last)
            if wait > 0:
                time.sleep(wait)
        self._last_request[host] = time.monotonic()

    def _robots_for(self, url: str) -> Tuple[Optional[urllib.robotparser.RobotFileParser], Optional[str]]:
        parts = urllib.parse.urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin in self._robots:
            return self._robots[origin]
        parser = urllib.robotparser.RobotFileParser()
        parser.set_url(origin + "/robots.txt")
        self._throttle(parts.netloc)
        try:
            request = urllib.request.Request(
                origin + "/robots.txt",
                headers={"User-Agent": self.user_agent, "Accept": "text/plain"},
            )
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = response.read(MAX_BYTES).decode("utf-8", errors="replace")
            parser.parse(body.splitlines())
            result: Tuple[Optional[urllib.robotparser.RobotFileParser], Optional[str]] = (parser, None)
        except urllib.error.HTTPError as exc:
            if 400 <= exc.code < 500:
                # RFC 9309: "unavailable" means no restrictions.
                parser.parse([])
                result = (parser, None)
            else:
                # RFC 9309: "unreachable" means assume complete disallow.
                result = (None, f"robots.txt at {origin} returned HTTP {exc.code}")
        except Exception as exc:  # noqa: BLE001 - any transport failure is "unreachable"
            result = (None, f"robots.txt at {origin} unreachable: {exc}")
        self._robots[origin] = result
        return result

    def fetch(self, url: str) -> Tuple[Optional[bytes], Optional[str], Optional[str]]:
        """Return (raw_bytes, content_type, error). Exactly one of bytes/error is set."""
        if url in self._cache:
            raw, error = self._cache[url]
            return raw, None, error

        parts = urllib.parse.urlsplit(url)
        if parts.scheme == "file":
            path = urllib.request.url2pathname(parts.path)
            try:
                with open(path, "rb") as handle:
                    raw = handle.read(MAX_BYTES)
                self._cache[url] = (raw, None)
                return raw, None, None
            except OSError as exc:
                self._cache[url] = (None, str(exc))
                return None, None, str(exc)

        if self.respect_robots:
            parser, robots_error = self._robots_for(url)
            if robots_error is not None:
                self._cache[url] = (None, robots_error)
                return None, None, robots_error
            if parser is not None and not parser.can_fetch(self.user_agent, url):
                message = f"robots.txt disallows {self.user_agent} on this path"
                self._cache[url] = (None, message)
                return None, None, message

        self._throttle(parts.netloc)
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": self.user_agent,
                "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5",
                "Accept-Encoding": "gzip, identity",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read(MAX_BYTES)
                content_type = response.headers.get("Content-Type")
                if (response.headers.get("Content-Encoding") or "").lower() == "gzip":
                    raw = gzip.decompress(raw)
        except urllib.error.HTTPError as exc:
            message = f"HTTP {exc.code} {exc.reason}"
            self._cache[url] = (None, message)
            return None, None, message
        except urllib.error.URLError as exc:
            message = f"cannot reach host: {exc.reason}"
            self._cache[url] = (None, message)
            return None, None, message
        except Exception as exc:  # noqa: BLE001
            self._cache[url] = (None, str(exc))
            return None, None, str(exc)

        self._cache[url] = (raw, None)
        return raw, content_type, None


def decode_body(raw: bytes, content_type: Optional[str]) -> Tuple[str, bool]:
    charset = "utf-8"
    is_html = False
    if content_type:
        lowered = content_type.lower()
        is_html = "html" in lowered or "xml" in lowered
        match = re.search(r"charset=([\w-]+)", lowered)
        if match:
            charset = match.group(1)
    try:
        text = raw.decode(charset, errors="replace")
    except LookupError:
        text = raw.decode("utf-8", errors="replace")
    return text, is_html


# ---------------------------------------------------------------------------
# 5. Verification
# ---------------------------------------------------------------------------


MIN_DIVERGENCE_PREFIX = 12


def divergence(assertion: str, source: str, window: int = 90) -> Optional[Dict[str, Any]]:
    """Locate where the page stops agreeing with the assertion.

    Binary-searches the longest prefix of the normalised assertion that still
    appears in the normalised source, then returns the source text from that
    point on. For a claim that drifted because a deadline changed, this prints
    the sentence with the *new* number in it, which is the single most useful
    thing a verifier can hand an author.
    """
    low, high = 0, len(assertion)
    while low < high:
        mid = (low + high + 1) // 2
        if assertion[:mid] in source:
            low = mid
        else:
            high = mid - 1
    if low < MIN_DIVERGENCE_PREFIX:
        return None
    matched = assertion[:low]
    start = source.find(matched)
    end = min(len(source), start + len(assertion) + window)
    return {
        "matched_prefix": matched,
        "matched_fraction": round(low / len(assertion), 3),
        "source_excerpt": source[start:end],
    }


def verify_claim(
    claim: Dict[str, Any],
    fetcher: Fetcher,
    today: date,
    recheck_expired: bool = False,
    strict_source: bool = False,
) -> Dict[str, Any]:
    result: Dict[str, Any] = {
        "claim_id": claim["claim_id"],
        "source_url": claim["source_url"],
        "checked_on": claim["checked_on"],
        "expires_on": claim["expires_on"],
        "status": PASS,
        "detail": "",
    }

    if claim.get("superseded_by"):
        result["status"] = SUPERSEDED
        result["detail"] = f"replaced by {claim['superseded_by']}"
        return result

    normalised_assertion = normalise(claim["assertion"])
    result["normalised_assertion"] = normalised_assertion

    problem = weakness(normalised_assertion)
    if problem:
        result["status"] = WEAK
        result["reason"] = problem["code"]
        result["detail"] = problem["detail"]
        return result

    expired = _parse_date(claim["expires_on"], "expires_on") < today
    if expired and not recheck_expired:
        result["status"] = EXPIRED
        result["reason"] = "past_expires_on"
        result["detail"] = f"expired on {claim['expires_on']}; re-verify and re-date it"
        return result

    raw, content_type, error = fetcher.fetch(claim["source_url"])
    if error is not None or raw is None:
        result["status"] = UNREACHABLE
        result["reason"] = "fetch_failed"
        result["detail"] = error or "no response body"
        return result

    actual_sha = hashlib.sha256(raw).hexdigest()
    result["source_sha256"] = actual_sha
    pinned_sha = claim.get("source_sha256")
    source_changed = bool(pinned_sha) and pinned_sha != actual_sha
    result["source_changed"] = source_changed

    text, is_html = decode_body(raw, content_type)
    normalised_source = normalise(text, is_html=is_html)
    found = normalised_assertion in normalised_source
    result["found"] = found

    if expired:
        result["status"] = EXPIRED
        result["reason"] = "past_expires_on"
        result["detail"] = (
            f"expired on {claim['expires_on']}; assertion "
            + ("is still present - re-date it" if found else "is ALSO no longer present")
        )
        return result

    if not found:
        result["status"] = DRIFT
        result["reason"] = "assertion_not_found"
        result["detail"] = "the source no longer contains this assertion"
        diverged = divergence(normalised_assertion, normalised_source)
        if diverged:
            result["divergence"] = diverged
            result["detail"] = (
                f"the source matches the first {int(diverged['matched_fraction'] * 100)}% "
                "of this assertion, then diverges"
            )
        return result

    if source_changed and strict_source:
        result["status"] = DRIFT
        result["reason"] = "source_sha256_mismatch"
        result["detail"] = f"assertion still present, but the page changed (pinned {pinned_sha[:12]}...)"
        return result

    result["status"] = PASS
    result["detail"] = "source still says it" + (" (page changed elsewhere)" if source_changed else "")
    return result


# ---------------------------------------------------------------------------
# 6. Commands
# ---------------------------------------------------------------------------

STATUS_ORDER = [PASS, DRIFT, EXPIRED, UNREACHABLE, WEAK, SUPERSEDED]


def _today(args: argparse.Namespace) -> date:
    if getattr(args, "today", None):
        return _parse_date(args.today, "--today")
    return datetime.now(timezone.utc).date()


def cmd_verify(args: argparse.Namespace) -> int:
    document = load_claims(args.file)
    claims: List[Dict[str, Any]] = document["claims"]
    if args.only:
        wanted = set(args.only)
        claims = [c for c in claims if c["claim_id"] in wanted]
        if not claims:
            raise ClaimsetError(f"no claim matched --only {sorted(wanted)}")

    fetcher = Fetcher(
        user_agent=args.user_agent,
        timeout=args.timeout,
        delay=args.delay,
        respect_robots=not args.ignore_robots,
    )
    today = _today(args)

    results = [
        verify_claim(
            claim, fetcher, today,
            recheck_expired=args.recheck_expired,
            strict_source=args.strict_source,
        )
        for claim in claims
    ]

    counts = {status: 0 for status in STATUS_ORDER}
    for result in results:
        counts[result["status"]] += 1
    failed = sum(counts[status] for status in FAILING)
    if args.allow_unreachable:
        failed -= counts[UNREACHABLE]

    report = {
        "claimset": CLAIMSET_FORMAT,
        "file": args.file,
        "verified_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "user_agent": args.user_agent,
        "counts": counts,
        "ok": failed <= 0,
        "results": results,
    }

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(f"claimset {__version__}: {args.file} ({len(results)} claims, as of {today})\n")
        width = max((len(r["claim_id"]) for r in results), default=10)
        for result in results:
            print(f"  {result['status']:<12} {result['claim_id']:<{width}}  {result['detail']}")
            diverged = result.get("divergence")
            if diverged:
                print(f"  {'':<12} {'':<{width}}  you claim : \"{result['normalised_assertion'][:200]}\"")
                print(f"  {'':<12} {'':<{width}}  page says : \"{diverged['source_excerpt'][:200]}\"")
        print()
        summary = "  ".join(f"{status} {counts[status]}" for status in STATUS_ORDER if counts[status])
        print(f"  {summary}")
        if report["ok"]:
            print("\nPASS: every live claim still matches its source.")
        else:
            print(f"\nFAIL: {failed} claim(s) need attention. "
                  "Fix the page, fix the claim, or re-verify and re-date it.")
    return EXIT_OK if report["ok"] else EXIT_FAIL


def cmd_lint(args: argparse.Namespace) -> int:
    document = load_claims(args.file)  # raises on any schema problem
    claims: List[Dict[str, Any]] = document["claims"]
    today = _today(args)

    problems: List[str] = []
    warnings: List[str] = []
    for claim in claims:
        normalised = normalise(claim["assertion"])
        problem = weakness(normalised)
        if problem and not claim.get("superseded_by"):
            problems.append(f"  WEAK        {claim['claim_id']}: {problem['detail']}")
        expires = _parse_date(claim["expires_on"], "expires_on")
        days = (expires - today).days
        if 0 <= days <= args.warn_days:
            warnings.append(f"  EXPIRING    {claim['claim_id']}: expires in {days} day(s)")
        elif days < 0:
            problems.append(f"  EXPIRED     {claim['claim_id']}: expired {-days} day(s) ago")
        if claim["source_url"].startswith("http://"):
            warnings.append(f"  PLAIN HTTP  {claim['claim_id']}: source_url is not https")

    print(f"claimset {__version__}: linted {args.file} ({len(claims)} claims, as of {today})")
    print("  schema      ok")
    for line in problems + warnings:
        print(line)
    if not problems and not warnings:
        print("  all claims are well-formed, falsifiable and in date")
    return EXIT_FAIL if problems else EXIT_OK


def cmd_extract(args: argparse.Namespace) -> int:
    fetcher = Fetcher(
        user_agent=args.user_agent,
        timeout=args.timeout,
        delay=args.delay,
        respect_robots=not args.ignore_robots,
    )
    raw, content_type, error = fetcher.fetch(args.url)
    if error is not None or raw is None:
        raise ClaimsetError(f"{args.url}: {error}")
    text, is_html = decode_body(raw, content_type)
    normalised = normalise(text, is_html=is_html)
    if args.grep:
        needle = normalise(args.grep)
        hits = 0
        for match in re.finditer(re.escape(needle), normalised):
            start = max(0, match.start() - args.context)
            end = min(len(normalised), match.end() + args.context)
            print(f"...{normalised[start:end]}...")
            hits += 1
        print(f"\n{hits} occurrence(s) of {needle!r}", file=sys.stderr)
        return EXIT_OK if hits else EXIT_FAIL
    print(normalised)
    print(f"\nsha256 of raw bytes: {hashlib.sha256(raw).hexdigest()}", file=sys.stderr)
    return EXIT_OK


# ---------------------------------------------------------------------------
# 7. CLI wiring
# ---------------------------------------------------------------------------


def _add_fetch_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--user-agent", default=DEFAULT_USER_AGENT,
                        help=f"HTTP User-Agent (default: {DEFAULT_USER_AGENT})")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="per-request timeout in seconds")
    parser.add_argument("--delay", type=float, default=DEFAULT_DELAY,
                        help="minimum seconds between requests to the same host")
    parser.add_argument("--ignore-robots", action="store_true",
                        help="skip the robots.txt check (you had better own the site)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="claimset",
        description="Re-check every fact you published against the source you cited.",
    )
    parser.add_argument("--version", action="version", version=f"claimset {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    verify = sub.add_parser("verify", help="re-fetch each source and report PASS/DRIFT/EXPIRED/UNREACHABLE")
    verify.add_argument("file", help="claims.json")
    verify.add_argument("--json", action="store_true", help="machine-readable report on stdout")
    verify.add_argument("--only", action="append", metavar="CLAIM_ID", help="verify just these claims (repeatable)")
    verify.add_argument("--today", metavar="YYYY-MM-DD", help="treat this as today's date (for reproducible runs)")
    verify.add_argument("--recheck-expired", action="store_true",
                        help="also fetch expired claims, to show whether they still hold")
    verify.add_argument("--strict-source", action="store_true",
                        help="treat any source_sha256 mismatch as a failure, even if the assertion still matches")
    verify.add_argument("--allow-unreachable", action="store_true",
                        help="report but do not fail on unreachable sources")
    _add_fetch_options(verify)
    verify.set_defaults(func=cmd_verify)

    lint = sub.add_parser("lint", help="schema and falsifiability checks; makes no network requests")
    lint.add_argument("file", help="claims.json")
    lint.add_argument("--today", metavar="YYYY-MM-DD", help="treat this as today's date")
    lint.add_argument("--warn-days", type=int, default=30, help="warn about claims expiring within N days")
    lint.set_defaults(func=cmd_lint)

    extract = sub.add_parser("extract", help="print a source's normalised text, to help write verbatim spans")
    extract.add_argument("url")
    extract.add_argument("--grep", metavar="TEXT", help="show only normalised occurrences of TEXT, with context")
    extract.add_argument("--context", type=int, default=120, help="characters of context around each --grep hit")
    _add_fetch_options(extract)
    extract.set_defaults(func=cmd_extract)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except ClaimsetError as exc:
        print(f"claimset: error: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except KeyboardInterrupt:
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
