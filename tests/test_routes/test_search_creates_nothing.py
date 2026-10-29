"""Looking at the options must not request the book.

On 2026-10-29, opening Good Omens — an audiobook already in the library — and
tapping "Search Prowlarr" created a live replacement request. Searching was only
possible against a request (POST /requests/{id}/search-indexers), so the UI
created one in order to search. Because an admin's request lands as 'requested'
rather than 'pending', auto-search was then 19 minutes away from grabbing a
replacement for a book already held, unattended.

POST /books/{id}/search-indexers searches without creating anything. The request
is created at grab time instead.
"""
from datetime import datetime, timezone

import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport

from app.main import app
from app import settings as settings_module
from app.auth import _make_session_token

NOW = datetime.now(timezone.utc).isoformat()
SECRET = "test-session-secret"
ADMIN = {"session": _make_session_token("admin-1", "admin", SECRET, 30)}
USER = {"session": _make_session_token("user-1", "user", SECRET, 30)}

RELEASES = [
    {"title": "Good Omens by Terry Pratchett [m4b]", "protocol": "usenet",
     "indexer": "Ix", "size": 1000, "guid": "g-1", "downloadUrl": "http://x/1"},
]


@pytest_asyncio.fixture
async def held_client(db_path, tmp_path, monkeypatch):
    """Good Omens, with the audiobook already in the library and no request."""
    monkeypatch.setattr(settings_module, "SETTINGS_PATH", str(tmp_path / "settings.yaml"))

    async def fake_search(*a, **kw):
        return [dict(r) for r in RELEASES]

    monkeypatch.setattr("app.services.download_clients.prowlarr_search", fake_search)

    from app.database import get_db

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        await c.put("/api/settings", json={
            "prowlarr": {"url": "http://prowlarr", "api_key": "k"},
            "general": {"allowed_audiobook_formats": ["m4b", "mp3"]},
            "auto_search": {"min_seeders": 1, "min_relevance": 60},
            "auth": {"form_enabled": True, "session_secret": SECRET, "session_days": 30},
        })
        async with get_db() as db:
            await db.execute(
                "INSERT INTO books (id,title,created_at,updated_at)"
                " VALUES ('bk1','Good Omens',?,?)", (NOW, NOW))
            await db.execute(
                "INSERT INTO authors (id,name,created_at,updated_at)"
                " VALUES ('au1','Terry Pratchett',?,?)", (NOW, NOW))
            await db.execute(
                "INSERT INTO book_authors (book_id,author_id,author_position,created_at)"
                " VALUES ('bk1','au1',0,?)", (NOW,))
            await db.execute(
                "INSERT INTO book_formats (id,book_id,type,narrator,created_at,updated_at)"
                " VALUES ('bf1','bk1','audiobook','Rebecca Front',?,?)", (NOW, NOW))
            await db.commit()
        yield c


async def _count(table, where="1=1"):
    from app.database import get_db
    async with get_db() as db:
        row = await (await db.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}")).fetchone()
    return row[0]


class TestSearchingCreatesNothing:
    @pytest.mark.asyncio
    async def test_the_regression(self, held_client):
        """The exact Good Omens case: search a held format, get results, no request."""
        assert await _count("requests") == 0

        resp = await held_client.post(
            "/api/books/bk1/search-indexers?type=audiobook", cookies=ADMIN)

        assert resp.status_code == 200, resp.text
        assert len(resp.json()["results"]) == 1, "the search must still work"
        assert await _count("requests") == 0, (
            "searching created a request — auto-search would grab this unattended"
        )

    @pytest.mark.asyncio
    async def test_it_logs_no_event_against_a_phantom_request(self, held_client):
        await held_client.post("/api/books/bk1/search-indexers?type=audiobook", cookies=ADMIN)
        assert await _count("request_events") == 0

    @pytest.mark.asyncio
    async def test_results_are_annotated_like_the_request_scoped_search(self, held_client):
        """Both endpoints share one body, so the verdicts cannot diverge."""
        body = (await held_client.post(
            "/api/books/bk1/search-indexers?type=audiobook", cookies=ADMIN)).json()
        assert body["min_relevance"] == 60
        assert body["allowed_formats"] == ["m4b", "mp3"]
        assert body["results"][0]["would_auto_grab"] is True
        assert body["results"][0]["rejected_because"] is None


class TestAccessAndValidation:
    @pytest.mark.asyncio
    async def test_a_non_admin_cannot_search(self, held_client):
        """It reaches the indexers, so it stays admin-only like the rest of search."""
        resp = await held_client.post(
            "/api/books/bk1/search-indexers?type=audiobook", cookies=USER)
        assert resp.status_code in (401, 403), resp.text

    @pytest.mark.asyncio
    async def test_an_unknown_book_is_404(self, held_client):
        resp = await held_client.post(
            "/api/books/nope/search-indexers?type=audiobook", cookies=ADMIN)
        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_a_bad_type_is_rejected(self, held_client):
        resp = await held_client.post(
            "/api/books/bk1/search-indexers?type=vinyl", cookies=ADMIN)
        assert resp.status_code == 422

    @pytest.mark.asyncio
    async def test_type_is_required(self, held_client):
        resp = await held_client.post("/api/books/bk1/search-indexers", cookies=ADMIN)
        assert resp.status_code == 422


class TestTheRequestScopedSearchStillWorks:
    @pytest.mark.asyncio
    async def test_it_still_records_the_search_against_the_request(self, held_client):
        """The other endpoint keeps its event logging — that is the one difference
        between them, and it is the reason both exist."""
        from app.database import get_db
        async with get_db() as db:
            await db.execute(
                "INSERT INTO requests (id,book_id,type,status,created_at,updated_at)"
                " VALUES ('r1','bk1','audiobook','requested',?,?)", (NOW, NOW))
            await db.commit()

        resp = await held_client.post("/api/requests/r1/search-indexers", cookies=ADMIN)
        assert resp.status_code == 200, resp.text
        assert await _count("request_events", "event_type='searched'") == 1
