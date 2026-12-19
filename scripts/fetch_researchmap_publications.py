#!/usr/bin/env python3
"""Regenerate _publications/*-rm-*.md from the researchmap Web API.

Usage:  python3 scripts/fetch_researchmap_publications.py [slug]

The account defaults to the one `researchmap_url` in _config.yml names.

API: https://api.researchmap.jp/{slug}/published_papers  (public read)

Design notes
------------
* Everything is fetched and validated **before** any file is touched. A failed
  or empty response leaves the existing publication list untouched rather than
  deleting it (see pubsync_common.apply_generated).
* Results are paginated until the API stops returning new records, and the
  count is checked against the reported total. A short read is an error, not a
  silently truncated list.
* A dropped connection, a timeout or an HTTP 429/5xx from the API is retried
  (pubsync_common.http_get: five attempts, growing pauses) before the run is
  declared failed, and a failure is reported as one line rather than a
  traceback. researchmap does drop connections now and then ("Remote end
  closed connection without response", 2026-09-05).
* Permalinks are keyed on the researchmap record id alone. The publication date
  is metadata that researchmap does edit, and folding it into the URL meant a
  date correction silently moved the page. `redirect_from` keeps the earlier
  URLs working (pubsync_common.page_urls).
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from pubsync_common import (  # noqa: E402
    SyncAbort,
    allow_shrink_from_env,
    annotate,
    apply_generated,
    build_citation,
    front_matter,
    http_get_json,
    iso_day,
    log,
    normalize_doi,
    page_urls,
    researchmap_slug,
)

API_ROOT = "https://api.researchmap.jp"
PAGE_SIZE = 100
MAX_PAGES = 50

# researchmap published_paper_type -> _config.yml publication_category key.
# Unknown types are reported rather than silently filed under "conferences".
TYPE_TO_CATEGORY = {
    "scientific_journal": "manuscripts",
    "international_journal": "manuscripts",
    "national_journal": "manuscripts",
    "joint_international_journal": "manuscripts",
    "joint_national_journal": "manuscripts",
    "in_book": "books",
    "book": "books",
    "book_chapter": "books",
    "international_conference_proceedings": "conferences",
    "national_conference_proceedings": "conferences",
    "international_conference_paper": "conferences",
    "national_conference_paper": "conferences",
    "international_conference": "conferences",
    "national_conference": "conferences",
    "symposium": "conferences",
    "summary_international_conference": "conferences",
    "summary_national_conference": "conferences",
    "research_institution": "manuscripts",
    "technical_report": "manuscripts",
    "doctoral_thesis": "manuscripts",
    "master_thesis": "manuscripts",
    "misc": "manuscripts",
}
DEFAULT_CATEGORY = "conferences"


def pick_localized(obj: object, prefer: tuple[str, ...] = ("en", "ja")) -> str:
    if not isinstance(obj, dict):
        return ""
    for lang in prefer:
        value = obj.get(lang)
        if value:
            return str(value).strip()
    for value in obj.values():
        if value:
            return str(value).strip()
    return ""


def record_language(paper_title: object) -> str:
    """Which language list this record belongs to.

    A record carrying an English title is shown on the English list; a
    Japanese-only record is shown on the Japanese list only.
    """
    if not isinstance(paper_title, dict):
        return "en"
    if (paper_title.get("en") or "").strip():
        return "en"
    if (paper_title.get("ja") or "").strip():
        return "ja"
    return "en"


def format_authors(item: dict) -> str:
    """Author names as one string; a Japanese-only author list uses the
    full-width comma the Japanese pages use everywhere else."""
    authors = item.get("authors")
    if not isinstance(authors, dict):
        return ""
    for lang in ("en", "ja"):
        entries = authors.get(lang)
        if isinstance(entries, list) and entries:
            names = [
                str(e.get("name", "")).strip()
                for e in entries
                if isinstance(e, dict) and str(e.get("name", "")).strip()
            ]
            if names:
                return ("，" if lang == "ja" else ", ").join(names)
    return ""


def normalize_date(pub_date: object) -> str | None:
    """researchmap dates arrive as YYYY, YYYY-MM or YYYY-MM-DD.

    None when there is no usable date; the caller reports that rather than
    substituting the record's modification timestamp, which is not a
    publication date and silently mis-sorts the entry.
    """
    return iso_day(pub_date, allow_year=True)


def paper_url(item: dict) -> str:
    """Prefer a DOI over a bare URL, wherever each appears in see_also."""
    see_also = item.get("see_also")
    if isinstance(see_also, list):
        for label in ("doi", "url"):
            for entry in see_also:
                if isinstance(entry, dict) and entry.get("label") == label and entry.get("@id"):
                    return str(entry["@id"]).strip()
    identifiers = item.get("identifiers")
    if isinstance(identifiers, dict) and isinstance(identifiers.get("doi"), list):
        for value in identifiers["doi"]:
            doi = normalize_doi(value)
            if doi:
                return f"https://doi.org/{doi}"
    return ""


def venue_line(item: dict) -> str:
    name = pick_localized(item.get("publication_name")) or pick_localized(item.get("publisher"))
    bits = [name] if name else []
    volume = item.get("volume")
    if volume:
        bits.append(f"vol. {volume}")
    start, end = item.get("starting_page"), item.get("ending_page")
    if start and end:
        bits.append(f"pp. {start}–{end}")
    elif start:
        bits.append(f"p. {start}")
    # Comma-separated: periods here read as sentence breaks inside the venue.
    return ", ".join(bits) if bits else "Unknown venue"


def category_for(item: dict, unknown_types: set[str]) -> str:
    paper_type = str(item.get("published_paper_type") or "").strip()
    if paper_type in TYPE_TO_CATEGORY:
        return TYPE_TO_CATEGORY[paper_type]
    if paper_type:
        unknown_types.add(paper_type)
    return DEFAULT_CATEGORY


def fetch_page(url: str) -> object:
    """GET one API page as parsed JSON.

    Transient failures are retried inside http_get_json. Anything else — a 404
    for a wrong slug, a body that is not JSON — is a SyncAbort at once.
    """
    try:
        return http_get_json(url, tag="researchmap")
    except urllib.error.HTTPError as exc:
        raise SyncAbort(f"researchmap API returned HTTP {exc.code} for {url}") from exc


def _cache_path(slug: str, achievement: str) -> Path | None:
    cache_dir = (os.environ.get("RESEARCHMAP_CACHE_DIR") or "").strip()
    if not cache_dir:
        return None
    safe_slug = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in slug)
    safe_ach = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in achievement)
    return Path(cache_dir) / f"{safe_slug}_{safe_ach}.json"


def fetch_items(slug: str, achievement: str = "published_papers") -> list[dict]:
    """Page through one of the researchmap achievement lists (published_papers
    by default; the preprint sync reads misc) until every record is retrieved."""
    cache_file = _cache_path(slug, achievement)
    if cache_file and cache_file.is_file():
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            if isinstance(cached, list):
                log(f"[researchmap] loaded {len(cached)} {achievement} record(s) from cache")
                return cached
        except (OSError, json.JSONDecodeError):
            pass

    collected: list[dict] = []
    seen_ids: set[str] = set()
    total_reported: int | None = None

    for page in range(MAX_PAGES):
        start = page * PAGE_SIZE + 1
        url = f"{API_ROOT}/{slug}/{achievement}?limit={PAGE_SIZE}&start={start}"
        payload = fetch_page(url)

        if not isinstance(payload, dict):
            raise SyncAbort(f"researchmap API returned {type(payload).__name__}, expected object")

        if total_reported is None:
            for key in ("totalResults", "total_results", "rm:totalResults"):
                if isinstance(payload.get(key), int):
                    total_reported = payload[key]
                    break

        items = payload.get("items")
        if items is None:
            raise SyncAbort(f"researchmap response has no 'items' key (keys: {sorted(payload)})")
        if not isinstance(items, list):
            raise SyncAbort(f"researchmap 'items' is {type(items).__name__}, expected list")
        if not items:
            break

        new_on_page = 0
        for item in items:
            if not isinstance(item, dict):
                continue
            rm_id = str(item.get("rm:id") or "").strip()
            if not rm_id or rm_id in seen_ids:
                continue
            seen_ids.add(rm_id)
            collected.append(item)
            new_on_page += 1

        if new_on_page == 0 or len(items) < PAGE_SIZE:
            break
    else:
        raise SyncAbort(f"pagination did not terminate after {MAX_PAGES} pages")

    if total_reported is not None and len(collected) < total_reported:
        raise SyncAbort(
            f"short read: got {len(collected)} record(s) but the API reports "
            f"{total_reported}. Refusing to publish a truncated list."
        )

    log(f"[researchmap] fetched {len(collected)} {achievement} record(s)"
        + (f" (API total: {total_reported})" if total_reported is not None else ""))

    if cache_file:
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(json.dumps(collected, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
    return collected


def render(item: dict, unknown_types: set[str], skipped: list[str]) -> tuple[str, str] | None:
    rm_id = str(item.get("rm:id") or "").strip()
    if not rm_id:
        skipped.append("record without rm:id")
        return None

    title = pick_localized(item.get("paper_title"))
    if not title:
        skipped.append(f"rm:{rm_id} has no title")
        return None

    date_iso = normalize_date(item.get("publication_date"))
    if date_iso is None:
        skipped.append(f"rm:{rm_id} ({title[:40]}) has no usable publication_date")
        return None

    authors = format_authors(item)
    venue = venue_line(item)
    year = date_iso[:4]
    citation = build_citation(authors or "Satoshi Nakano", year, title, venue)

    fields: list[tuple[str, object]] = [
        ("title", title),
        ("collection", "publications"),
        ("category", category_for(item, unknown_types)),
        ("lang", record_language(item.get("paper_title"))),
        *page_urls(f"rm-{rm_id}", date_iso),
        ("date", date_iso),
        ("venue", venue),
        ("paperurl", paper_url(item)),
        ("authors", authors),
        ("citation", citation),
    ]
    return f"{date_iso}-rm-{rm_id}.md", front_matter(fields)


def main() -> int:
    try:
        slug = researchmap_slug()
        items = fetch_items(slug)
    except SyncAbort as exc:
        annotate("error", f"[researchmap] {exc}")
        return 1

    unknown_types: set[str] = set()
    skipped: list[str] = []
    generated: dict[str, str] = {}
    for item in items:
        rendered = render(item, unknown_types, skipped)
        if rendered:
            name, content = rendered
            generated[name] = content

    for note in skipped:
        log(f"[researchmap] skipped: {note}")
    if unknown_types:
        annotate(
            "warning",
            "[researchmap] unmapped published_paper_type(s) filed under "
            f"'{DEFAULT_CATEGORY}': {', '.join(sorted(unknown_types))}. "
            "Add them to TYPE_TO_CATEGORY.",
        )

    try:
        written, deleted, unchanged = apply_generated(
            pattern="*-rm-*.md",
            generated=generated,
            min_expected=1,
            allow_shrink=allow_shrink_from_env(),
        )
    except SyncAbort as exc:
        annotate("error", f"[researchmap] {exc}")
        return 1

    log(
        f"[researchmap] {len(generated)} record(s) from researchmap/{slug}: "
        f"{written} written, {deleted} removed, {unchanged} unchanged"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
