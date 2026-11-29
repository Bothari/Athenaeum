"""POST /requests/retry-failed and POST /requests/retry-search are different actions.

The UI used to offer one "Retry all failed" button, wired to retry-failed, which
only re-runs organize. That is correct for a request whose file arrived and whose
filing broke, and useless for one whose download never landed — it logs "no
download_path" and leaves the request failed, which looks like a broken button.
ath-b9k.5 split the two, so each endpoint must pick up only its own case.
"""
import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport

from app.main import app
from app import settings as settings_module
from app.auth import _make_session_token

SECRET = "test-session-secret"
ADMIN = {"session": _make_session_token("admin-1", "admin", SECRET, 30)}


@pytest_asyncio.fixture
async def retry_client(db_path, tmp_path, monkeypatch):
    """Three failed requests, one of each shape, plus a completed one."""
    monkeypatch.setattr(settings_module, "SETTINGS_PATH", str(tmp_path / "settings.yaml"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        await c.put("/api/settings", json={
            "auth": {"form_enabled": True, "session_secret": SECRET, "session_days": 30}
        })
        await _seed()
        yield c


async def _seed():
    from app.database import get_db

    async with get_db() as db:
        await db.execute(
            "INSERT INTO books (id, title, created_at, updated_at)"
            " VALUES ('bk1','A Book','2026-01-01','2026-01-01')"
        )
        rows = [
            # (request id, request status, latest download status, download_path)
            ("dl-failed", "failed", "failed", ""),
            ("org-failed", "failed", "completed", "/dl/A Book"),
            ("waiting", "requested", None, None),
            ("done", "completed", "organized", "/dl/A Book"),
        ]
        for rid, status, dl_status, path in rows:
            await db.execute(
                "INSERT INTO requests (id, book_id, type, status, search_count,"
                " created_at, updated_at) VALUES (?,'bk1','ebook',?,1,"
                "'2026-01-01','2026-01-01')", (rid, status),
            )
            if dl_status:
                await db.execute(
                    """INSERT INTO downloads
                         (id, kind, request_id, book_id, type, title, guid, status,
                          download_path, grabbed_at, updated_at)
                       VALUES (?,'request',?,'bk1','ebook',?,?,?,?,
                               '2026-01-01T00:00:00','2026-01-01')""",
                    (f"d-{rid}", rid, f"A Book {rid}", f"guid-{rid}", dl_status, path),
                )
        await db.commit()


class TestRetrySearch:
    async def test_picks_up_only_the_requests_whose_download_failed(
        self, retry_client, monkeypatch
    ):
        searched = []

        async def fake_search(request_id):
            searched.append(request_id)
            return False

        monkeypatch.setattr("app.services.auto_search.auto_search_request", fake_search)

        resp = await retry_client.post("/api/requests/retry-search", cookies=ADMIN)
        assert resp.status_code == 200, resp.text
        assert resp.json()["count"] == 1

        # The tasks are fire-and-forget, so let the loop run them.
        import asyncio
        await asyncio.sleep(0)
        assert searched == ["dl-failed"], (
            "re-search must skip the request that failed while organizing — its file "
            "is already on disk"
        )

    async def test_requires_admin(self, retry_client):
        resp = await retry_client.post("/api/requests/retry-search")
        assert resp.status_code in (401, 403), resp.text


class TestRetryFailedStaysOrganizeOnly:
    async def test_it_reorganizes_rather_than_searching(self, retry_client, monkeypatch):
        """The existing behaviour, pinned: retry-failed must not start a search."""
        organized, searched = [], []

        async def fake_organize(request_id):
            organized.append(request_id)

        async def fake_search(request_id):
            searched.append(request_id)
            return False

        async def fake_scan():
            return None

        monkeypatch.setattr("app.services.organizer.auto_organize", fake_organize,
                            raising=False)
        monkeypatch.setattr("app.routes.requests.auto_organize", fake_organize,
                            raising=False)
        monkeypatch.setattr("app.services.auto_search.auto_search_request", fake_search)

        resp = await retry_client.post("/api/requests/retry-failed", cookies=ADMIN)
        assert resp.status_code == 200, resp.text

        import asyncio
        await asyncio.sleep(0)
        assert searched == [], "re-organize must never snatch a new release"
