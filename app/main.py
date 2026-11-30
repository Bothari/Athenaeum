import asyncio
import logging
from datetime import datetime
from pathlib import Path

from croniter import croniter
from fastapi import Depends, FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .auth import ensure_session_secret, require_admin, require_auth
from .database import get_db, init_db
from .routes.abs_proxy import router as abs_proxy_router
from .routes.auth import router as auth_router
from .routes.books import router as books_router
from .routes.downloads import router as downloads_router
from .routes.requests import router as requests_router
from .routes.settings import router as settings_router
from .routes.sync import router as sync_router
from .services.library_sync import sync_library, cache_refresh
from .settings import get_settings

logger = logging.getLogger(__name__)

app = FastAPI(title="Athenaeum")

# Auth router is exempt — no require_auth dependency
app.include_router(auth_router)

# Admin-only routers
app.include_router(settings_router, dependencies=[Depends(require_admin)])
app.include_router(sync_router, dependencies=[Depends(require_admin)])

# User-accessible routers (require auth, role checked per-endpoint where needed)
app.include_router(books_router, dependencies=[Depends(require_auth)])
app.include_router(requests_router, dependencies=[Depends(require_auth)])
app.include_router(downloads_router, dependencies=[Depends(require_auth)])
app.include_router(abs_proxy_router, dependencies=[Depends(require_auth)])
# The SPA's assets are referenced from the web root as /_app/..., so they need their
# own mount — without it the catch-all below answers every JS and CSS request with
# index.html and the app never boots. There is no /static mount any more: it existed
# for v1's app.js and style.css, and nothing in v2 refers to it. check_dir=False
# because static/ is populated by the frontend build stage, so it is empty in a bare
# checkout and when running the backend tests.
app.mount("/_app", StaticFiles(directory="static/_app", check_dir=False), name="spa_assets")


async def _wait_until_next(cron_expr: str):
    """Sleep until the next scheduled time for a cron expression."""
    now = datetime.now()
    next_run = croniter(cron_expr, now).get_next(datetime)
    await asyncio.sleep((next_run - now).total_seconds())


# Paused after an error rather than retrying straight away. The error branch used
# to loop with no delay, so an unsatisfiable cron — '0 0 30 2 *', a date that never
# occurs — made croniter raise on every pass and the loop spun as fast as the CPU
# allowed: roughly 40,000 tracebacks in two minutes, the event loop starved, and
# the container marked unhealthy.
_TASK_ERROR_BACKOFF = 60


async def _task_loop(task_name: str, cron_key: str, task_fn, fallback_interval: int = 0):
    """Supervised loop for a scheduled task.

    An empty schedule entry means DISABLED. It used to mean "fall back to
    fallback_interval", and only library_sync had one, so blanking its entry ran it
    every thirty minutes instead of stopping it — the opposite of what the setting
    reads as, and the reason a dev instance believed inert kept pulling from the
    live ABS and dragging cache_refresh along behind it (ath-m4i). The fallback now
    applies only when the key is absent entirely, which is a fresh install that has
    never had a schedule written.
    """
    schedule_logged = False
    while True:
        try:
            settings = await get_settings()
            schedule = settings.get("schedule", {})
            configured = cron_key in schedule
            expr = (schedule.get(cron_key) or "").strip()

            if expr:
                if not schedule_logged:
                    logger.info("%s: scheduled '%s'", task_name, expr)
                    schedule_logged = True
                await _wait_until_next(expr)
            elif configured:
                # Present but empty: the operator turned it off.
                if not schedule_logged:
                    logger.info("%s: disabled (schedule.%s is empty)", task_name, cron_key)
                    schedule_logged = True
                await asyncio.sleep(60)
                continue
            elif fallback_interval:
                if not schedule_logged:
                    logger.info(
                        "%s: no schedule.%s configured, falling back to every %ds",
                        task_name, cron_key, fallback_interval,
                    )
                    schedule_logged = True
                await asyncio.sleep(fallback_interval)
            else:
                await asyncio.sleep(60)
                continue
            await task_fn()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"{task_name} error: {e}", exc_info=True)
            # Without this the loop retries instantly and an error that recurs every
            # pass becomes a busy loop.
            await asyncio.sleep(_TASK_ERROR_BACKOFF)


async def _cache_refresh_task():
    await cache_refresh()


async def _library_sync_task():
    """Run library sync then kick off HC linking if cache_refresh isn't already running."""
    await sync_library()
    async with get_db() as db:
        row = await (
            await db.execute("SELECT running FROM task_state WHERE task = 'cache_refresh'")
        ).fetchone()
    if not (row and row["running"]):
        asyncio.create_task(_cache_refresh_task())


async def _auto_search_task():
    """Check the indexer feeds for anything that satisfies an open request."""
    from .services.auto_search import run_rss_watch
    await run_rss_watch()


async def _download_monitor_tick():
    from .services.download_clients import get_client_for_download
    from .services.organizer import auto_organize, auto_organize_series_pack, compute_series_pack_mappings

    settings = await get_settings()

    async with get_db() as db:
        rows = await (
            await db.execute(
                """SELECT d.id as dl_id, d.download_id, d.download_client, d.request_id,
                          r.status as req_status
                   FROM downloads d JOIN requests r ON r.id = d.request_id
                   WHERE d.kind = 'request'
                   AND r.status IN ('snatched', 'downloading')
                   AND d.download_client IS NOT NULL
                   AND d.download_id IS NOT NULL"""
            )
        ).fetchall()

    for row in rows:
        try:
            client, _ = get_client_for_download(settings, row["download_client"])
            if not client:
                continue

            info = await client.check(row["download_id"])
            status = info.get("status")
            now = datetime.utcnow().isoformat()

            async with get_db() as db:
                if status == "downloading" and row["req_status"] == "snatched":
                    await db.execute(
                        "UPDATE downloads SET status='downloading' WHERE id=?", (row["dl_id"],)
                    )
                    await db.execute(
                        "UPDATE requests SET status='downloading', updated_at=? WHERE id=?",
                        (now, row["request_id"]),
                    )
                    await db.commit()
                elif status == "completed":
                    path = info.get("path") or ""
                    await db.execute(
                        "UPDATE downloads SET status='completed', download_path=? WHERE id=?",
                        (path, row["dl_id"]),
                    )
                    await db.execute(
                        "UPDATE requests SET status='downloaded', updated_at=? WHERE id=?",
                        (now, row["request_id"]),
                    )
                    await db.commit()
                    asyncio.create_task(auto_organize(row["request_id"]))
                    from .services.download_clients import SABnzbdClient
                    if isinstance(client, SABnzbdClient) and client.remove_completed:
                        try:
                            await client.remove(row["download_id"])
                        except Exception as rm_err:
                            logger.warning("SABnzbd remove completed failed for %s: %s", row["download_id"], rm_err)
                elif status == "failed":
                    # Keep what the client said. Without this the only record was
                    # 'failed', and finding out why meant querying the downloader
                    # by hand before its history pruned the entry (ath-b9k.5).
                    reason = info.get("reason")
                    await db.execute(
                        "UPDATE downloads SET status='failed', failure_reason=?,"
                        " updated_at=? WHERE id=?",
                        (reason, now, row["dl_id"]),
                    )
                    await db.execute(
                        "UPDATE requests SET status='failed', updated_at=? WHERE id=?",
                        (now, row["request_id"]),
                    )
                    logger.info(
                        "download failed for request %s: %s",
                        row["request_id"], reason or "no reason given by the client",
                    )
                    await db.commit()

        except Exception as e:
            logger.warning("download_monitor_tick: error for download %s: %s", row["dl_id"], e)

    # Monitor series pack downloads
    async with get_db() as db:
        sd_rows = await (
            await db.execute(
                """SELECT id, download_id, download_client, status
                   FROM downloads
                   WHERE kind = 'series_pack'
                   AND status IN ('snatched', 'downloading')
                   AND download_client IS NOT NULL
                   AND download_id IS NOT NULL"""
            )
        ).fetchall()

    for row in sd_rows:
        try:
            client, _ = get_client_for_download(settings, row["download_client"])
            if not client:
                continue

            info = await client.check(row["download_id"])
            status = info.get("status")
            now = datetime.utcnow().isoformat()

            async with get_db() as db:
                if status == "downloading" and row["status"] == "snatched":
                    await db.execute(
                        "UPDATE downloads SET status='downloading', updated_at=? WHERE id=?",
                        (now, row["id"]),
                    )
                    await db.commit()
                elif status == "completed":
                    path = info.get("path") or ""
                    await db.execute(
                        "UPDATE downloads SET status='completed', download_path=?, updated_at=? WHERE id=?",
                        (path, now, row["id"]),
                    )
                    await db.commit()
                    asyncio.create_task(compute_series_pack_mappings(row["id"]))
                    from .services.download_clients import SABnzbdClient
                    if isinstance(client, SABnzbdClient) and client.remove_completed:
                        try:
                            await client.remove(row["download_id"])
                        except Exception as rm_err:
                            logger.warning("SABnzbd remove completed failed for %s: %s", row["download_id"], rm_err)
                elif status == "failed":
                    await db.execute(
                        "UPDATE downloads SET status='failed', failure_reason=?,"
                        " updated_at=? WHERE id=?",
                        (info.get("reason"), now, row["id"]),
                    )
                    await db.commit()

        except Exception as e:
            logger.warning("download_monitor_tick: error for series pack download %s: %s", row["id"], e)


async def _download_monitor():
    while True:
        try:
            await _download_monitor_tick()
        except Exception as e:
            logger.error("download_monitor error: %s", e, exc_info=True)
        await asyncio.sleep(15)


@app.on_event("startup")
async def startup():
    await init_db()
    logger.info("Database initialised")
    async with get_db() as db:
        await db.execute("UPDATE task_state SET running = 0 WHERE running = 1")
        await db.commit()
    logger.info("Cleared stale task running flags")

    # One-time path repairs (ath-fxx). The settings half is cheap and runs inline;
    # the backfill stats the library over NFS — 26s for 2766 rows here, unbounded
    # under load — so it runs in the background. Blocking startup with it would
    # fail the 10s-start-period healthcheck and have autoheal restart the
    # container mid-pass, forever.
    from .services.path_backfill import (
        backfill_organized_paths,
        migrate_type_dirs_to_template,
    )

    try:
        await migrate_type_dirs_to_template()
    except Exception as e:
        logger.error("settings path-template migration failed: %s", e, exc_info=True)

    # The auto_search task changed from a few-hourly bulk search into an RSS
    # watch, which needs a far tighter cadence to be worth anything (ath-vdd).
    from .services.auto_search import migrate_auto_search_cadence

    try:
        await migrate_auto_search_cadence()
    except Exception as e:
        logger.error("auto_search cadence migration failed: %s", e, exc_info=True)

    async def _backfill():
        try:
            await backfill_organized_paths()
        except Exception as e:
            logger.error("organized_path backfill failed: %s", e, exc_info=True)

    asyncio.create_task(_backfill())

    # Re-queue any requests that were mid-organize when the container last stopped
    from .services.organizer import auto_organize, auto_organize_series_pack, compute_series_pack_mappings
    async with get_db() as db:
        stale = await (
            await db.execute(
                "SELECT id FROM requests WHERE status IN ('downloaded', 'organizing', 'merging')"
            )
        ).fetchall()
    for row in stale:
        logger.info("Re-queuing stale organize for request %s", row["id"])
        asyncio.create_task(auto_organize(row["id"]))

    # Re-queue stale series pack downloads
    async with get_db() as db:
        stale_packs = await (
            await db.execute(
                "SELECT id, status FROM downloads WHERE kind = 'series_pack' AND status IN ('completed', 'organizing')"
            )
        ).fetchall()
    for row in stale_packs:
        # 'completed' here means the download finished and still needs mapping.
        # A fully organised pack is 'organized' and is excluded by the query above.
        if row["status"] == "completed":
            logger.info("Re-queuing stale series pack mapping compute for %s", row["id"])
            asyncio.create_task(compute_series_pack_mappings(row["id"]))
        else:
            logger.info("Re-queuing stale series pack organize for %s", row["id"])
            asyncio.create_task(auto_organize_series_pack(row["id"]))

    await ensure_session_secret()
    asyncio.create_task(_download_monitor())
    asyncio.create_task(_task_loop("library_sync_task", "library_sync", _library_sync_task, fallback_interval=1800))
    asyncio.create_task(_task_loop("cache_refresh_task", "cache_refresh", _cache_refresh_task))
    asyncio.create_task(_task_loop("auto_search_task", "auto_search", _auto_search_task))


@app.get("/healthz", include_in_schema=False)
async def healthz():
    try:
        async with get_db() as db:
            await db.execute("SELECT 1")
        return {"ok": True}
    except Exception as e:
        return JSONResponse(status_code=503, content={"ok": False, "error": str(e)})


@app.get("/api/status")
async def api_status():
    async with get_db() as db:
        books_row = await (await db.execute("SELECT COUNT(*) FROM books")).fetchone()
        authors_row = await (await db.execute("SELECT COUNT(*) FROM authors")).fetchone()
        series_row = await (await db.execute("SELECT COUNT(*) FROM series")).fetchone()

        unlinked_books_row = await (await db.execute(
            "SELECT COUNT(*) FROM book_links WHERE hardcover_id IS NULL OR hardcover_id = ''"
        )).fetchone()
        unlinked_authors_row = await (await db.execute(
            "SELECT COUNT(*) FROM author_links WHERE hardcover_author_id IS NULL OR hardcover_author_id = ''"
        )).fetchone()
        unlinked_series_row = await (await db.execute(
            "SELECT COUNT(*) FROM series_links WHERE hardcover_series_id IS NULL OR hardcover_series_id = ''"
        )).fetchone()

        audiobooks_row = await (await db.execute(
            "SELECT COUNT(DISTINCT book_id) FROM book_formats WHERE type = 'audiobook'"
        )).fetchone()
        ebooks_row = await (await db.execute(
            "SELECT COUNT(DISTINCT book_id) FROM book_formats WHERE type = 'ebook'"
        )).fetchone()

        statuses = [
            "requested", "snatched", "downloading",
            "downloaded", "merging", "organizing", "completed", "failed",
        ]
        requests = {}
        for status in statuses:
            row = await (
                await db.execute(
                    "SELECT COUNT(*) FROM requests WHERE status = ?", (status,)
                )
            ).fetchone()
            requests[status] = row[0]

    return {
        "books": books_row[0],
        "authors": authors_row[0],
        "series": series_row[0],
        "audiobooks": audiobooks_row[0],
        "ebooks": ebooks_row[0],
        "unlinked_books": unlinked_books_row[0],
        "unlinked_authors": unlinked_authors_row[0],
        "unlinked_series": unlinked_series_row[0],
        "requests": requests,
    }


@app.get("/{full_path:path}", include_in_schema=False)
async def serve_spa(full_path: str):
    # The frontend build drops a few files at the web root rather than under /_app —
    # robots.txt today, favicon.svg once it exists. Without this they would fall
    # through to the SPA shell and be served as text/html.
    if full_path and "/" not in full_path:
        root_file = Path("static") / full_path
        if root_file.is_file():
            return FileResponse(root_file)

    return FileResponse("static/index.html", headers={"Cache-Control": "no-cache"})
