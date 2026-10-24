"""Search results say whether auto-search would take them, and why not.

Max: "there's no good browser for the options." The list showed a relevance score
coloured green at 60 and above, labelled "Would auto-download" — which was wrong.
Relevance and the hard filters are separate gates, so a series pack matching the
title exactly showed a green 95% next to a button auto-search would never have
pressed. Worse, when auto-search then grabbed nothing there was no way to see
which releases it had discarded or why.

The annotation comes from rejection_reason, the same function auto-search filters
with, so the explanation on screen cannot drift from the behaviour (ath-b9k.3).
"""
from datetime import datetime, timezone

import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport

from app.main import app
from app import settings as settings_module

NOW = datetime.now(timezone.utc).isoformat()

# One release per verdict we want to see distinguished.
RELEASES = [
    {"title": "Pines by Blake Crouch [epub]", "protocol": "usenet",
     "indexer": "Ix", "size": 1000, "guid": "g-ok", "downloadUrl": "http://x/ok"},
    {"title": "Wayward Pines 1-3 by Blake Crouch [epub]", "protocol": "usenet",
     "indexer": "Ix", "size": 9000, "guid": "g-pack", "downloadUrl": "http://x/pack"},
    {"title": "Pines by Blake Crouch [pdf]", "protocol": "usenet",
     "indexer": "Ix", "size": 1000, "guid": "g-fmt", "downloadUrl": "http://x/fmt"},
    {"title": "Pines by Blake Crouch [epub]", "protocol": "torrent", "seeders": 0,
     "indexer": "Ix", "size": 1000, "guid": "g-seed", "downloadUrl": "http://x/seed"},
    {"title": "Some Entirely Different Novel [epub]", "protocol": "usenet",
     "indexer": "Ix", "size": 1000, "guid": "g-irrel", "downloadUrl": "http://x/irrel"},
]


@pytest_asyncio.fixture
async def search_client(db_path, tmp_path, monkeypatch):
    monkeypatch.setattr(settings_module, "SETTINGS_PATH", str(tmp_path / "settings.yaml"))

    async def fake_search(*a, **kw):
        return [dict(r) for r in RELEASES]

    monkeypatch.setattr("app.services.download_clients.prowlarr_search", fake_search)

    from app.database import get_db

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        await c.put("/api/settings", json={
            "prowlarr": {"url": "http://prowlarr", "api_key": "k"},
            "general": {"allowed_ebook_formats": ["epub", "mobi"]},
            "auto_search": {"min_seeders": 1, "min_relevance": 60},
        })
        async with get_db() as db:
            await db.execute(
                "INSERT INTO books (id,title,created_at,updated_at)"
                " VALUES ('b1','Pines',?,?)", (NOW, NOW))
            await db.execute(
                "INSERT INTO authors (id,name,created_at,updated_at)"
                " VALUES ('a1','Blake Crouch',?,?)", (NOW, NOW))
            await db.execute(
                "INSERT INTO book_authors (book_id,author_id,author_position,created_at)"
                " VALUES ('b1','a1',0,?)", (NOW,))
            await db.execute(
                "INSERT INTO requests (id,book_id,type,status,created_at,updated_at)"
                " VALUES ('r1','b1','ebook','requested',?,?)", (NOW, NOW))
            await db.commit()
        yield c


async def _by_guid(client):
    resp = await client.post("/api/requests/r1/search-indexers")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    return body, {r["guid"]: r for r in body["results"]}


class TestEveryReleaseIsStillListed:
    @pytest.mark.asyncio
    async def test_rejected_releases_are_not_hidden(self, search_client):
        """A person picking by hand is allowed to override the filters, so the list
        must stay complete — the annotation informs, it does not filter."""
        _, found = await _by_guid(search_client)
        assert set(found) == {"g-ok", "g-pack", "g-fmt", "g-seed", "g-irrel"}


class TestVerdicts:
    @pytest.mark.asyncio
    async def test_a_usable_release_would_be_auto_grabbed(self, search_client):
        _, found = await _by_guid(search_client)
        assert found["g-ok"]["rejected_because"] is None
        assert found["g-ok"]["would_auto_grab"] is True

    @pytest.mark.asyncio
    async def test_a_series_pack_is_rejected_despite_matching(self, search_client):
        """The exact case that made the old colouring misleading."""
        _, found = await _by_guid(search_client)
        pack = found["g-pack"]
        assert "series pack" in pack["rejected_because"]
        assert pack["would_auto_grab"] is False

    @pytest.mark.asyncio
    async def test_a_disallowed_format_says_so(self, search_client):
        _, found = await _by_guid(search_client)
        assert "pdf" in found["g-fmt"]["rejected_because"]
        assert found["g-fmt"]["would_auto_grab"] is False

    @pytest.mark.asyncio
    async def test_too_few_seeders_says_so(self, search_client):
        _, found = await _by_guid(search_client)
        assert "seeder" in found["g-seed"]["rejected_because"]
        assert found["g-seed"]["would_auto_grab"] is False

    @pytest.mark.asyncio
    async def test_an_irrelevant_release_passes_the_filters_but_not_relevance(
        self, search_client
    ):
        """The third state the UI needs: nothing is wrong with the release, it is
        simply not this book. 'Rejected' would be the wrong word for it."""
        _, found = await _by_guid(search_client)
        irrelevant = found["g-irrel"]
        assert irrelevant["rejected_because"] is None, "nothing disqualifies it"
        assert irrelevant["would_auto_grab"] is False, "but it is not this book"
        assert irrelevant["score"] < 60


class TestThresholdsAreReported:
    @pytest.mark.asyncio
    async def test_the_response_carries_the_settings_in_force(self, search_client):
        """So the UI explains the user's actual configuration instead of the 60/40
        constants it used to hardcode."""
        body, _ = await _by_guid(search_client)
        assert body["min_relevance"] == 60
        assert body["min_seeders"] == 1
        assert body["allowed_formats"] == ["epub", "mobi"]

    @pytest.mark.asyncio
    async def test_a_custom_threshold_changes_the_verdict(self, search_client):
        """Pins that would_auto_grab reads the setting rather than a constant."""
        before = (await _by_guid(search_client))[1]["g-irrel"]
        assert before["would_auto_grab"] is False

        await search_client.put("/api/settings", json={
            "auto_search": {"min_seeders": 1, "min_relevance": 1},
        })
        body, found = await _by_guid(search_client)
        assert body["min_relevance"] == 1
        assert found["g-irrel"]["would_auto_grab"] is True, (
            "with the bar on the floor, even an unrelated book clears it"
        )
