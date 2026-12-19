#!/usr/bin/env python3
"""Shared helpers for the publication sync scripts.

Both sync scripts regenerate a set of files under _publications/. The important
rule they share: **never delete the old set before the new set is known good.**
An empty or malformed API response must leave the site exactly as it was, not
wipe the publication list. `apply_generated()` enforces that.

Everything that talks to the network goes through `http_get()` here, so the
retry policy, the User-Agent and the timeout are decided in one place. The two
scripts used to carry their own copies, and the copies had drifted: the preprint
one did not retry a dropped connection at all, and its requests to researchmap
never carried the contact address.
"""

from __future__ import annotations

import datetime
import gzip
import html
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PUB_DIR = REPO_ROOT / "_publications"
CONFIG_PATH = REPO_ROOT / "_config.yml"


def researchmap_slug(argv: list[str] | None = None) -> str:
    """The researchmap account to read: the first command-line argument if one
    is given, otherwise the path of `researchmap_url` in _config.yml, so the
    account is named in one place."""
    args = sys.argv[1:] if argv is None else argv
    if args and args[0].strip():
        return args[0].strip()
    m = re.search(r'^researchmap_url\s*:\s*"?https?://researchmap\.jp/([^/?"\s]+)',
                  CONFIG_PATH.read_text(encoding="utf-8"), re.M)
    if not m:
        raise SyncAbort(f"no researchmap_url in {CONFIG_PATH.name}, and no account given")
    return m.group(1)


# ------------------------------------------------------------------ logging


def log(msg: str) -> None:
    print(msg, file=sys.stderr)


def annotate(level: str, msg: str) -> None:
    """Log a warning or error, and surface it in the Actions run summary.

    GitHub picks `::warning::` / `::error::` lines up from stdout. Outside
    Actions only the log line is written.
    """
    log(f"{level.upper()}: {msg}")
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::{level}::{msg}", flush=True)


# --------------------------------------------------------------------- HTTP

RETRY_ATTEMPTS = 5
RETRY_DELAYS = (3.0, 6.0, 12.0, 24.0)   # pauses between attempts, seconds
RETRY_MAX_WAIT = 90.0                    # cap on a server's Retry-After
TRANSIENT_HTTP = frozenset({408, 425, 429, 500, 502, 503, 504})
_sleep = time.sleep  # replaced in tests


def user_agent() -> str:
    """Identify the site to the APIs. A contact address, when configured, puts
    the requests in Crossref's and DataCite's polite pools."""
    mail = (os.environ.get("CROSSREF_CONTACT_EMAIL") or "").strip()
    base = "gdac-lab-site/1.0 (https://github.com/gdac-lab/gdac-lab.github.io)"
    return f"{base}; mailto:{mail}" if mail else base


def _retry_after(exc: urllib.error.HTTPError) -> float | None:
    raw = exc.headers.get("Retry-After") if exc.headers else None
    try:
        return float(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def http_get(
    url: str,
    *,
    accept: str = "application/json",
    timeout: float = 60.0,
    tag: str = "http",
) -> bytes:
    """GET `url`, retrying the failures that are worth retrying.

    Retried, with a growing pause: a dropped or reset connection, a timeout, a
    DNS or connect failure, and HTTP 408/425/429/5xx (a Retry-After header is
    honoured, up to RETRY_MAX_WAIT). Any other HTTP status is raised at once as
    urllib.error.HTTPError, so a caller can read 404 as "not held here" and 406
    as "refused". When the retries are used up, SyncAbort is raised with the
    last problem in one line rather than a traceback.
    """
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": user_agent(),
            "Accept": accept,
            "Accept-Encoding": "gzip",
        },
    )
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        wait_hint: float | None = None
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
                headers = getattr(resp, "headers", None)
                encoding = (headers.get("Content-Encoding") or "").lower() if headers else ""
                if "gzip" in encoding:
                    data = gzip.decompress(data)
                return data
        except urllib.error.HTTPError as exc:
            if exc.code not in TRANSIENT_HTTP:
                raise
            problem = f"HTTP {exc.code}"
            wait_hint = _retry_after(exc)
        except urllib.error.URLError as exc:
            problem = f"unreachable ({exc.reason})"
        except (http.client.HTTPException, OSError) as exc:
            # RemoteDisconnected, IncompleteRead, a reset or a read timeout:
            # urllib lets these through without wrapping them in URLError.
            problem = type(exc).__name__ + (f": {exc}" if str(exc) else "")

        if attempt == RETRY_ATTEMPTS:
            raise SyncAbort(f"{url} failed {RETRY_ATTEMPTS} times; last: {problem}")
        wait = RETRY_DELAYS[min(attempt, len(RETRY_DELAYS)) - 1]
        if wait_hint is not None:
            wait = min(max(wait, wait_hint), RETRY_MAX_WAIT)
        log(f"[{tag}] {problem}; retry {attempt}/{RETRY_ATTEMPTS - 1} in {wait:.0f}s ({url})")
        _sleep(wait)
    raise AssertionError("unreachable")  # pragma: no cover


def http_get_json(url: str, *, timeout: float = 60.0, tag: str = "http") -> object:
    """`http_get` for a JSON API. A body that is not JSON is a SyncAbort."""
    body = http_get(url, accept="application/json", timeout=timeout, tag=tag)
    try:
        return json.loads(body)
    except json.JSONDecodeError as exc:
        raise SyncAbort(f"{url} returned a body that is not JSON: {exc}") from exc


# ------------------------------------------------------------- identifiers
#
# One reading of a DOI and of an arXiv id for every script, whatever form it
# arrives in: bare, behind a resolver or a publisher URL, with "doi:" or
# "arXiv:" in front, or with an arXiv version suffix.

# A DOI ends at whitespace, a quote, an angle bracket, or the query string or
# fragment of the URL it was cut from ("…/doi/10.1002/rnc.6000?af=R").
_DOI = re.compile(r"10\.\d{4,9}/[^\s\"'<>?#]+")
# New-style arXiv ids (2007 onward): YYMM.NNNN until 2014, YYMM.NNNNN after.
_ARXIV_ID = r"(\d{2})(0[1-9]|1[0-2])\.(\d{4,5})(?:v\d+)?(?!\d)"
# In free text an id counts only where it is marked as one.
_ARXIV_IN_TEXT = re.compile(r"(?:arxiv\.org/(?:abs|pdf)/(?:arxiv:)?|arxiv:\s*|10\.48550/arxiv\.)"
                            + _ARXIV_ID, re.I)
_ARXIV_ALONE = re.compile(r"^\s*(?:arxiv:\s*)?" + _ARXIV_ID + r"\s*$", re.I)


def _arxiv_id(yy: str, mm: str, number: str) -> str | None:
    # Four digits after the dot until 2014, five from 2015: arXiv answers any
    # other combination with an "Error" record, not with a 404.
    return f"{yy}{mm}.{number}" if len(number) == (5 if int(yy) >= 15 else 4) else None


def normalize_doi(value: object) -> str | None:
    """The DOI in `value`, without resolver or trailing punctuation; None if none."""
    m = _DOI.search(str(value or ""))
    return m.group(0).rstrip(".,;:)]}") if m else None


def normalize_arxiv_id(value: object) -> str | None:
    """The arXiv id `value` names, e.g. "2503.16715"; None if it names none.

    Accepts a bare id, "arXiv:<id>", an abs/pdf URL and the 10.48550 DOI, each
    with or without a version suffix.
    """
    text = str(value or "")
    m = _ARXIV_ALONE.match(text) or _ARXIV_IN_TEXT.search(text)
    return _arxiv_id(*m.groups()) if m else None


def arxiv_ids_in_text(text: str) -> list[str]:
    """Every arXiv id marked as one in `text`, in order, each once."""
    found = [_arxiv_id(*m.groups()) for m in _ARXIV_IN_TEXT.finditer(text or "")]
    return list(dict.fromkeys(a for a in found if a))


_TAG = re.compile(r"<[^>]+>")
_MATH = re.compile(r"<((?:\w+:)?math)\b[^>]*>(.*?)</\1\s*>", re.S)


def _math_text(m: re.Match) -> str:
    # Inline MathML puts every symbol in an element of its own: SO(3) arrives
    # as <mi>S</mi><mi>O</mi><mo>(</mo>..., which must read "SO(3)", not
    # "S O ( 3 )". Drop the layout whitespace between elements, keep the text.
    return _TAG.sub("", re.sub(r">\s+<", "><", m.group(2))).strip()


def clean_text(value: object) -> str:
    """Plain text from an API string: entities decoded, JATS/MathML markup
    removed, whitespace collapsed to single spaces."""
    text = html.unescape(str(value or ""))
    text = _MATH.sub(_math_text, text)
    text = _TAG.sub(" ", text)
    return " ".join(text.split())


# ---------------------------------------------------------------- Crossref

# The preprint script and the CV bibliography both read Crossref.
CROSSREF_API = "https://api.crossref.org/works/"


def crossref_fetch(doi: str) -> dict | None:
    """The Crossref work record, or None when Crossref does not hold the DOI."""
    url = CROSSREF_API + urllib.parse.quote(doi.strip(), safe="")
    try:
        payload = http_get_json(url, tag="crossref")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise
    if not isinstance(payload, dict) or payload.get("status") != "ok":
        return None
    return payload.get("message") or {}


def crossref_first(msg: dict, key: str) -> str:
    """The first entry of a Crossref list field (title, container-title), cleaned."""
    value = msg.get(key)
    if isinstance(value, list):
        value = value[0] if value else ""
    return clean_text(value)


def crossref_date(msg: dict, keys: tuple[str, ...] = (
        "published-print", "published-online", "issued", "created")) -> tuple[int, int | None, int | None] | None:
    """(year, month, day) from the first of `keys` that carries a year.

    Crossref leaves out what it does not know, and sometimes sends
    [[null]] for a date it has no part of; either way the next key is tried.
    """
    for key in keys:
        parts = (msg.get(key) or {}).get("date-parts")
        if not (isinstance(parts, list) and parts and isinstance(parts[0], list)):
            continue
        dp = [p if isinstance(p, int) else None for p in parts[0]] + [None, None]
        if dp[0]:
            return dp[0], dp[1], dp[2] if dp[1] else None
    return None


def crossref_authors(msg: dict) -> list[tuple[str, str, str]]:
    """(given, family, literal) for each author, cleaned; literal is the name
    of an organisation, which has no given or family part."""
    people = []
    for a in msg.get("author") or []:
        if isinstance(a, dict):
            people.append((clean_text(a.get("given")), clean_text(a.get("family")), clean_text(a.get("name"))))
    return [p for p in people if any(p)]


# -------------------------------------------------------------------- text


def yaml_sq(s: object) -> str:
    """Escape a value for a YAML single-quoted scalar."""
    return str(s).replace("'", "''")


def html_esc(s: object) -> str:
    return (
        str(s)
        .replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


# Hiragana / Katakana / CJK ideographs
_JA_RE = re.compile(r"[぀-ヿ一-鿿]")


def title_language(title: str) -> str:
    """Rough language tag used to decide which publication list an entry joins."""
    return "ja" if title and _JA_RE.search(title) else "en"


def iso_day(raw: object, *, allow_year: bool = False) -> str | None:
    """Normalise a date to YYYY-MM-DD.

    Accepts YYYY-MM-DD (a longer timestamp is cut to its day), YYYY-MM (day 1)
    and, when `allow_year` is set, a bare YYYY (January 1). Anything else is
    None: the caller decides whether that means "report and skip" or "fall
    back", rather than a made-up date going into a file name.
    """
    text = str(raw or "").strip()
    m = re.match(r"\d{4}-\d{2}-\d{2}", text)
    if m:
        day = m.group(0)
    elif re.fullmatch(r"\d{4}-\d{2}", text):
        day = f"{text}-01"
    elif allow_year and re.fullmatch(r"\d{4}", text):
        day = f"{text}-01-01"
    else:
        return None
    # Jekyll refuses a date that is not on the calendar, and deploy.yml builds
    # whatever is committed, so one bad date would stop every deploy.
    try:
        datetime.date.fromisoformat(day)
    except ValueError:
        return None
    return day


def build_citation(authors: str, year: str, title: str, venue: str) -> str:
    return (
        f"{html_esc(authors)} ({year}). "
        f"&quot;{html_esc(title)}&quot; <i>{html_esc(venue)}</i>."
    )


def page_urls(stem: str, date_iso: str) -> list[tuple[str, object]]:
    """The permalink and redirect_from fields of a publication page.

    The page lives at /publication/<stem>/ (a directory, served as its
    index.html by any static server). The two earlier forms still redirect
    there: /publication/<stem>, which only resolved where the server mapped an
    extensionless URL to its .html file, and /publication/<date>-<stem>, from
    before the URL stopped depending on the publication date.
    """
    return [
        ("permalink", f"/publication/{stem}/"),
        ("redirect_from", [f"/publication/{stem}", f"/publication/{date_iso}-{stem}"]),
    ]


def front_matter(fields: list[tuple[str, object]]) -> str:
    """Render front matter. Values of None/'' are dropped; lists become YAML lists."""
    lines = ["---"]
    for key, value in fields:
        if value is None or value == "":
            continue
        if isinstance(value, list):
            lines.append(f"{key}:")
            lines.extend(f"  - {yaml_sq(v)}" for v in value)
        elif isinstance(value, str) and key in ("collection", "category", "lang", "permalink", "date"):
            lines.append(f"{key}: {value}")  # simple scalars, no quoting needed
        else:
            lines.append(f"{key}: '{yaml_sq(value)}'")
    lines.append("---")
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------- files


class SyncAbort(RuntimeError):
    """Raised when a sync result is too suspect to apply, or a fetch gave up."""


def apply_generated(
    *,
    pattern: str,
    generated: dict[str, str],
    min_expected: int = 1,
    shrink_floor: float = 0.5,
    allow_shrink: bool = False,
    removed_on_purpose: int = 0,
) -> tuple[int, int, int]:
    """Replace every PUB_DIR file matching `pattern` with `generated`.

    `generated` maps filename -> file content. Files matching `pattern` that are
    absent from `generated` are deleted; everything else is left alone.

    Refuses to apply (raises SyncAbort) when the new set looks like a failed
    fetch rather than a real change:
      * fewer than `min_expected` records, or
      * a drop to below `shrink_floor` of the previous count.
    `allow_shrink` (SYNC_ALLOW_SHRINK=1) overrides the shrink guard for the
    legitimate case of genuinely removing records. `removed_on_purpose` counts
    records the caller dropped deliberately (a preprint replaced by its
    published version); the guard measures the rest against what remains.

    Returns (written, deleted, unchanged).
    """
    existing = {p.name: p for p in PUB_DIR.glob(pattern)}

    if len(generated) < min_expected:
        raise SyncAbort(
            f"refusing to apply: got {len(generated)} record(s), expected at least "
            f"{min_expected}. Leaving {len(existing)} existing file(s) untouched."
        )

    remaining = len(existing) - removed_on_purpose
    if remaining > 0 and not allow_shrink:
        ratio = len(generated) / remaining
        if ratio < shrink_floor:
            raise SyncAbort(
                f"refusing to apply: record count would fall from {len(existing)} to "
                f"{len(generated)} ({ratio:.0%}). Re-run with SYNC_ALLOW_SHRINK=1 if this "
                f"is intentional."
            )

    PUB_DIR.mkdir(parents=True, exist_ok=True)
    written = unchanged = 0
    for name, content in sorted(generated.items()):
        path = PUB_DIR / name
        if path.exists() and path.read_text(encoding="utf-8") == content:
            unchanged += 1
            continue
        path.write_text(content, encoding="utf-8")
        written += 1

    deleted = 0
    for name, path in sorted(existing.items()):
        if name not in generated:
            path.unlink()
            deleted += 1

    return written, deleted, unchanged


def allow_shrink_from_env() -> bool:
    return (os.environ.get("SYNC_ALLOW_SHRINK") or "").strip().lower() in ("1", "true", "yes")
