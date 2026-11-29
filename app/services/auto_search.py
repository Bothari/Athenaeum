"""Auto-search: find the best Prowlarr result for a request and snatch it."""
import logging
import re
from datetime import date, datetime, timezone

from ..database import get_db
from ..settings import get_settings
from ..services.download_clients import (
    prowlarr_search, build_prowlarr_query, _detect_format, _score_result,
)
from ..services.request_events import log_request_event, set_request_status

logger = logging.getLogger(__name__)

# How closely a release title must match the requested book before auto-search will
# grab it. 100 is an exact title+author match; a different book in the same series
# scores around 55, which is what keeps omnibus packs from being grabbed for a
# single-title request. Override per-install with auto_search.min_relevance.
DEFAULT_MIN_RELEVANCE = 60


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── Series-pack detection ──────────────────────────────────────────────────────

_SERIES_PACK_RE = re.compile(
    r'complete\s+(series|collection|set)'
    r'|box\s+set'
    r'|omnibus'
    r'|books?\s+\d+[-–—]\d+'
    r'|\d+[\s-]books?\b'
    r'|the\s+complete\b'
    # A bare number range is how most packs are actually named — "Wayward Pines 1-3"
    # never says "book". Capped at two digits so a year range in a history title
    # ("1939-1945") is not mistaken for one.
    r'|\b\d{1,2}\s*[-–—]\s*\d{1,2}\b'
    # And the collective nouns, which the pattern missed entirely.
    r'|\b(duology|trilogy|tetralogy|quartet|quintet)\b',
    re.IGNORECASE,
)


def is_series_pack(title: str) -> bool:
    """Return True if a Prowlarr result title looks like a multi-book series pack."""
    if _SERIES_PACK_RE.search(title):
        return True
    # Three or more titles separated by & or / suggest multiple books in one release
    return len(re.findall(r'\s+[&/]\s+', title)) >= 2


# ── Result ranking ─────────────────────────────────────────────────────────────

def rejection_reason(
    result: dict,
    allowed_formats: list[str],
    min_seeders: int,
    filter_series_packs: bool = True,
) -> str | None:
    """Why this release cannot be used, phrased for a person, or None if it can.

    The single source of truth for the hard filters. It returns a reason rather
    than a boolean so the same logic that rejects a release also explains it —
    auto-search used to report "no results" when every relevant match had been
    filtered out, which reads as "this book does not exist" when the truth was
    "your settings excluded everything that matched" (ath-b9k.7).
    """
    allowed_lower = {f.lower() for f in allowed_formats}
    fmt = _detect_format(result.get("title", ""))
    if fmt is not None and allowed_lower and fmt not in allowed_lower:
        return f"format {fmt} is not in your allowed formats"
    if filter_series_packs and is_series_pack(result.get("title", "")):
        return "it is a series pack rather than this book on its own"
    if result.get("protocol") == "torrent" and min_seeders > 0:
        seeders = result.get("seeders") or 0
        if seeders < min_seeders:
            return f"{seeders} seeder(s), below your minimum of {min_seeders}"
    return None


def explain_rejections(
    results: list[dict],
    allowed_formats: list[str],
    min_seeders: int,
    filter_series_packs: bool = True,
) -> dict:
    """Tally why a set of releases was rejected, for reporting back to the user.

    Returns {"counts": {reason: n}, "summary": str, "examples": [...]}. Reasons are
    grouped by their leading phrase so "format mobi" and "format azw3" collapse
    into one line rather than listing every release.
    """
    counts: dict[str, int] = {}
    examples: list[dict] = []
    for r in results:
        why = rejection_reason(r, allowed_formats, min_seeders, filter_series_packs)
        if why is None:
            continue
        counts[why] = counts.get(why, 0) + 1
        if len(examples) < 3:
            examples.append({"title": r.get("title"), "reason": why})

    if not counts:
        return {"counts": {}, "summary": "", "examples": []}

    parts = [
        f"{n} because {reason}" for reason, n in
        sorted(counts.items(), key=lambda kv: -kv[1])
    ]
    total = sum(counts.values())
    summary = (
        f"found {total} matching release(s) but none are usable: " + "; ".join(parts)
    )
    return {"counts": counts, "summary": summary, "examples": examples}


def rank_results(
    results: list[dict],
    ranking: list[dict],
    allowed_formats: list[str],
    min_seeders: int,
    filter_series_packs: bool = True,
    apply_filters: bool = True,
) -> list[dict]:
    """Filter results by hard constraints then sort by user-configured ranking stack.

    The hard filters live in rejection_reason, so whatever is excluded here can be
    explained to the user in the same terms.

    apply_filters=False ranks without discarding anything, for the manual search
    list where the user is entitled to override the filters — the ranking stack
    still needs allowed_formats, because `format` is one of the sort criteria
    (ath-b9k.3).
    """
    filtered = [
        r for r in results
        if not apply_filters
        or rejection_reason(r, allowed_formats, min_seeders, filter_series_packs) is None
    ]
    if not filtered or not ranking:
        return filtered

    format_order = {f.lower(): i for i, f in enumerate(allowed_formats)}
    n_formats = len(allowed_formats)

    def sort_key(r: dict) -> list:
        key = []
        for criterion in ranking:
            if not criterion.get("enabled", True):
                continue
            c = criterion["criterion"]
            if c == "format":
                fmt = _detect_format(r.get("title", "")) or ""
                key.append(format_order.get(fmt, n_formats))
            elif c == "seeders":
                key.append(-(r.get("seeders") or 0))
            elif c == "size":
                size = r.get("size") or 0
                key.append(-size if criterion.get("prefer", "larger") == "larger" else size)
            elif c == "age":
                age = r.get("age") or 0
                key.append(age if criterion.get("prefer", "newer") == "newer" else -age)
            elif c == "indexer_priority":
                key.append(r.get("indexerPriority") or 999)
        return key

    return sorted(filtered, key=sort_key)


# ── Task-state helpers ─────────────────────────────────────────────────────────

async def _set_task_running(msg: str):
    async with get_db() as db:
        await db.execute(
            """INSERT INTO task_state (task, running, last_result) VALUES ('auto_search', 1, ?)
               ON CONFLICT(task) DO UPDATE SET running = 1, last_result = ?""",
            (msg, msg),
        )
        await db.commit()


async def _set_task_done(result: str):
    now = _now()
    async with get_db() as db:
        await db.execute(
            """INSERT INTO task_state (task, running, last_run, last_result) VALUES ('auto_search', 0, ?, ?)
               ON CONFLICT(task) DO UPDATE SET running = 0, last_run = ?, last_result = ?""",
            (now, result, now, result),
        )
        await db.commit()


# ── Per-request search ─────────────────────────────────────────────────────────

# A request is searchable when it is still waiting, or when it failed *and* its
# most recent download also failed. The second half matters: a request that failed
# while organizing already has the file on disk, so searching again would fetch a
# second copy of something we hold — POST /requests/retry-failed is the tool for
# that one. Both the single-request path and the bulk run embed this, so they
# cannot disagree about which requests are eligible (ath-b9k.5).
SEARCHABLE_REQUEST_SQL = """(
    r.status = 'requested'
    OR (
      r.status = 'failed'
      AND (SELECT d.status FROM downloads d
            WHERE d.request_id = r.id
            ORDER BY d.grabbed_at DESC LIMIT 1) = 'failed'
    )
)"""


async def auto_search_request(request_id: str) -> bool:
    """Search Prowlarr for the given request and snatch the best result.

    Returns True if a result was snatched, False otherwise.
    Does not check search_on_request — callers are responsible for that gate.
    """
    settings = await get_settings()
    auto_cfg = settings.get("auto_search", {})
    prowlarr_cfg = settings.get("prowlarr", {})
    if not prowlarr_cfg.get("url") or not prowlarr_cfg.get("api_key"):
        return False

    async with get_db() as db:
        row = await (
            await db.execute(
                """SELECT r.id, r.type, r.narrator, r.search_count, r.book_id, b.title,
                          b.release_date,
                          (SELECT a.name FROM authors a
                           JOIN book_authors ba ON ba.author_id = a.id
                           WHERE ba.book_id = r.book_id
                           ORDER BY ba.author_position LIMIT 1) as author
                   FROM requests r JOIN books b ON b.id = r.book_id
                   WHERE r.id = ? AND """ + SEARCHABLE_REQUEST_SQL,
                (request_id,),
            )
        ).fetchone()

    if not row:
        return False

    release_date = row["release_date"] or ""
    if release_date and release_date > date.today().isoformat():
        logger.info("auto_search: skipping %s — not yet released (%s)", request_id, release_date)
        return False

    max_attempts = int(auto_cfg.get("max_attempts", 10))
    if row["search_count"] >= max_attempts:
        logger.info("auto_search: skipping %s — max attempts reached", request_id)
        return False

    now = _now()
    async with get_db() as db:
        await db.execute(
            "UPDATE requests SET search_count = search_count + 1, last_searched_at = ? WHERE id = ?",
            (now, request_id),
        )
        await db.commit()

    general = settings.get("general", {})
    fmt_key = "allowed_audiobook_formats" if row["type"] == "audiobook" else "allowed_ebook_formats"
    allowed_formats = general.get(fmt_key) or []
    min_seeders = int(auto_cfg.get("min_seeders", 1))
    ranking = auto_cfg.get("ranking") or []
    # Every other knob here is configurable; this one was a literal 60 buried in the
    # middle of the function.
    min_relevance = int(auto_cfg.get("min_relevance") or DEFAULT_MIN_RELEVANCE)

    book_id = row["book_id"]

    try:
        query = build_prowlarr_query(row["title"], row["author"] or "")
        results = await prowlarr_search(
            prowlarr_cfg, query,
            book_type=row["type"],
            title=row["title"],
            author=row["author"] or "",
        )
    except Exception as e:
        logger.warning("auto_search: Prowlarr failed for %s: %s", request_id, e)
        async with get_db() as db:
            await log_request_event(db, request_id, "auto_search_failed",
                                    {"reason": f"Prowlarr error: {e}"}, book_id=book_id)
            await db.commit()
        return False

    # Relevance filters the candidates; it is not a veto on whatever quality ranking
    # happened to put first. rank_results sorts by format, indexer priority, seeders,
    # age and size, so for any book in a series an omnibus wins on size and lands at
    # position 0 — scoring only that one made the request look unmatchable while the
    # standalone release sat directly beneath it. Requesting "Pines" found a 3-book
    # pack at relevance 55 and gave up, with two exact matches at 100 in the list.
    async with get_db() as db:
        failed_guids = {
            g["guid"]
            for g in await (
                await db.execute(
                    """SELECT DISTINCT guid FROM downloads
                        WHERE guid IS NOT NULL AND status = 'failed'
                          AND (request_id = ? OR (book_id = ? AND type IS ?))""",
                    (request_id, book_id, row["type"]),
                )
            ).fetchall()
            if g["guid"]
        }
    if failed_guids:
        before = len(results)
        results = [r for r in results if r.get("guid") not in failed_guids]
        if len(results) != before:
            logger.info(
                "auto_search: skipping %d release(s) for %s that already failed",
                before - len(results), request_id,
            )

    scored = [
        (_score_result(r.get("title", ""), row["title"], row["author"] or ""), r)
        for r in results
    ]
    relevant = [r for score, r in scored if score >= min_relevance]

    if not relevant:
        best_score, best = max(scored, key=lambda sr: sr[0], default=(0, {}))
        logger.info(
            "auto_search: skipping %s — nothing scored %d or better (best %d): %r",
            request_id, min_relevance, best_score, best.get("title"),
        )
        async with get_db() as db:
            await log_request_event(db, request_id, "auto_search_no_results",
                                    {"query": query, "total_results": len(results),
                                     "relevant": 0, "min_relevance": min_relevance,
                                     "best_score": best_score,
                                     "best_title": best.get("title")}, book_id=book_id)
            await db.commit()
        return False

    ranked = rank_results(relevant, ranking, allowed_formats, min_seeders)

    if not ranked:
        # "nothing matched" and "everything that matched was excluded by your
        # settings" are different answers, and only the second is actionable.
        rejected = explain_rejections(relevant, allowed_formats, min_seeders)
        logger.info("auto_search: %s — %s", request_id, rejected["summary"])
        async with get_db() as db:
            await log_request_event(
                db, request_id, "auto_search_unusable",
                {"query": query, "total_results": len(results),
                 "relevant": len(relevant), "filtered": 0,
                 "reason": rejected["summary"],
                 "rejected_by": rejected["counts"],
                 "examples": rejected["examples"]},
                book_id=book_id,
            )
            await db.commit()
        return False

    best = ranked[0]
    best_score = _score_result(best.get("title", ""), row["title"], row["author"] or "")

    protocol = best.get("protocol")
    download_url = best.get("downloadUrl") or ""
    if not download_url:
        return False

    from .downloads import NoClientConfigured, create_download, select_client

    try:
        client, client_name = select_client(settings, protocol)
    except NoClientConfigured as e:
        logger.warning("auto_search: %s for %s", e, request_id)
        return False

    try:
        download_id = await client.add(download_url)
    except Exception as e:
        logger.warning("auto_search: download client error for %s: %s", request_id, e)
        async with get_db() as db:
            await log_request_event(db, request_id, "auto_search_failed",
                                    {"reason": f"download client: {e}"}, book_id=book_id)
            await db.commit()
        return False

    now = _now()
    async with get_db() as db:
        await create_download(
            db, release=best, download_client=client_name,
            download_id=download_id, request_id=request_id, book_id=book_id,
            grab_source="auto", relevance_score=best_score,
        )
        await log_request_event(db, request_id, "auto_search_snatched", {
            "title": best.get("title"),
            "indexer": best.get("indexer"),
            "protocol": protocol,
            "size": best.get("size"),
            "seeders": best.get("seeders"),
            "format": _detect_format(best.get("title", "")),
        }, book_id=book_id)
        await set_request_status(db, request_id, "snatched", now, book_id=book_id)
        await db.commit()

    logger.info("auto_search: snatched %r for request %s", best.get("title"), request_id)
    return True


# ── Bulk run (scheduled task + manual trigger) ─────────────────────────────────

async def run_auto_search_all():
    """Search all pending requests. Called by the task loop and the manual /sync/auto-search endpoint."""
    settings = await get_settings()
    auto_cfg = settings.get("auto_search", {})
    max_attempts = int(auto_cfg.get("max_attempts", 10))

    today = date.today().isoformat()
    async with get_db() as db:
        rows = await (
            await db.execute(
                """SELECT r.id FROM requests r JOIN books b ON b.id = r.book_id
                   WHERE r.search_count < ?
                   AND (b.release_date IS NULL OR b.release_date = '' OR b.release_date <= ?)
                   AND """ + SEARCHABLE_REQUEST_SQL,
                (max_attempts, today),
            )
        ).fetchall()

    if not rows:
        await _set_task_done("no pending requests")
        return

    await _set_task_running(f"searching {len(rows)} request(s)...")

    snatched = 0
    errors = 0
    for row in rows:
        try:
            if await auto_search_request(row["id"]):
                snatched += 1
        except Exception as e:
            errors += 1
            logger.warning("auto_search: failed for request %s: %s", row["id"], e)

    parts = [f"{snatched}/{len(rows)} snatched"]
    if errors:
        parts.append(f"{errors} errors")
    await _set_task_done(", ".join(parts))
