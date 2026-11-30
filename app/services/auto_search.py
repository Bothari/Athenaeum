"""Acquisition: the two ways a release gets found and grabbed.

TARGETED SEARCH (auto_search_request) is a one-shot, used when there is a reason
to go and look right now — a request was just created, a person pressed search,
or a download failed and we are trying again.

RSS WATCH (run_rss_watch) is the standing background mechanism: it polls each
indexer's recent-items feed and matches new arrivals against every outstanding
request, forever. It replaced re-searching every wanted title every few hours,
which could never discover the moment a release appeared — the only question that
matters for a book that does not exist yet — and which is why requests had been
abandoned to a max-attempts counter that no longer exists (ath-vdd).
"""
import logging
import re
from datetime import date, datetime, timedelta, timezone

from ..database import get_db
from ..settings import get_settings, save_settings
from ..services.download_clients import (
    ProwlarrIndexersUnavailable, prowlarr_search, prowlarr_feed_by_indexer,
    score_release,
    build_prowlarr_query, _detect_format,
)
from ..services.request_events import log_request_event, set_request_status

logger = logging.getLogger(__name__)

# How closely a release title must match the requested book before auto-search will
# grab it. 100 is an exact title+author match; a different book in the same series
# scores around 55, which is what keeps omnibus packs from being grabbed for a
# single-title request. Override per-install with auto_search.min_relevance.
DEFAULT_MIN_RELEVANCE = 60

# The feed gets a stricter default than a targeted search, deliberately. In a
# targeted search the query has already constrained the candidates, so 60 is
# scoring near-misses of a book we asked for. The feed is unconstrained — it is
# whatever the indexers posted lately, and a snapshot of 450 items included a
# Windows 11 ISO and several newspaper PDFs, because usenet indexers map loosely
# into book categories. At 60, against hundreds of unrelated titles, a false
# positive grabs a Windows ISO as a book, unattended and at 3am. Override
# per-install with auto_search.min_feed_relevance.
DEFAULT_MIN_FEED_RELEVANCE = 85

# How far ahead of a book's release date to start watching for it.
#
# A release does not appear on the indexers on its release day. Measured on the
# live indexers: Brandon Sanderson's 'The Fires of December' (released
# 2026-12-08) was posted 2026-09-15, and Adrienne Young's 'Chosen Son'
# (2026-12-15) was posted 2026-11-09 — 12 and 5 weeks early. The feed is a
# 100-item-per-indexer window, so anything posted before we start watching has
# scrolled out of it by the time we look, and only a targeted search would ever
# find it again.
#
# This is therefore the deadline, not the release date: a request becomes
# watchable this many days before its book is due. Nothing is lost by making it
# generous — an unreleased book simply does not appear in the feed, so the extra
# days cost one more title to score per poll and nothing else.
# Override per-install with auto_search.watch_lead_days.
DEFAULT_WATCH_LEAD_DAYS = 7


def watch_horizon(auto_cfg: dict) -> str:
    """The latest release date a request may have and still be watched today.

    Returned as an ISO date so it compares directly against books.release_date,
    which is stored as text. A book with no release date recorded is watched
    regardless; this only decides how far into the future we look.
    """
    try:
        lead = int(auto_cfg.get("watch_lead_days", DEFAULT_WATCH_LEAD_DAYS))
    except (TypeError, ValueError):
        lead = DEFAULT_WATCH_LEAD_DAYS
    lead = max(0, lead)
    return (date.today() + timedelta(days=lead)).isoformat()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── One-time settings migration ───────────────────────────────────────────────

# What a feed watch should poll at. Matches the shipped default; defined here so
# the migration and the default cannot drift apart.
RSS_WATCH_CRON = "*/30 * * * *"


async def migrate_auto_search_cadence() -> str | None:
    """Re-pace an existing install's auto_search schedule for the feed watch.

    The stored cron was tuned for a different mechanism: a few-hourly pass that
    cost one Prowlarr search per wanted title. Left alone, this install would keep
    polling the feed every four or six hours and miss almost everything, because a
    fresh post is only near the top of a 100-item window for a short while.
    Settings have no versioned migration system, so this is the same shape as
    migrate_type_dirs_to_template: idempotent, and narrow about what it touches.

    Deliberately conservative. It rewrites only a cron that is coarser than
    hourly, which is the signature of the old mechanism, and leaves alone:
      * a blank entry, which means the task is disabled (ath-w03) and is a choice
      * anything already sub-hourly ('*/15 * * * *'), i.e. already feed-shaped
      * anything hourly ('0 * * * *'), which is within the range *arrs use

    Returns the new cron if it changed one, else None.
    """
    settings = await get_settings()
    current = (settings.get("schedule", {}) or {}).get("auto_search")
    if current is None:
        return None
    # Prod's value carried a trailing space, so normalise before parsing rather
    # than after deciding.
    fields = str(current).split()
    if len(fields) != 5:
        return None
    minute, hour = fields[0], fields[1]
    if minute.startswith("*/") or hour == "*":
        return None

    await save_settings({"schedule": {"auto_search": RSS_WATCH_CRON}})
    logger.info(
        "settings: auto_search schedule re-paced from %r to %r — the task now "
        "watches the indexer feeds rather than re-searching every wanted title, "
        "and wants to run far more often",
        str(current).strip(), RSS_WATCH_CRON,
    )
    return RSS_WATCH_CRON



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


# ── Shared grab path ──────────────────────────────────────────────────────────

async def _drop_failed_releases(
    results: list[dict], request_id: str, book_id: str, book_type: str
) -> list[dict]:
    """Remove releases whose guid already failed for this book.

    Re-grabbing a release that failed last time produces the same failure, and on
    the feed path it would do so every half hour forever, since a failed request
    stays eligible. Matched on guid rather than title because the same release is
    reposted under cosmetically different names.
    """
    async with get_db() as db:
        failed_guids = {
            g["guid"]
            for g in await (
                await db.execute(
                    """SELECT DISTINCT guid FROM downloads
                        WHERE guid IS NOT NULL AND status = 'failed'
                          AND (request_id = ? OR (book_id = ? AND type IS ?))""",
                    (request_id, book_id, book_type),
                )
            ).fetchall()
            if g["guid"]
        }
    if not failed_guids:
        return results
    kept = [r for r in results if r.get("guid") not in failed_guids]
    if len(kept) != len(results):
        logger.info(
            "skipping %d release(s) for %s that already failed",
            len(results) - len(kept), request_id,
        )
    return kept


async def grab_for_request(
    settings: dict,
    request_id: str,
    book_id: str,
    release: dict,
    relevance: int,
    grab_source: str,
) -> bool:
    """Hand one release to a download client and record it against the request.

    Shared by the targeted search and the RSS watch, so a feed grab lands in the
    database exactly as an auto-search grab does: same downloads row, same request
    event, same status transition. The two paths differ only in how the release was
    found, which is what grab_source records - 'auto', 'rss' or 'manual'. Keeping
    one implementation is what stops them drifting into two slightly different
    notions of having snatched something.

    The event stays 'auto_search_snatched' for both rather than gaining a feed
    variant: a timeline that renders one and not the other would silently show
    nothing for half the grabs.
    """
    download_url = release.get("downloadUrl") or ""
    if not download_url:
        return False

    from .downloads import NoClientConfigured, create_download, select_client

    protocol = release.get("protocol")
    try:
        client, client_name = select_client(settings, protocol)
    except NoClientConfigured as e:
        logger.warning("%s: %s for %s", grab_source, e, request_id)
        return False

    try:
        download_id = await client.add(download_url)
    except Exception as e:
        logger.warning("%s: download client error for %s: %s", grab_source, request_id, e)
        async with get_db() as db:
            await log_request_event(db, request_id, "auto_search_failed",
                                    {"reason": f"download client: {e}"}, book_id=book_id)
            await db.commit()
        return False

    now = _now()
    async with get_db() as db:
        await create_download(
            db, release=release, download_client=client_name,
            download_id=download_id, request_id=request_id, book_id=book_id,
            grab_source=grab_source, relevance_score=relevance,
        )
        await log_request_event(db, request_id, "auto_search_snatched", {
            "title": release.get("title"),
            "indexer": release.get("indexer"),
            "protocol": protocol,
            "size": release.get("size"),
            "seeders": release.get("seeders"),
            "format": _detect_format(release.get("title", "")),
            "grab_source": grab_source,
            "relevance": relevance,
        }, book_id=book_id)
        await set_request_status(db, request_id, "snatched", now, book_id=book_id)
        await db.commit()
    return True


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
    horizon = watch_horizon(auto_cfg)
    if release_date and release_date > horizon:
        logger.info(
            "auto_search: skipping %s — not due until %s, beyond the watch horizon %s",
            request_id, release_date, horizon,
        )
        return False

    # No attempt counter. A request is never given up on: if a targeted search
    # finds nothing, the RSS watch keeps looking at every new arrival for as long
    # as the request exists. search_count is still incremented below, as a record
    # of how many targeted searches this request has had — it is history now, not
    # a gate (ath-vdd).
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
    results = await _drop_failed_releases(results, request_id, book_id, row["type"])

    scored = [
        (score_release(r, row["title"], row["author"] or ""), r)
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
    ranked = _most_relevant_first(ranked, row["title"], row["author"] or "")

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
    best_score = score_release(best, row["title"], row["author"] or "")

    if not await grab_for_request(settings, request_id, book_id, best, best_score, "auto"):
        return False

    logger.info("auto_search: snatched %r for request %s", best.get("title"), request_id)
    return True


def _most_relevant_first(ranked: list[dict], title: str, author: str) -> list[dict]:
    """Re-order an already-ranked list so relevance leads and quality follows.

    rank_results answers "which of these is the better file" - format, seeders,
    size, age. It knows nothing about which book they are, and relevance used to
    be only a gate: everything above the threshold went into the quality stack
    and whatever came out on top was grabbed. So a release that is a different
    book could win on being bigger or better seeded than the right one.

    That is not hypothetical. Searching for 'The Bone Ships' with 'size, prefer
    larger' ranked above seeders - an ordering the settings UI offers - put The
    Bone Ship's Wake first at relevance 80, with an exact 100 match third in the
    same list, and the targeted search would have grabbed the sequel.

    Python's sort is stable, so sorting the ranked list by relevance keeps the
    quality order within each relevance level. The result is the best file among
    the most relevant releases, which is also exactly what the manual search list
    shows at the top - so what auto-search takes is the row a person would have
    clicked (ath-xta).
    """
    return sorted(ranked, key=lambda r: score_release(r, title, author), reverse=True)


# ── RSS watch (scheduled task + manual trigger) ────────────────────────────────

# Columns every eligible request needs for matching, in one place so the feed
# watcher and the single-request search cannot disagree about what a request is.
_WANTED_SQL = """
    SELECT r.id, r.type, r.book_id, b.title,
           (SELECT a.name FROM authors a
             JOIN book_authors ba ON ba.author_id = a.id
            WHERE ba.book_id = r.book_id
            ORDER BY ba.author_position LIMIT 1) as author
      FROM requests r JOIN books b ON b.id = r.book_id
     -- The parameter is the watch horizon (see watch_horizon), not today: a book
     -- is watched for a while before it is due, because that is when it is
     -- posted. An unknown release date never excludes a request.
     WHERE (b.release_date IS NULL OR b.release_date = '' OR b.release_date <= ?)
       AND """ + SEARCHABLE_REQUEST_SQL


async def _match_feed_to_request(
    settings: dict,
    row,
    items: list[dict],
    min_relevance: int,
) -> dict | None:
    """Grab the best feed item that is plainly this request's book, if any.

    Returns the release it snatched, or None. Scoring is the same score_release
    the targeted search uses - the indexer's structured author and title where it
    supplied them, the release name parsed where it did not - against a higher
    threshold, so a release the feed takes is one a targeted search would also
    have taken.

    Deliberately silent when nothing matches. The targeted search logs a
    request_event when it comes up empty, which is useful for a search a person
    asked for; doing that here would write one row per wanted request per poll —
    thousands a week saying "the feed did not contain this book", which is the
    normal case and would bury the events that mean something.
    """
    title, author = row["title"], row["author"] or ""
    # score_release reads the indexer's own author/booktitle when it supplied
    # them, and parses the release name when it did not (ath-j1f).
    scored = [(score_release(i, title, author), i) for i in items]
    relevant = [(score, i) for score, i in scored if score >= min_relevance]
    if not relevant:
        return None

    candidates = await _drop_failed_releases(
        [i for _, i in relevant], row["id"], row["book_id"], row["type"]
    )
    if not candidates:
        return None

    auto_cfg = settings.get("auto_search", {})
    general = settings.get("general", {})
    fmt_key = "allowed_audiobook_formats" if row["type"] == "audiobook" else "allowed_ebook_formats"
    ranked = rank_results(
        candidates,
        auto_cfg.get("ranking") or [],
        general.get(fmt_key) or [],
        int(auto_cfg.get("min_seeders", 1)),
    )
    ranked = _most_relevant_first(ranked, title, author)
    if not ranked:
        # Something matched the book and the hard filters threw it all out. Worth
        # an event, unlike the empty case: it is the actionable half of "nothing
        # happened", and it fires rarely enough not to flood the timeline.
        rejected = explain_rejections(
            candidates, general.get(fmt_key) or [], int(auto_cfg.get("min_seeders", 1))
        )
        logger.info("rss_watch: %s — %s", row["id"], rejected["summary"])
        async with get_db() as db:
            await log_request_event(
                db, row["id"], "auto_search_unusable",
                {"source": "rss", "relevant": len(candidates),
                 "reason": rejected["summary"],
                 "rejected_by": rejected["counts"],
                 "examples": rejected["examples"]},
                book_id=row["book_id"],
            )
            await db.commit()
        return None

    best = ranked[0]
    best_score = score_release(best, title, author)
    if not await grab_for_request(
        settings, row["id"], row["book_id"], best, best_score, "rss"
    ):
        return None

    logger.info(
        "rss_watch: snatched %r (relevance %d) for request %s from the feed",
        best.get("title"), best_score, row["id"],
    )
    return best


async def run_rss_watch():
    """Match every new arrival in the indexer feeds against every open request.

    This is the scheduled task formerly known as bulk auto-search, and it keeps
    the 'auto_search' task identity so an existing schedule, task_state row and UI
    label all still mean something. What it does underneath is the opposite: one
    feed call per book type replaces one targeted search per wanted title, which
    is both far cheaper and the only shape that can catch a release in the hours
    after it is posted.

    Called by the task loop and by POST /sync/auto-search.
    """
    settings = await get_settings()
    auto_cfg = settings.get("auto_search", {})
    prowlarr_cfg = settings.get("prowlarr", {})
    if not prowlarr_cfg.get("url") or not prowlarr_cfg.get("api_key"):
        await _set_task_done("Prowlarr is not configured")
        return

    horizon = watch_horizon(auto_cfg)
    async with get_db() as db:
        rows = await (await db.execute(_WANTED_SQL, (horizon,))).fetchall()

    if not rows:
        await _set_task_done("no requests waiting")
        return

    await _set_task_running(f"checking feeds against {len(rows)} request(s)...")

    # One feed per book type, not per request — the whole saving. Audiobook and
    # ebook categories are different, so a single call cannot serve both.
    feeds: dict[str, list[dict]] = {}
    failed_types: list[str] = []
    fetch_errors: list[str] = []
    partial: list[str] = []
    for book_type in sorted({r["type"] for r in rows}):
        try:
            feeds[book_type], indexer_failures = await prowlarr_feed_by_indexer(
                prowlarr_cfg, book_type
            )
            # Reached some indexers but not all: the poll is still useful, and
            # saying so is the difference between a quiet day and a blind spot.
            for f in indexer_failures:
                partial.append(f"{book_type} {f}")
        except Exception as e:
            # A timeout carries no message, so without the type this line read
            # "feed fetch failed for ebook: " and said nothing (ath-vdd).
            detail = str(e) or type(e).__name__
            logger.warning("rss_watch: feed fetch failed for %s: %s", book_type, detail)
            feeds[book_type] = []
            failed_types.append(book_type)
            # Prowlarr's own explanation beats ours when it has one, since the fix
            # is on its side of the line.
            if isinstance(e, ProwlarrIndexersUnavailable):
                fetch_errors.append(str(e))
            else:
                fetch_errors.append(f"{book_type} feed fetch failed: {detail}")

    if partial:
        logger.warning("rss_watch: incomplete feeds — %s", "; ".join(partial))

    items_seen = sum(len(v) for v in feeds.values())
    if not items_seen:
        # Distinguish "the feeds are empty" from "Prowlarr would not talk to us":
        # the first is a quiet day, the second needs fixing.
        if fetch_errors:
            await _set_task_done(fetch_errors[0])
        elif failed_types:
            await _set_task_done(f"feed fetch failed for {', '.join(failed_types)}")
        else:
            await _set_task_done("feeds returned no items")
        return

    min_relevance = int(auto_cfg.get("min_feed_relevance") or DEFAULT_MIN_FEED_RELEVANCE)

    snatched = 0
    errors = 0
    # One release satisfies one request. Two requests can legitimately score the
    # same feed item highly — the same title wanted by two library entries, or a
    # duplicate book row — and without this the poll would hand the identical
    # release to a download client twice in the same pass.
    taken: set = set()
    for row in rows:
        items = [i for i in (feeds.get(row["type"]) or []) if i.get("guid") not in taken]
        if not items:
            continue
        try:
            grabbed = await _match_feed_to_request(settings, row, items, min_relevance)
            if grabbed:
                snatched += 1
                taken.add(grabbed.get("guid"))
        except Exception as e:
            errors += 1
            logger.warning("rss_watch: failed for request %s: %s", row["id"], e)

    parts = [f"{items_seen} feed item(s) against {len(rows)} request(s)"]
    parts.append(f"{snatched} snatched" if snatched else "nothing matched")
    if failed_types:
        parts.append(f"feed fetch failed for {', '.join(failed_types)}")
    if partial:
        # Name the indexers, not just the count: a feed that is quietly missing
        # one indexer looks exactly like a quiet day from the outside.
        parts.append(f"incomplete feeds ({'; '.join(partial)})")
    if errors:
        parts.append(f"{errors} error(s)")
    result = ", ".join(parts)
    logger.info("rss_watch: %s", result)
    await _set_task_done(result)
