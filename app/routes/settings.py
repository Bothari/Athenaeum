import os
from datetime import datetime

import httpx
from croniter import croniter
from fastapi import APIRouter, HTTPException

from ..database import get_db
from ..services.audiobookshelf import AudiobookshelfService
from ..settings import get_settings, save_settings

router = APIRouter(prefix="/api")

KNOWN_SECTIONS = frozenset([
    "prowlarr", "downloaders", "qbittorrent", "sabnzbd", "audiobookshelf",
    "hardcover", "notifications", "general", "schedule", "auth", "auto_search",
])

SENSITIVE_KEYS = frozenset([
    "api_key", "password", "oidc_client_secret", "password_hash", "session_secret",
])

PATH_KEYS = frozenset(["output_dir", "download_dir"])


def _mask_dl(dl: dict) -> dict:
    return {k: ("********" if k in SENSITIVE_KEYS and v else v) for k, v in dl.items()}


def _mask_sensitive(settings: dict) -> dict:
    result = {}
    for section, values in settings.items():
        if section == "downloaders" and isinstance(values, list):
            result[section] = [_mask_dl(dl) for dl in values]
        elif isinstance(values, dict):
            result[section] = {k: ("********" if k in SENSITIVE_KEYS and v else v) for k, v in values.items()}
        else:
            result[section] = values
    return result


def _strip_sentinels(partial: dict) -> dict:
    result = {}
    for section, values in partial.items():
        if section == "downloaders" and isinstance(values, list):
            result[section] = [{k: v for k, v in dl.items() if v != "********"} for dl in values]
        elif isinstance(values, dict):
            result[section] = {k: v for k, v in values.items() if v != "********"}
        else:
            result[section] = values
    return result


@router.get("/settings")
async def get_settings_route():
    settings = await get_settings()
    return _mask_sensitive(settings)


@router.put("/settings")
async def put_settings_route(body: dict):
    unknown = set(body.keys()) - KNOWN_SECTIONS
    if unknown:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown settings sections: {sorted(unknown)}",
        )

    for section, values in body.items():
        if section == "downloaders" and isinstance(values, list):
            for dl in values:
                for k, v in dl.items():
                    if k in PATH_KEYS and v and not os.path.exists(v):
                        raise HTTPException(status_code=400, detail=f"Path does not exist: {v}")
        elif isinstance(values, dict):
            for k, v in values.items():
                if k in PATH_KEYS and v and not os.path.exists(v):
                    raise HTTPException(status_code=400, detail=f"Path does not exist: {v}")

    # Rejected here rather than at organize time: a template typo found when a
    # download lands is a finished file with nowhere to go, surfacing as a failed
    # request hours later (ath-b9k.4).
    general = body.get("general")
    if isinstance(general, dict):
        from ..services.organizer import (
            path_template_errors,
            template_uses_type_directory,
        )

        template = general.get("organize_path_template")
        if template not in (None, ""):
            errors = path_template_errors(template)
            if errors:
                raise HTTPException(status_code=400, detail=" ".join(errors))

        # Cross-field, so it has to be judged on the FINAL state: save_settings
        # deep-merges, so a PUT carrying only one of these two keys still changes
        # whether the pair conflicts.
        saved_general = (await get_settings()).get("general", {}) or {}
        final = {**saved_general, **general}
        if template_uses_type_directory(final.get("organize_path_template") or ""):
            if final.get("separate_type_dirs", True):
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "Your path template uses {type_directory}, which places the "
                        "audiobook/ebook folder itself. Turn off 'Separate "
                        "directories by type' as well, or the folder would appear "
                        "twice (Audiobooks/Audiobooks/...)."
                    ),
                )

    if "schedule" in body and isinstance(body["schedule"], dict):
        for field, expr in body["schedule"].items():
            if expr:
                try:
                    croniter(expr, datetime.now())
                except Exception:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Invalid cron expression: {field}",
                    )

    await save_settings(_strip_sentinels(body))
    return {"ok": True}


def _merge_with_saved(saved: dict, body: dict) -> dict:
    """Overlay form values onto saved config, ignoring sentinel placeholders."""
    return {**saved, **{k: v for k, v in body.items() if v != "********"}}


@router.post("/settings/test/abs")
async def test_abs(body: dict = None):
    settings = await get_settings()
    cfg = _merge_with_saved(settings.get("audiobookshelf", {}), body or {})
    svc = AudiobookshelfService(cfg)
    if not svc.base_url:
        raise HTTPException(status_code=400, detail="AudiobookShelf URL not configured")
    try:
        return await svc.test_connection()
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.post("/settings/test/prowlarr")
async def test_prowlarr(body: dict = None):
    settings = await get_settings()
    cfg = _merge_with_saved(settings.get("prowlarr", {}), body or {})
    url = cfg.get("url", "").rstrip("/")
    api_key = cfg.get("api_key", "")
    if not url:
        raise HTTPException(status_code=400, detail="Prowlarr URL not configured")
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                f"{url}/api/v1/system/status",
                headers={"X-Api-Key": api_key},
            )
            resp.raise_for_status()
            data = resp.json()
            return {"version": data.get("version", ""), "status": "ok"}
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.post("/settings/test/downloader")
async def test_downloader(body: dict = None):
    """Test a downloader by type. Merges form values with saved config for sentinel handling."""
    body = body or {}
    dl_type = body.get("type", "")
    dl_id = body.get("id", "")
    settings = await get_settings()

    existing = next(
        (dl for dl in settings.get("downloaders", []) if dl.get("id") == dl_id),
        {},
    )
    cfg = _merge_with_saved(existing, body)

    if dl_type == "qbittorrent":
        url = cfg.get("url", "").rstrip("/")
        if not url:
            raise HTTPException(status_code=400, detail="URL not configured")
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                login_resp = await client.post(
                    f"{url}/api/v2/auth/login",
                    data={"username": cfg.get("username", ""), "password": cfg.get("password", "")},
                )
                # qBittorrent 5.2+ answers a good login with 204 and an empty body;
                # older versions send 200 with "Ok."
                if login_resp.status_code != 204 and login_resp.text.strip().lower() != "ok.":
                    raise Exception("Login failed — check username and password")
                version_resp = await client.get(f"{url}/api/v2/app/version")
                version_resp.raise_for_status()
                return {"version": version_resp.text.strip(), "status": "ok"}
        except Exception as e:
            raise HTTPException(status_code=502, detail=str(e))

    elif dl_type == "sabnzbd":
        url = cfg.get("url", "").rstrip("/")
        if not url:
            raise HTTPException(status_code=400, detail="URL not configured")
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(
                    f"{url}/api",
                    params={"mode": "version", "output": "json", "apikey": cfg.get("api_key", "")},
                )
                resp.raise_for_status()
                data = resp.json()
                return {"version": data.get("version", ""), "status": "ok"}
        except Exception as e:
            raise HTTPException(status_code=502, detail=str(e))

    elif dl_type == "deluge":
        url = cfg.get("url", "").rstrip("/")
        if not url:
            raise HTTPException(status_code=400, detail="URL not configured")
        password = cfg.get("password", "")
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(
                    f"{url}/json",
                    json={"method": "auth.login", "params": [password], "id": 1},
                    headers={"Content-Type": "application/json"},
                )
                resp.raise_for_status()
                data = resp.json()
                if not data.get("result"):
                    raise Exception("Login failed — check password")
                version_resp = await client.post(
                    f"{url}/json",
                    json={"method": "daemon.get_version", "params": [], "id": 2},
                    headers={"Content-Type": "application/json"},
                    cookies=resp.cookies,
                )
                version_resp.raise_for_status()
                vdata = version_resp.json()
                if vdata.get("error"):
                    return {"version": "", "status": "ok"}
                return {"version": vdata.get("result", ""), "status": "ok"}
        except Exception as e:
            raise HTTPException(status_code=502, detail=str(e))

    else:
        raise HTTPException(status_code=400, detail=f"Unknown downloader type: {dl_type!r}")


@router.post("/settings/test/hardcover")
async def test_hardcover(body: dict = None):
    settings = await get_settings()
    cfg = _merge_with_saved(settings.get("hardcover", {}), body or {})
    api_key = cfg.get("api_key", "")
    if not api_key:
        raise HTTPException(status_code=400, detail="Hardcover API key not configured")
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                "https://api.hardcover.app/v1/graphql",
                json={"query": "{ me { id username } }"},
                headers={"Authorization": f"Bearer {api_key}"},
            )
            resp.raise_for_status()
            data = resp.json()
            me_raw = data.get("data", {}).get("me") or {}
            me = me_raw[0] if isinstance(me_raw, list) else me_raw
            if not me:
                raise Exception("Authentication failed — check your API key")
            return {"username": me.get("username", ""), "status": "ok"}
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))



@router.post("/settings/test/notifications")
async def test_notifications(body: dict = None):
    from ..services.notifications import send_test
    urls = (body or {}).get("urls", "")
    if not urls:
        settings = await get_settings()
        urls = settings.get("notifications", {}).get("urls", "")
    if not urls:
        raise HTTPException(status_code=400, detail="No notification URLs configured")
    try:
        await send_test(urls)
        return {"status": "ok"}
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.get("/schedule/next-run")
async def get_next_run(expr: str):
    try:
        nxt = croniter(expr, datetime.now()).get_next(datetime)
        return {"next_run": nxt.isoformat()}
    except Exception:
        return {"next_run": None}


TASK_NAMES = ["library_sync", "cache_refresh", "auto_search"]


@router.get("/sync/status")
async def get_sync_status():
    settings = await get_settings()
    schedule = settings.get("schedule", {})
    now = datetime.now()

    next_runs = {}
    for task in TASK_NAMES:
        expr = schedule.get(task, "")
        if expr:
            try:
                next_runs[task] = croniter(expr, now).get_next(datetime).isoformat()
            except Exception:
                next_runs[task] = None
        else:
            next_runs[task] = None

    async with get_db() as db:
        rows = await (
            await db.execute(
                "SELECT task, running, last_run, last_result FROM task_state WHERE task IN (?, ?, ?)",
                TASK_NAMES,
            )
        ).fetchall()

    state = {task: {"running": False, "last_run": None, "last_result": None} for task in TASK_NAMES}
    for row in rows:
        state[row[0]] = {
            "running": bool(row[1]),
            "last_run": row[2],
            "last_result": row[3],
        }

    return {
        task: {**state[task], "next_run": next_runs[task]}
        for task in TASK_NAMES
    }
