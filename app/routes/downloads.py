"""Download endpoints: the live active list, and the durable history."""
import asyncio
import logging

from fastapi import APIRouter, Depends, Query

from ..auth import require_auth
from ..database import get_db
from ..settings import get_settings

router = APIRouter(prefix="/api")
logger = logging.getLogger(__name__)


@router.get("/downloads")
async def list_downloads():
    """Return active downloads (snatched/downloading) with live progress."""
    async with get_db() as db:
        rows = await (
            await db.execute(
                """SELECT d.id, d.request_id, d.title, d.indexer, d.protocol,
                          d.size, d.status, d.download_client, d.download_id,
                          d.download_path, d.grabbed_at,
                          r.type, r.narrator, r.status as req_status,
                          b.title as book_title,
                          (SELECT a.name FROM authors a JOIN book_authors ba ON ba.author_id = a.id
                           WHERE ba.book_id = r.book_id ORDER BY ba.author_position LIMIT 1) as author
                   FROM downloads d
                   JOIN requests r ON r.id = d.request_id
                   JOIN books b ON b.id = r.book_id
                   WHERE r.status IN ('snatched', 'downloading')
                   ORDER BY d.grabbed_at DESC"""
            )
        ).fetchall()

    if not rows:
        return {"items": [], "client_unreachable": False}

    settings = await get_settings()

    from ..services.download_clients import get_client_for_download

    # Cache clients by client_ref so we don't re-instantiate per row
    _client_cache: dict = {}

    client_unreachable = False
    items = []

    async def _live_progress(row) -> dict:
        nonlocal client_unreachable
        base = {
            "id": row["id"],
            "request_id": row["request_id"],
            "book_title": row["book_title"],
            "author": row["author"],
            "type": row["type"],
            "narrator": row["narrator"],
            "protocol": row["protocol"],
            "indexer": row["indexer"],
            "release_title": row["title"],
            "size": row["size"],
            "status": row["req_status"],
            "grabbed_at": row["grabbed_at"],
            "progress": None,
            "eta": None,
            "speed": None,
        }
        if not row["download_id"]:
            return base
        try:
            client_ref = row["download_client"]
            if client_ref not in _client_cache:
                client, _ = get_client_for_download(settings, client_ref)
                _client_cache[client_ref] = client
            client = _client_cache.get(client_ref)
            if not client:
                return base
            info = await asyncio.wait_for(client.check(row["download_id"]), timeout=5.0)
            base.update({
                "progress": round(info.get("progress", 0) * 100, 1),
                "eta": info.get("eta"),
                "speed": info.get("speed"),
            })
        except Exception as e:
            logger.warning("live progress fetch failed: %s", e)
            client_unreachable = True
        return base

    tasks = [_live_progress(row) for row in rows]
    items = await asyncio.gather(*tasks)

    return {"items": list(items), "client_unreachable": client_unreachable}


# ── History ────────────────────────────────────────────────────────────────────
#
# GET /downloads is deliberately active-only, so once a download finished there
# was nowhere to see what had been grabbed. Worse, the row itself used to be
# destroyed when its request was deleted. The table carries no foreign keys now
# (migration 18) precisely so the record outlives the request and the book, which
# means a row here may legitimately reference a request or book that no longer
# exists — the joins below are LEFT JOINs for that reason, and a row with no
# surviving book still reports everything known about the release itself.


@router.get("/downloads/history")
async def download_history(
    book_id: str = Query(default=""),
    status: str = Query(default=""),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    auth: dict = Depends(require_auth),
):
    """Every download ever recorded, newest first.

    This is the answer to "a release I grabbed has vanished from the tracker, what
    was it?" — the release title, indexer, guid and info_url are kept even when
    the request and the book are long gone.
    """
    where, params = [], []
    if book_id:
        where.append("d.book_id = ?")
        params.append(book_id)
    if status:
        where.append("d.status = ?")
        params.append(status)
    clause = ("WHERE " + " AND ".join(where)) if where else ""

    async with get_db() as db:
        total_row = await (
            await db.execute(f"SELECT COUNT(*) FROM downloads d {clause}", params)
        ).fetchone()

        rows = await (
            await db.execute(
                f"""SELECT d.id, d.kind, d.request_id, d.book_id, d.series_id,
                           d.type, d.title, d.indexer, d.guid, d.info_url,
                           d.protocol, d.size, d.download_client, d.download_id,
                           d.download_path, d.status, d.grab_source,
                           d.relevance_score, d.failure_reason,
                           d.grabbed_at, d.updated_at,
                           b.title AS book_title,
                           s.name  AS series_name,
                           r.id IS NOT NULL AS request_exists
                      FROM downloads d
                      LEFT JOIN books b    ON b.id = d.book_id
                      LEFT JOIN series s   ON s.id = d.series_id
                      LEFT JOIN requests r ON r.id = d.request_id
                      {clause}
                     ORDER BY d.grabbed_at DESC
                     LIMIT ? OFFSET ?""",
                params + [limit, offset],
            )
        ).fetchall()

    return {
        "total": total_row[0],
        "limit": limit,
        "offset": offset,
        "items": [
            {
                **{k: row[k] for k in row.keys() if k != "request_exists"},
                # The request is gone but the history is not; that is the point of
                # the table having no foreign keys.
                "request_exists": bool(row["request_exists"]),
            }
            for row in rows
        ],
    }
