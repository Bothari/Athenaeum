"""Searching, sorting and filtering download history.

ath-b9k.1 made the history durable; ath-b9k.3 makes it browsable. Max: "history
is BAD... if I download release T for book X and then release T is removed from
the tracker, I really want to KNOW that's what I downloaded so I can go and find
a replacement."

Finding it again means searching on whatever you happen to remember — the book,
the indexer, or a fragment of the release name — so `q` covers all three.
"""
from datetime import datetime, timezone

import pytest
import pytest_asyncio

NOW = datetime.now(timezone.utc).isoformat()


@pytest_asyncio.fixture
async def library(db_path):
    """Three books, each with one download, deliberately differing in every
    sortable column so an ordering assertion cannot pass by accident."""
    from app.database import get_db

    rows = [
        # id, book, release title, indexer, size, status, source, score, grabbed
        ("d1", "b1", "Pines", "Pines (2012) [epub]", "Oubliette",
         3_000, "completed", "auto", 100, "2026-01-03T00:00:00"),
        ("d2", "b2", "Wayward", "Wayward 100%_off [MOBI]", "Bookhaven",
         1_000, "failed", "manual", 70, "2026-01-02T00:00:00"),
        ("d3", "b3", "The Last Town", "Last Town unabridged m4b", "Oubliette",
         2_000, "organized", "auto", 85, "2026-01-01T00:00:00"),
    ]

    async with get_db() as db:
        for dl_id, book_id, book_title, title, indexer, size, status, source, score, when in rows:
            await db.execute(
                "INSERT INTO books (id,title,created_at,updated_at) VALUES (?,?,?,?)",
                (book_id, book_title, NOW, NOW))
            await db.execute(
                """INSERT INTO downloads
                     (id, kind, book_id, type, title, indexer, guid, status,
                      grab_source, relevance_score, size, grabbed_at, updated_at)
                   VALUES (?,'request',?,'ebook',?,?,?,?,?,?,?,?,?)""",
                (dl_id, book_id, title, indexer, f"guid-{dl_id}", status,
                 source, score, size, when, when))
        await db.commit()


async def _ids(client, qs=""):
    body = (await client.get(f"/api/downloads/history{qs}")).json()
    return [i["id"] for i in body["items"]], body["total"]


class TestSearch:
    @pytest.mark.asyncio
    async def test_matches_the_release_title(self, client, library):
        ids, total = await _ids(client, "?q=unabridged")
        assert ids == ["d3"] and total == 1

    @pytest.mark.asyncio
    async def test_matches_the_book_title(self, client, library):
        """You remember the book, not the release name the indexer chose."""
        ids, total = await _ids(client, "?q=Wayward")
        assert ids == ["d2"] and total == 1

    @pytest.mark.asyncio
    async def test_matches_the_indexer(self, client, library):
        ids, total = await _ids(client, "?q=Oubliette")
        assert set(ids) == {"d1", "d3"} and total == 2

    @pytest.mark.asyncio
    async def test_is_case_insensitive(self, client, library):
        ids, _ = await _ids(client, "?q=OUBLIETTE")
        assert set(ids) == {"d1", "d3"}

    @pytest.mark.asyncio
    async def test_underscore_is_literal_not_a_wildcard(self, client, library):
        """LIKE treats _ as "any character". Release names are full of them, so an
        unescaped query matches releases the user did not ask about.

        d2's release title is "Wayward 100%_off [MOBI]" — a space where this query
        has an underscore. Escaped, this finds nothing; unescaped, the _ matches
        that space.
        """
        ids, _ = await _ids(client, "?q=Wayward_100")
        assert ids == [], "the _ must match a literal underscore, not any character"

        # The other half: a genuine underscore in the data is still findable.
        ids, _ = await _ids(client, "?q=100%25_off")
        assert ids == ["d2"]

    @pytest.mark.asyncio
    async def test_percent_is_literal_not_a_wildcard(self, client, library):
        ids, _ = await _ids(client, "?q=Wayward%25100")
        assert ids == [], "an unescaped % would have matched everything after Wayward"

    @pytest.mark.asyncio
    async def test_the_total_reflects_the_search(self, client, library):
        """The count query joins books too, or paging a search goes wrong."""
        body = (await client.get("/api/downloads/history?q=Oubliette&limit=1")).json()
        assert body["total"] == 2, "total must count matches, not every row"
        assert len(body["items"]) == 1

    @pytest.mark.asyncio
    async def test_blank_search_returns_everything(self, client, library):
        _, total = await _ids(client, "?q=%20%20")
        assert total == 3


class TestSort:
    @pytest.mark.asyncio
    async def test_defaults_to_newest_first(self, client, library):
        ids, _ = await _ids(client)
        assert ids == ["d1", "d2", "d3"]

    @pytest.mark.asyncio
    async def test_by_size(self, client, library):
        ids, _ = await _ids(client, "?sort=size&dir=asc")
        assert ids == ["d2", "d3", "d1"]

    @pytest.mark.asyncio
    async def test_by_book_title(self, client, library):
        """Sorting on a joined column, which the count query also has to tolerate."""
        ids, _ = await _ids(client, "?sort=book_title&dir=asc")
        assert ids == ["d1", "d3", "d2"]  # Pines, The Last Town, Wayward

    @pytest.mark.asyncio
    async def test_by_relevance_score(self, client, library):
        ids, _ = await _ids(client, "?sort=relevance_score&dir=desc")
        assert ids == ["d1", "d3", "d2"]

    @pytest.mark.asyncio
    async def test_an_unknown_sort_falls_back_rather_than_erroring(self, client, library):
        """`sort` is interpolated into SQL, so it is whitelisted. An unrecognised
        value must degrade to the default column, never reach the query. The
        requested direction still applies, hence oldest first here."""
        ids, _ = await _ids(client, "?sort=d.title;DROP+TABLE+downloads&dir=asc")
        assert ids == ["d3", "d2", "d1"]

        # And the table is still there.
        _, total = await _ids(client)
        assert total == 3

    @pytest.mark.asyncio
    async def test_an_unknown_direction_is_treated_as_descending(self, client, library):
        ids, _ = await _ids(client, "?sort=size&dir=sideways")
        assert ids == ["d1", "d3", "d2"]


class TestFilters:
    @pytest.mark.asyncio
    async def test_by_grab_source(self, client, library):
        ids, total = await _ids(client, "?source=manual")
        assert ids == ["d2"] and total == 1

    @pytest.mark.asyncio
    async def test_filters_combine(self, client, library):
        _, total = await _ids(client, "?source=auto&status=failed")
        assert total == 0, "d2 failed but was manual; d1 is auto but completed"

    @pytest.mark.asyncio
    async def test_search_combines_with_a_filter(self, client, library):
        ids, _ = await _ids(client, "?q=Oubliette&status=organized")
        assert ids == ["d3"]
