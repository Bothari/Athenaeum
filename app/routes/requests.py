import asyncio
import logging
import uuid
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from ..auth import require_admin, require_auth
from ..database import get_db
from ..services.notifications import notify
from ..services.request_events import log_request_event, set_request_status
from ..settings import get_settings

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── Shared helper ──────────────────────────────────────────────────────────────

async def _create_request(
    db, book_id: str, req_type: str, narrator: str = None,
    user_id: str = None, role: str = "admin", replace: bool = False,
) -> dict | None:
    """Create a request row, returning None (skipped) if a dedup rule blocks it.

    Dedup rules:
    - An active (non-failed, non-completed, non-rejected) request for same book + type already exists.
    - A book_formats row for same book + type + same narrator (case-insensitive) exists,
      unless replace=True (admin-only replacement flow that bypasses the in-library check).

    Requests from users with role='user' land as 'pending'; admins go straight to 'requested'.
    """
    if replace:
        # Block only if something is actively mid-download — can't safely replace that.
        downloading = await (
            await db.execute(
                """SELECT id FROM requests WHERE book_id=? AND type=?
                   AND status IN ('snatched','downloading','downloaded','merging')""",
                (book_id, req_type),
            )
        ).fetchone()
        if downloading:
            return None
        # Clear any stuck requests so we can create a fresh one.
        await db.execute(
            "DELETE FROM requests WHERE book_id=? AND type=? AND status NOT IN ('failed','completed','rejected','pending')",
            (book_id, req_type),
        )
    else:
        active = await (
            await db.execute(
                """SELECT id FROM requests
                   WHERE book_id = ? AND type = ? AND status NOT IN ('failed', 'completed', 'rejected')""",
                (book_id, req_type),
            )
        ).fetchone()
        if active:
            return None

        narrator_norm = narrator or ''
        in_lib = await (
            await db.execute(
                """SELECT id FROM book_formats
                   WHERE book_id = ? AND type = ? AND lower(narrator) = lower(?)""",
                (book_id, req_type, narrator_norm),
            )
        ).fetchone()
        if in_lib:
            return None

    req_id = str(uuid.uuid4())
    now = _now()
    status = "requested" if role == "admin" else "pending"
    stored_user_id = None if user_id == "anonymous" else user_id
    await db.execute(
        """INSERT INTO requests (id, book_id, type, status, narrator, requested_by_user_id, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (req_id, book_id, req_type, status, narrator, stored_user_id, now, now),
    )
    await log_request_event(db, req_id, "created", {"type": req_type, "status": status}, book_id=book_id)
    return {
        "id": req_id,
        "book_id": book_id,
        "type": req_type,
        "status": status,
        "narrator": narrator,
        "created_at": now,
        "updated_at": now,
    }


# ── Request detail helper ──────────────────────────────────────────────────────

async def _request_detail(db, req_id: str) -> dict:
    row = await (
        await db.execute(
            """SELECT r.*, b.title as book_title,
                      (SELECT a.name FROM authors a JOIN book_authors ba ON ba.author_id = a.id
                       WHERE ba.book_id = r.book_id ORDER BY ba.author_position LIMIT 1) as author,
                      u.username as requested_by_username
               FROM requests r JOIN books b ON b.id = r.book_id
               LEFT JOIN users u ON u.id = r.requested_by_user_id
               WHERE r.id = ?""",
            (req_id,),
        )
    ).fetchone()
    if not row:
        return None
    return {
        "id": row["id"],
        "book_id": row["book_id"],
        "book_title": row["book_title"],
        "author": row["author"],
        "type": row["type"],
        "status": row["status"],
        "narrator": row["narrator"],
        "isbn": row["isbn"],
        "asin": row["asin"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "last_searched_at": row["last_searched_at"],
        "search_count": row["search_count"],
        "requested_by_user_id": row["requested_by_user_id"],
        "requested_by_username": row["requested_by_username"],
    }


# ── Routes ─────────────────────────────────────────────────────────────────────

class CreateRequestBody(BaseModel):
    book_id: str
    type: str
    narrator: Optional[str] = None
    replace: bool = False


@router.post("/requests")
async def create_request(body: CreateRequestBody, auth: dict = Depends(require_auth)):
    if body.type not in ("audiobook", "ebook"):
        raise HTTPException(status_code=400, detail="type must be audiobook or ebook")
    # replace=True is admin-only: allows re-downloading a format already in library
    replace = body.replace and auth["role"] == "admin"
    async with get_db() as db:
        book = await (
            await db.execute("SELECT id FROM books WHERE id = ?", (body.book_id,))
        ).fetchone()
        if not book:
            raise HTTPException(status_code=404, detail="Book not found")
        req = await _create_request(
            db, body.book_id, body.type, body.narrator or '',
            user_id=auth["user_id"], role=auth["role"], replace=replace,
        )
        if req is None:
            return {"skipped": True}
        await db.commit()
        detail = await _request_detail(db, req["id"])
    if detail and detail.get("status") == "pending":
        asyncio.create_task(notify("pending", {
            "title": detail["book_title"],
            "author": detail["author"] or "",
            "type": detail["type"],
        }))
    if detail and detail.get("status") == "requested" and not replace:
        from ..services.auto_search import auto_search_request
        from ..settings import get_settings as _gs
        _s = await _gs()
        if _s.get("auto_search", {}).get("search_on_request", False):
            asyncio.create_task(auto_search_request(detail["id"]))
    return detail


@router.get("/requests")
async def list_requests(
    status: str = Query(default=""),
    type: str = Query(default=""),
    book_id: str = Query(default=""),
    q: str = Query(default=""),
    sort: str = Query(default="created_at"),
    dir: str = Query(default="desc"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    auth: dict = Depends(require_auth),
):
    valid_sorts = {"created_at", "status", "book_title", "type"}
    if sort not in valid_sorts:
        sort = "created_at"
    if dir not in ("asc", "desc"):
        dir = "desc"

    sort_expr = {
        "created_at": "r.created_at",
        "status": "r.status",
        "book_title": "lower(b.title)",
        "type": "r.type",
    }[sort]

    conditions: list = []
    bind: list = []

    # Non-admins only see their own requests
    if auth["role"] != "admin" and auth["user_id"] != "anonymous":
        conditions.append("r.requested_by_user_id = ?")
        bind.append(auth["user_id"])

    if status:
        conditions.append("r.status = ?")
        bind.append(status)
    else:
        # in_library marks a book already present in the library, not a queue entry,
        # so it is hidden by default — but an explicit ?status=in_library must still
        # be able to select it, hence the exclusion only applies when no status is
        # given. This must never REPLACE conditions: doing so dropped the non-admin
        # ownership filter above while leaving its binding in `bind`, which both
        # crashed the query (1 placeholder, 2 bindings) and, had the counts lined
        # up, would have shown a non-admin everyone else's requests.
        conditions.append("r.status != 'in_library'")
    if type:
        conditions.append("r.type = ?")
        bind.append(type)
    if book_id:
        conditions.append("r.book_id = ?")
        bind.append(book_id)
    if q:
        import unicodedata
        qf = unicodedata.normalize("NFD", q.lower()).encode("ascii", "ignore").decode("ascii")
        like = f"%{qf}%"
        conditions.append(
            "(fold(b.title) LIKE ? OR EXISTS ("
            "SELECT 1 FROM authors a JOIN book_authors ba ON ba.author_id = a.id "
            "WHERE ba.book_id = r.book_id AND fold(a.name) LIKE ?))"
        )
        bind.extend([like, like])

    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""

    base_sql = (
        "FROM requests r JOIN books b ON b.id = r.book_id "
        "LEFT JOIN book_authors ba2 ON ba2.book_id = r.book_id AND ba2.author_position = 1 "
        "LEFT JOIN authors a2 ON a2.id = ba2.author_id "
        f"{where}"
    )

    async with get_db() as db:
        count_row = await (
            await db.execute(f"SELECT COUNT(*) {base_sql}", bind)
        ).fetchone()
        rows = await (
            await db.execute(
                f"""SELECT r.*, b.title as book_title, b.release_date as release_date, b.release_date_fetched as release_date_fetched, a2.name as author
                    {base_sql}
                    ORDER BY {sort_expr} {dir}
                    LIMIT ? OFFSET ?""",
                bind + [limit, offset],
            )
        ).fetchall()

    items = [
        {
            "id": r["id"],
            "book_id": r["book_id"],
            "book_title": r["book_title"],
            "author": r["author"],
            "type": r["type"],
            "status": r["status"],
            "narrator": r["narrator"],
            "release_date": r["release_date"],
            "release_date_fetched": bool(r["release_date_fetched"]),
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
            "requested_by_user_id": r["requested_by_user_id"],
        }
        for r in rows
    ]
    return {"items": items, "total": count_row[0], "limit": limit, "offset": offset}


@router.get("/requests/pending")
async def list_pending(auth: dict = Depends(require_admin)):
    async with get_db() as db:
        rows = await (
            await db.execute(
                """SELECT r.id, r.type, r.narrator, r.created_at,
                          b.title as book_title, b.id as book_id,
                          u.username as requested_by,
                          (SELECT a.name FROM authors a JOIN book_authors ba ON ba.author_id = a.id
                           WHERE ba.book_id = r.book_id ORDER BY ba.author_position LIMIT 1) as author
                   FROM requests r
                   JOIN books b ON b.id = r.book_id
                   LEFT JOIN users u ON u.id = r.requested_by_user_id
                   WHERE r.status = 'pending'
                   ORDER BY r.created_at ASC"""
            )
        ).fetchall()

    groups: dict = {}
    for row in rows:
        bid = row["book_id"]
        if bid not in groups:
            groups[bid] = {
                "book_id": bid,
                "book_title": row["book_title"],
                "author": row["author"],
                "requests": [],
            }
        groups[bid]["requests"].append({
            "id": row["id"],
            "type": row["type"],
            "narrator": row["narrator"],
            "requested_by": row["requested_by"],
            "created_at": row["created_at"],
        })
    return {"groups": list(groups.values())}


@router.get("/requests/{request_id}")
async def get_request(request_id: str):
    async with get_db() as db:
        detail = await _request_detail(db, request_id)
    if not detail:
        raise HTTPException(status_code=404, detail="Request not found")
    return detail


@router.delete("/requests/{request_id}")
async def delete_request(request_id: str, auth: dict = Depends(require_auth)):
    async with get_db() as db:
        row = await (
            await db.execute("SELECT id, book_id, requested_by_user_id FROM requests WHERE id = ?", (request_id,))
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Request not found")
        if auth["role"] != "admin" and auth["user_id"] != "anonymous":
            if row["requested_by_user_id"] != auth["user_id"]:
                raise HTTPException(status_code=403, detail="Cannot cancel another user's request")
        book_id = row["book_id"]
        await log_request_event(db, request_id, "cancelled", {}, book_id=book_id)
        await db.execute("DELETE FROM requests WHERE id = ?", (request_id,))
        # If the book has no formats and no remaining requests it only exists due to this
        # request — remove it from book_series so it reappears correctly in missing sections
        remaining = await (
            await db.execute("SELECT COUNT(*) FROM requests WHERE book_id = ?", (book_id,))
        ).fetchone()
        has_formats = await (
            await db.execute("SELECT 1 FROM book_formats WHERE book_id = ? LIMIT 1", (book_id,))
        ).fetchone()
        if remaining[0] == 0 and not has_formats:
            await db.execute("DELETE FROM book_series WHERE book_id = ?", (book_id,))
        await db.commit()
    return {"ok": True}


@router.post("/requests/retry-failed")
async def retry_failed_requests(auth: dict = Depends(require_admin)):
    """Scan the ABS library, then re-run ORGANIZE for every failed request.

    This is the right tool when the file arrived and filing it failed. It is the
    wrong one when the download itself failed, because there is nothing on disk to
    organize — it then logs "no download_path" and leaves the request failed,
    which reads as the retry being broken. POST /requests/retry-search is the
    counterpart for that case (ath-b9k.5).
    """
    import asyncio as _asyncio
    from ..services.organizer import auto_organize

    settings = await get_settings()
    abs_settings = settings.get("audiobookshelf", {})

    async with get_db() as db:
        rows = await (
            await db.execute("SELECT id FROM requests WHERE status = 'failed'")
        ).fetchall()

    if not rows:
        return {"ok": True, "count": 0}

    if abs_settings.get("url"):
        from ..services.audiobookshelf import AudiobookshelfService
        abs_svc = AudiobookshelfService(abs_settings)
        library_ids = abs_settings.get("library_id") or []
        if isinstance(library_ids, str):
            library_ids = [lid.strip() for lid in library_ids.split(",") if lid.strip()]
        for lib_id in library_ids:
            try:
                await abs_svc.scan_library(lib_id)
            except Exception as e:
                logger.warning("retry-failed: ABS scan_library(%s) failed: %s", lib_id, e)

    now = _now()
    count = 0
    for row in rows:
        req_id = row["id"]
        async with get_db() as db:
            await set_request_status(db, req_id, "snatched", now)
            await db.commit()
        _asyncio.create_task(auto_organize(req_id))
        count += 1

    return {"ok": True, "count": count}


class ManualRequestBody(BaseModel):
    title: str
    author: str
    type: str


@router.post("/requests/manual")
async def create_manual_request(body: ManualRequestBody, auth: dict = Depends(require_admin)):
    if body.type not in ("audiobook", "ebook"):
        raise HTTPException(status_code=400, detail="type must be audiobook or ebook")
    title = body.title.strip()
    author_name = body.author.strip()
    if not title or not author_name:
        raise HTTPException(status_code=400, detail="title and author are required")

    now = _now()
    async with get_db() as db:
        author_row = await (
            await db.execute("SELECT id FROM authors WHERE lower(name) = lower(?)", (author_name,))
        ).fetchone()
        if author_row:
            author_id = author_row["id"]
        else:
            author_id = str(uuid.uuid4())
            await db.execute(
                "INSERT INTO authors (id, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
                (author_id, author_name, now, now),
            )

        book_id = str(uuid.uuid4())
        await db.execute(
            "INSERT INTO books (id, title, metadata_source, created_at, updated_at) VALUES (?, ?, 'manual', ?, ?)",
            (book_id, title, now, now),
        )
        await db.execute(
            "INSERT OR IGNORE INTO book_authors (id, book_id, author_id, author_position, created_at) VALUES (?, ?, ?, 1, ?)",
            (str(uuid.uuid4()), book_id, author_id, now),
        )

        req = await _create_request(db, book_id, body.type, user_id=auth["user_id"], role=auth["role"])
        if req is None:
            raise HTTPException(status_code=409, detail="Request already exists")

        await db.commit()
        detail = await _request_detail(db, req["id"])

    if detail and detail.get("status") == "requested":
        from ..services.auto_search import auto_search_request
        from ..settings import get_settings as _gs
        _s = await _gs()
        if _s.get("auto_search", {}).get("search_on_request", False):
            asyncio.create_task(auto_search_request(detail["id"]))
    return {"book_id": book_id, "request": detail}


@router.post("/requests/sync-library")
async def sync_library_requests():
    """Check ABS for active requests and fulfil any found there."""
    settings = await get_settings()
    abs_settings = settings.get("audiobookshelf", {})
    if not abs_settings.get("url"):
        return {"ok": True, "updated": 0}

    from ..services.audiobookshelf import AudiobookshelfService
    abs_svc = AudiobookshelfService(abs_settings)

    async with get_db() as db:
        rows = await (
            await db.execute(
                """SELECT r.id, r.book_id, r.type, r.narrator, b.title,
                          (SELECT a.name FROM authors a JOIN book_authors ba ON ba.author_id = a.id
                           WHERE ba.book_id = r.book_id ORDER BY ba.author_position LIMIT 1) as author
                   FROM requests r JOIN books b ON b.id = r.book_id
                   WHERE r.status NOT IN ('completed', 'failed')"""
            )
        ).fetchall()

    updated = 0
    for row in rows:
        try:
            matches = await abs_svc.check_library(row["title"], row["author"] or "")
        except Exception:
            continue
        for item in matches:
            for fmt in item.get("formats", []):
                if fmt.get("type") == row["type"]:
                    now = _now()
                    async with get_db() as db:
                        await db.execute(
                            """INSERT OR IGNORE INTO book_formats
                                   (id, book_id, type, narrator, abs_id, abs_url, fulfilled_by_request_id, created_at, updated_at)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                            (str(uuid.uuid4()), row["book_id"], row["type"],
                             fmt.get("narrator") or row["narrator"] or '',
                             item.get("abs_id"), item.get("abs_url"),
                             row["id"], now, now),
                        )
                        await db.execute(
                            "UPDATE requests SET status='completed', updated_at=? WHERE id=?",
                            (now, row["id"]),
                        )
                        await db.commit()
                    updated += 1
                    break
            else:
                continue
            break

    return {"ok": True, "updated": updated}


@router.get("/requests/{request_id}/downloads")
async def get_request_downloads(request_id: str):
    async with get_db() as db:
        rows = await (
            await db.execute(
                "SELECT * FROM downloads WHERE request_id = ? ORDER BY grabbed_at DESC",
                (request_id,),
            )
        ).fetchall()
    return [
        {
            "id": r["id"],
            "request_id": r["request_id"],
            "title": r["title"],
            "indexer": r["indexer"],
            "protocol": r["protocol"],
            "size": r["size"],
            "status": r["status"],
            "download_path": r["download_path"],
            "grabbed_at": r["grabbed_at"],
        }
        for r in rows
    ]


@router.post("/requests/retry-search")
async def retry_failed_searches(auth: dict = Depends(require_admin)):
    """Search again for requests whose DOWNLOAD failed, and grab if something fits.

    Distinct from retry-failed, which re-organizes. A request is only eligible
    here when its most recent download failed: if the file landed and organizing
    broke, the request is also 'failed' but searching again would fetch something
    already on disk.

    auto_search_request skips any release whose guid already failed for this
    request, so this cannot simply re-snatch the broken one.
    """
    import asyncio as _asyncio

    from ..services.auto_search import auto_search_request

    async with get_db() as db:
        rows = await (
            await db.execute(
                """SELECT r.id FROM requests r
                    WHERE r.status = 'failed'
                      AND (SELECT d.status FROM downloads d
                            WHERE d.request_id = r.id
                            ORDER BY d.grabbed_at DESC LIMIT 1) = 'failed'"""
            )
        ).fetchall()

    ids = [r["id"] for r in rows]
    for rid in ids:
        _asyncio.create_task(auto_search_request(rid))
    logger.info("retry-search: re-searching %d request(s) whose download failed", len(ids))
    return {"ok": True, "count": len(ids)}


@router.post("/requests/{request_id}/search-indexers")
async def search_indexers(request_id: str):
    """Search Prowlarr for releases matching this request."""
    async with get_db() as db:
        row = await (
            await db.execute(
                """SELECT r.type, r.narrator, b.title,
                          (SELECT a.name FROM authors a JOIN book_authors ba ON ba.author_id = a.id
                           WHERE ba.book_id = r.book_id ORDER BY ba.author_position LIMIT 1) as author
                   FROM requests r JOIN books b ON b.id = r.book_id
                   WHERE r.id = ?""",
                (request_id,),
            )
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Request not found")

    return await _search_releases(
        row["type"], row["title"], row["author"] or "", request_id=request_id
    )


@router.post("/books/{book_id}/search-indexers")
async def search_indexers_for_book(
    book_id: str,
    type: str = Query(..., pattern="^(audiobook|ebook)$"),
    auth: dict = Depends(require_admin),
):
    """Search Prowlarr for a book, without creating a request for it.

    Looking at what is available is not the same act as asking for it. The book
    detail page had no way to express that: searching went through
    /requests/{id}/search-indexers, so to search a format you already held the UI
    created a replacement request first and searched against that. A button
    labelled "Search Prowlarr" therefore enlisted the book in automated
    downloading, and auto-search would grab something unattended on its next run.
    Observed on Good Omens, 2026-10-29.

    The request is now created at grab time, by the endpoint that actually takes a
    release.
    """
    async with get_db() as db:
        row = await (
            await db.execute(
                """SELECT b.title,
                          (SELECT a.name FROM authors a JOIN book_authors ba ON ba.author_id = a.id
                           WHERE ba.book_id = b.id ORDER BY ba.author_position LIMIT 1) as author
                   FROM books b WHERE b.id = ?""",
                (book_id,),
            )
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Book not found")

    return await _search_releases(type, row["title"], row["author"] or "")


async def _search_releases(
    book_type: str, title: str, author: str, request_id: str | None = None
) -> dict:
    """Shared body of both search endpoints.

    request_id only decides whether the search is recorded against a request; it
    never affects what is searched for or how results are judged, so the two
    endpoints cannot return different verdicts for the same book.
    """
    settings = await get_settings()
    prowlarr_settings = settings.get("prowlarr", {})
    if not prowlarr_settings.get("url") or not prowlarr_settings.get("api_key"):
        return {"results": [], "error": "Prowlarr not configured"}

    from ..services.download_clients import prowlarr_search, build_prowlarr_query, score_release
    from ..services.auto_search import DEFAULT_MIN_RELEVANCE, rank_results, rejection_reason

    query = build_prowlarr_query(title, author)
    general = settings.get("general", {})
    fmt_key = "allowed_audiobook_formats" if book_type == "audiobook" else "allowed_ebook_formats"
    allowed_formats = general.get(fmt_key) or []
    auto_cfg = settings.get("auto_search", {})
    ranking = auto_cfg.get("ranking") or []
    min_seeders = int(auto_cfg.get("min_seeders", 1))
    min_relevance = int(auto_cfg.get("min_relevance") or DEFAULT_MIN_RELEVANCE)

    try:
        raw_results = await prowlarr_search(
            prowlarr_settings, query,
            book_type=book_type,
            title=title, author=author,
            allowed_formats=allowed_formats,
        )
    except Exception as e:
        logger.warning("Prowlarr search failed: %s", e)
        return {"results": [], "error": str(e)}

    # Ranking for sort order only. The comment here used to claim there were no hard
    # filters, but rank_results applies them unless told otherwise, so a release in a
    # format you do not allow was being dropped silently — the one case where the
    # list was not showing you your options. Everything is listed now, annotated
    # with why auto-search would refuse it (ath-b9k.3).
    ranked = rank_results(
        raw_results, ranking, allowed_formats,
        min_seeders=0, filter_series_packs=False, apply_filters=False,
    )

    # Relevance decides the order the user reads; the ranking stack decides quality
    # order within one relevance band. Sorting the already-ranked list is stable, so
    # both apply. Without this the stack alone led — and "size prefer larger" put a
    # series omnibus above the exact match, so asking for "Pines" listed the Wayward
    # Pines 1-3 pack first. That is the same fault auto-search had, where it was
    # worse because nothing was shown at all.
    # score_release, not _score_result: the docstring above promises this
    # endpoint and auto-search cannot return different verdicts for the same
    # book, so both must judge a result the same way - including reading an
    # indexer's structured author and title when it supplied them (ath-j1f).
    scored = [
        (score_release(r, title, author), r)
        for r in ranked
    ]
    scored.sort(key=lambda pair: pair[0], reverse=True)

    # Every release is listed, including ones auto-search would never take, because
    # the user picking by hand is entitled to override the filters. But they need to
    # know WHICH ones those are and why — otherwise the obvious question ("this looks
    # fine, why didn't it get grabbed?") has no answer on screen. rejection_reason is
    # the same function auto-search filters with, so the explanation cannot drift
    # from the behaviour (ath-b9k.3).
    results = []
    for score, r in scored:
        why = rejection_reason(r, allowed_formats, min_seeders)
        results.append({
            "protocol": r.get("protocol"),
            "title": r.get("title"),
            "indexer": r.get("indexer"),
            "size": r.get("size"),
            "guid": r.get("guid"),
            "download_url": r.get("downloadUrl"),
            "info_url": r.get("infoUrl"),
            "seeders": r.get("seeders"),
            "leechers": r.get("leechers"),
            "age": r.get("age"),
            # What the indexer itself says this is, where it said anything. Shown
            # beside the release name because it is the authoritative answer to
            # "which book is this?", and because it explains the relevance number:
            # a release scored on these did not have to be parsed (ath-j1f).
            "book_title": r.get("book_title") or None,
            "book_author": r.get("book_author") or None,
            "score": score,
            "rejected_because": why,
            # Two separate gates, and conflating them is what made the old 60/40
            # colouring misleading: a release can score 95 and still be unusable.
            "would_auto_grab": why is None and score >= min_relevance,
        })

    if request_id:
        async with get_db() as db:
            await log_request_event(db, request_id, "searched",
                                    {"query": query, "results": len(results)})
            await db.commit()
    return {
        "results": results,
        # So the UI stops hardcoding the thresholds it colours by.
        "min_relevance": min_relevance,
        "min_seeders": min_seeders,
        "allowed_formats": allowed_formats,
    }


@router.post("/requests/search-all")
async def search_all_requests():
    """Search Prowlarr for all requested items concurrently. Skips unreleased books."""
    import asyncio
    from datetime import date

    settings = await get_settings()
    prowlarr_settings = settings.get("prowlarr", {})
    if not prowlarr_settings.get("url") or not prowlarr_settings.get("api_key"):
        return {"results": [], "error": "Prowlarr not configured"}

    from ..services.download_clients import prowlarr_search, build_prowlarr_query

    today = date.today().isoformat()
    general = settings.get("general", {})

    async with get_db() as db:
        rows = await (
            await db.execute(
                """SELECT r.id, r.type, r.narrator, b.title, b.release_date, b.release_date_fetched,
                          b.metadata_source,
                          (SELECT a.name FROM authors a JOIN book_authors ba ON ba.author_id = a.id
                           WHERE ba.book_id = r.book_id ORDER BY ba.author_position LIMIT 1) as author
                   FROM requests r JOIN books b ON b.id = r.book_id
                   WHERE r.status = 'requested'"""
            )
        ).fetchall()

    skipped_unreleased = 0
    to_search = []
    for row in rows:
        rd = row["release_date"] or ""
        if rd and rd >= today:
            skipped_unreleased += 1
            continue
        if not rd and row["release_date_fetched"] and row["metadata_source"] != "manual":
            skipped_unreleased += 1
            continue
        to_search.append(row)

    async def _search_one(row):
        query = build_prowlarr_query(row["title"], row["author"] or "")
        fmt_key = "allowed_audiobook_formats" if row["type"] == "audiobook" else "allowed_ebook_formats"
        allowed_formats = general.get(fmt_key) or []
        try:
            raw = await prowlarr_search(
                prowlarr_settings, query,
                book_type=row["type"],
                title=row["title"], author=row["author"] or "",
                allowed_formats=allowed_formats,
            )
        except Exception as e:
            return {"request_id": row["id"], "book_title": row["title"],
                    "author": row["author"], "type": row["type"],
                    "top_result": None, "error": str(e)}
        top = None
        if raw:
            r = raw[0]
            top = {
                "protocol": r.get("protocol"),
                "title": r.get("title"),
                "indexer": r.get("indexer"),
                "size": r.get("size"),
                "guid": r.get("guid"),
                "download_url": r.get("downloadUrl"),
                "info_url": r.get("infoUrl"),
                "seeders": r.get("seeders"),
                "age": r.get("age"),
                "book_title": r.get("book_title") or None,
                "book_author": r.get("book_author") or None,
            }
        return {"request_id": row["id"], "book_title": row["title"],
                "author": row["author"] or "", "type": row["type"],
                "narrator": row["narrator"] or "",
                "top_result": top, "error": None}

    sem = asyncio.Semaphore(5)
    async def _search_limited(row):
        async with sem:
            return await _search_one(row)

    results = await asyncio.gather(*[_search_limited(r) for r in to_search])
    return {"results": list(results), "skipped_unreleased": skipped_unreleased}


class DownloadBody(BaseModel):
    download_url: str
    protocol: str
    indexer: Optional[str] = None
    guid: Optional[str] = None
    title: Optional[str] = None
    info_url: Optional[str] = None
    size: Optional[int] = None


@router.post("/requests/{request_id}/download")
async def trigger_download(request_id: str, body: DownloadBody):
    """Send a release to the appropriate download client and record it."""
    async with get_db() as db:
        row = await (
            await db.execute("SELECT id, status FROM requests WHERE id = ?", (request_id,))
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Request not found")

    settings = await get_settings()

    from ..services.downloads import NoClientConfigured, create_download, select_client

    try:
        client, client_name = select_client(settings, body.protocol)
    except NoClientConfigured as e:
        raise HTTPException(status_code=400, detail=str(e))

    try:
        download_id = await client.add(body.download_url)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Download client error: {e}")

    now = _now()
    async with get_db() as db:
        dl_id = await create_download(
            db, release=body.model_dump(), download_client=client_name,
            download_id=download_id, request_id=request_id,
            grab_source="manual",
        )
        await log_request_event(db, request_id, "grabbed", {
            "title": body.title, "indexer": body.indexer,
            "protocol": body.protocol, "size": body.size, "info_url": body.info_url,
        })
        await set_request_status(db, request_id, "snatched", now)
        await db.commit()

    return {"ok": True, "download_id": dl_id}


class OrganizeBody(BaseModel):
    path: Optional[str] = None


@router.post("/requests/{request_id}/organize")
async def organize_request(request_id: str, body: OrganizeBody = OrganizeBody()):
    """Manually trigger organize pipeline for a request."""
    async with get_db() as db:
        row = await (
            await db.execute("SELECT id, status FROM requests WHERE id = ?", (request_id,))
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Request not found")

        # If a path override is provided, update the most recent downloads record
        if body.path:
            dl_row = await (
                await db.execute(
                    "SELECT id FROM downloads WHERE request_id = ? ORDER BY grabbed_at DESC LIMIT 1",
                    (request_id,),
                )
            ).fetchone()
            if dl_row:
                await db.execute(
                    "UPDATE downloads SET download_path=? WHERE id=?",
                    (body.path, dl_row["id"]),
                )
                await db.commit()

    import asyncio as _asyncio
    from ..services.organizer import auto_organize
    _asyncio.create_task(auto_organize(request_id))
    return {"ok": True}


class ApproveBookBody(BaseModel):
    types: list[str]


@router.post("/requests/book/{book_id}/approve")
async def approve_book_requests(book_id: str, body: ApproveBookBody, auth: dict = Depends(require_admin)):
    if not body.types:
        raise HTTPException(400, "No types provided")
    for t in body.types:
        if t not in ("audiobook", "ebook"):
            raise HTTPException(400, f"Invalid type: {t}")
    now = _now()
    async with get_db() as db:
        rows = await (
            await db.execute(
                "SELECT id, type FROM requests WHERE book_id = ? AND status = 'pending'",
                (book_id,),
            )
        ).fetchall()
        pending = {r["type"]: r["id"] for r in rows}

        for t in body.types:
            if t in pending:
                await set_request_status(db, pending[t], "requested", now, book_id=book_id)
            else:
                existing = await (
                    await db.execute(
                        """SELECT id FROM requests WHERE book_id=? AND type=?
                           AND status NOT IN ('failed','completed','rejected')""",
                        (book_id, t),
                    )
                ).fetchone()
                if not existing:
                    new_req_id = str(uuid.uuid4())
                    await db.execute(
                        """INSERT INTO requests
                               (id, book_id, type, status, narrator, requested_by_user_id, created_at, updated_at)
                           VALUES (?, ?, ?, 'requested', '', ?, ?, ?)""",
                        (new_req_id, book_id, t, auth["user_id"], now, now),
                    )
                    await log_request_event(db, new_req_id, "created", {"type": t, "status": "requested"}, book_id=book_id)

        for t, req_id in pending.items():
            if t not in body.types:
                await set_request_status(db, req_id, "rejected", now, book_id=book_id)
        await db.commit()
    return {"ok": True}


@router.post("/requests/book/{book_id}/reject")
async def reject_book_requests(book_id: str, auth: dict = Depends(require_admin)):
    now = _now()
    async with get_db() as db:
        pending = await (
            await db.execute(
                "SELECT id FROM requests WHERE book_id=? AND status='pending'",
                (book_id,),
            )
        ).fetchall()
        for r in pending:
            await set_request_status(db, r["id"], "rejected", now, book_id=book_id)
        await db.commit()
    return {"ok": True}


@router.post("/requests/{request_id}/approve")
async def approve_request(request_id: str, auth: dict = Depends(require_admin)):
    async with get_db() as db:
        row = await (
            await db.execute("SELECT id, status FROM requests WHERE id = ?", (request_id,))
        ).fetchone()
        if not row:
            raise HTTPException(404, "Request not found")
        if row["status"] != "pending":
            raise HTTPException(400, "Request is not pending")
        now = _now()
        await set_request_status(db, request_id, "requested", now)
        await db.commit()
    from ..services.auto_search import auto_search_request
    from ..settings import get_settings as _gs
    _s = await _gs()
    if _s.get("auto_search", {}).get("search_on_request", False):
        asyncio.create_task(auto_search_request(request_id))
    return {"ok": True, "status": "requested"}


@router.post("/requests/{request_id}/reject")
async def reject_request(request_id: str, auth: dict = Depends(require_admin)):
    async with get_db() as db:
        row = await (
            await db.execute("SELECT id, status FROM requests WHERE id = ?", (request_id,))
        ).fetchone()
        if not row:
            raise HTTPException(404, "Request not found")
        if row["status"] != "pending":
            raise HTTPException(400, "Request is not pending")
        now = _now()
        await set_request_status(db, request_id, "rejected", now)
        await db.commit()
    return {"ok": True, "status": "rejected"}
