"""Download history has to outlive the things it describes.

downloads.request_id was ON DELETE CASCADE, so deleting a request destroyed the
record of what had been grabbed for it. Demonstrated twice on production, once on
a download that had succeeded: the release title, indexer, guid and path all went
with the request, leaving no way to answer "a release I grabbed has vanished from
the tracker, what was it?" (ath-b9k.1).

The table carries no foreign keys now, so a dangling request_id or book_id is the
intended outcome rather than a defect.
"""
from datetime import datetime, timezone

import pytest
import pytest_asyncio

NOW = datetime.now(timezone.utc).isoformat()


@pytest_asyncio.fixture
async def grabbed(db_path):
    """A book with a request and a completed download recorded against it."""
    from app.database import get_db
    from app.services.downloads import create_download

    async with get_db() as db:
        await db.execute(
            "INSERT INTO books (id,title,created_at,updated_at) VALUES ('b1','A Book',?,?)",
            (NOW, NOW))
        await db.execute(
            "INSERT INTO requests (id,book_id,type,status,created_at,updated_at)"
            " VALUES ('r1','b1','ebook','downloaded',?,?)", (NOW, NOW))
        dl_id = await create_download(
            db,
            release={"title": "A Book by An Author [epub]", "indexer": "SomeIndexer",
                     "guid": "guid-1", "infoUrl": "http://indexer/info/1",
                     "protocol": "torrent", "size": 1234},
            download_client="client-1", download_id="dlid-1", request_id="r1",
            grab_source="auto", relevance_score=100,
        )
        await db.execute(
            "UPDATE downloads SET status='completed', download_path='/x' WHERE id=?", (dl_id,))
        await db.commit()
    return dl_id


class TestHistoryOutlivesTheRequest:
    @pytest.mark.asyncio
    async def test_deleting_the_request_keeps_the_download(self, grabbed):
        """The regression. Under the old cascade this row vanished."""
        from app.database import get_db
        async with get_db() as db:
            await db.execute("PRAGMA foreign_keys=ON")
            await db.execute("DELETE FROM requests WHERE id='r1'")
            await db.commit()
            row = await (await db.execute(
                "SELECT title, indexer, guid, info_url, request_id, book_id"
                "  FROM downloads WHERE id=?", (grabbed,))).fetchone()

        assert row is not None, "deleting the request destroyed the download history"
        assert row["title"] == "A Book by An Author [epub]"
        assert row["indexer"] == "SomeIndexer"
        assert row["guid"] == "guid-1"
        assert row["info_url"] == "http://indexer/info/1"
        # The reference is left dangling on purpose: the request is gone, the
        # history is not, and book_id still says which book it was for.
        assert row["request_id"] == "r1"
        assert row["book_id"] == "b1"

    @pytest.mark.asyncio
    async def test_deleting_the_whole_book_keeps_the_download(self, grabbed):
        from app.database import get_db
        async with get_db() as db:
            await db.execute("PRAGMA foreign_keys=ON")
            await db.execute("DELETE FROM requests WHERE book_id='b1'")
            await db.execute("DELETE FROM books WHERE id='b1'")
            await db.commit()
            row = await (await db.execute(
                "SELECT title, guid FROM downloads WHERE id=?", (grabbed,))).fetchone()
        assert row is not None, "deleting the book destroyed the download history"
        assert row["guid"] == "guid-1"

    @pytest.mark.asyncio
    async def test_the_book_id_is_backfilled_from_the_request(self, db_path):
        """Callers that do not pass book_id should still get the link recorded,
        since it is what makes a surviving row traceable."""
        from app.database import get_db
        from app.services.downloads import create_download
        async with get_db() as db:
            await db.execute(
                "INSERT INTO books (id,title,created_at,updated_at) VALUES ('b2','B',?,?)",
                (NOW, NOW))
            await db.execute(
                "INSERT INTO requests (id,book_id,type,status,created_at,updated_at)"
                " VALUES ('r2','b2','ebook','requested',?,?)", (NOW, NOW))
            dl = await create_download(
                db, release={"title": "B", "guid": "g2"},
                download_client="c", download_id="d", request_id="r2")
            await db.commit()
            row = await (await db.execute(
                "SELECT book_id FROM downloads WHERE id=?", (dl,))).fetchone()
        assert row["book_id"] == "b2"


class TestGrabProvenance:
    @pytest.mark.asyncio
    async def test_why_the_release_was_chosen_is_recorded(self, grabbed):
        """So a bad automatic grab can be traced to the threshold that allowed it."""
        from app.database import get_db
        async with get_db() as db:
            row = await (await db.execute(
                "SELECT grab_source, relevance_score FROM downloads WHERE id=?",
                (grabbed,))).fetchone()
        assert row["grab_source"] == "auto"
        assert row["relevance_score"] == 100


class TestHistoryEndpoint:
    @pytest.mark.asyncio
    async def test_it_lists_the_download(self, client, grabbed):
        resp = await client.get("/api/downloads/history")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["total"] == 1
        item = body["items"][0]
        assert item["guid"] == "guid-1"
        assert item["book_title"] == "A Book"
        assert item["request_exists"] is True
        assert item["grab_source"] == "auto"

    @pytest.mark.asyncio
    async def test_it_still_lists_it_once_the_request_is_gone(self, client, grabbed):
        from app.database import get_db
        async with get_db() as db:
            await db.execute("DELETE FROM requests WHERE id='r1'")
            await db.commit()
        body = (await client.get("/api/downloads/history")).json()
        assert body["total"] == 1, "history disappeared with the request"
        assert body["items"][0]["request_exists"] is False
        assert body["items"][0]["guid"] == "guid-1"

    @pytest.mark.asyncio
    async def test_it_survives_the_book_going_too(self, client, grabbed):
        from app.database import get_db
        async with get_db() as db:
            await db.execute("DELETE FROM requests WHERE book_id='b1'")
            await db.execute("DELETE FROM books WHERE id='b1'")
            await db.commit()
        body = (await client.get("/api/downloads/history")).json()
        assert body["total"] == 1
        item = body["items"][0]
        assert item["book_title"] is None, "no book to name any more"
        assert item["title"] == "A Book by An Author [epub]", "but the release is still known"

    @pytest.mark.asyncio
    async def test_it_filters_by_book(self, client, grabbed):
        assert (await client.get("/api/downloads/history?book_id=b1")).json()["total"] == 1
        assert (await client.get("/api/downloads/history?book_id=nope")).json()["total"] == 0

    @pytest.mark.asyncio
    async def test_it_filters_by_status(self, client, grabbed):
        assert (await client.get("/api/downloads/history?status=completed")).json()["total"] == 1
        assert (await client.get("/api/downloads/history?status=failed")).json()["total"] == 0

    @pytest.mark.asyncio
    async def test_it_paginates(self, client, grabbed):
        body = (await client.get("/api/downloads/history?limit=1&offset=1")).json()
        assert body["total"] == 1 and body["items"] == []

    @pytest.mark.asyncio
    async def test_the_active_list_is_unaffected(self, client, grabbed):
        """GET /downloads stays active-only; a completed download is not 'active'."""
        body = (await client.get("/api/downloads")).json()
        assert body["items"] == []
