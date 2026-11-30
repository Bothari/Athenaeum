"""The RSS watch: what the feed is allowed to grab, and what it must not.

Re-searching every wanted title on a timer could never answer the only question
that matters for a book that does not exist yet — "has it appeared?" — because a
search can only tell you what an indexer holds right now, and by the next pass a
fresh post is already buried. So the standing mechanism is now an unconstrained
poll of each indexer's recent-items feed, matched locally against every open
request (ath-vdd).

That inversion moves all the risk to the matching. A targeted search is handed
candidates the indexer already believes relate to the query; the feed hands us
whatever was posted, which in a measured snapshot of 450 items included a Windows
11 ISO and several newspaper PDFs, because usenet indexers map loosely into book
categories. A threshold that is safe downstream of a query is not safe here, and
the thing it would do wrong — grab an operating system as an audiobook, at 3am,
unattended — is the reason these tests exist.
"""
from datetime import date, timedelta

import aiosqlite
import pytest

from app.services.auto_search import (
    DEFAULT_MIN_FEED_RELEVANCE,
    RSS_WATCH_CRON,
    migrate_auto_search_cadence,
    run_rss_watch,
    watch_horizon,
)
from app.services.download_clients import prowlarr_recent_feed


# ── Fakes ──────────────────────────────────────────────────────────────────────

class _FakeClient:
    """A download client that accepts everything and remembers what it was given."""

    def __init__(self):
        self.added = []

    async def add(self, url):
        self.added.append(url)
        return f"dl-{len(self.added)}"


def _release(title, *, guid=None, protocol="usenet", seeders=50, size=10_000_000):
    return {
        "title": title,
        "guid": guid or f"guid-{abs(hash(title)) % 10**8}",
        "downloadUrl": f"https://indexer.test/{abs(hash(title)) % 10**8}",
        "protocol": protocol,
        "indexer": "TestIndexer",
        "seeders": seeders,
        "size": size,
        "publishDate": "2026-11-29T00:00:00Z",
    }


SETTINGS = {
    "prowlarr": {"url": "http://prowlarr.test", "api_key": "k"},
    "general": {
        "allowed_audiobook_formats": ["m4b", "mp3"],
        "allowed_ebook_formats": ["epub", "mobi"],
    },
    "auto_search": {"min_seeders": 1, "ranking": [{"criterion": "seeders", "enabled": True}]},
}


def _wire(monkeypatch, feeds, settings=None, client=None):
    """Point the watcher at canned feeds and a fake downloader.

    Returns (client, calls) where calls records each (book_type) the watcher asked
    a feed for, so a test can assert one call per type rather than per request.
    """
    from app.services import auto_search, downloads

    calls = []
    client = client or _FakeClient()

    async def fake_feed(_cfg, book_type, *_a, **_kw):
        calls.append(book_type)
        if isinstance(feeds, Exception):
            raise feeds
        # (items, per-indexer failures) — the watcher reports the second half.
        value = feeds.get(book_type, [])
        if isinstance(value, tuple):
            return list(value[0]), list(value[1])
        return list(value), []

    async def fake_settings():
        return settings if settings is not None else SETTINGS

    monkeypatch.setattr(auto_search, "prowlarr_feed_by_indexer", fake_feed)
    monkeypatch.setattr(auto_search, "get_settings", fake_settings)
    monkeypatch.setattr(downloads, "select_client", lambda *_a, **_k: (client, "sabnzbd"))
    return client, calls


async def _seed_request(db, *, rid="r1", title="Trading in Danger", author="Elizabeth Moon",
                        book_type="ebook", status="requested", search_count=0,
                        release_date=None):
    await db.execute(
        "INSERT OR IGNORE INTO books (id, title, release_date, created_at, updated_at)"
        " VALUES (?,?,?,'t','t')",
        (f"b-{rid}", title, release_date),
    )
    # authors.name is unique, and several requests in one test can share an
    # author, so resolve rather than assume.
    await db.execute(
        "INSERT OR IGNORE INTO authors (id, name, created_at, updated_at) VALUES (?,?,'t','t')",
        (f"a-{rid}", author),
    )
    author_id = (await (await db.execute(
        "SELECT id FROM authors WHERE name = ?", (author,)
    )).fetchone())[0]
    await db.execute(
        "INSERT INTO book_authors (id, book_id, author_id, author_position, created_at)"
        " VALUES (?,?,?,0,'t')",
        (f"ba-{rid}", f"b-{rid}", author_id),
    )
    await db.execute(
        """INSERT INTO requests (id, book_id, type, status, search_count, created_at, updated_at)
           VALUES (?,?,?,?,?,'t','t')""",
        (rid, f"b-{rid}", book_type, status, search_count),
    )
    await db.commit()


# ── The feed fetch ─────────────────────────────────────────────────────────────

class TestFeedFetch:
    """prowlarr_recent_feed is an ordinary search with no search terms."""

    @pytest.mark.asyncio
    async def test_sends_an_empty_query_and_the_feed_limit(self, monkeypatch):
        from app.services import download_clients

        seen = {}

        async def fake_search(_settings, query, book_type="", limit=50, **_kw):
            seen.update(query=query, book_type=book_type, limit=limit)
            return []

        monkeypatch.setattr(download_clients, "prowlarr_search", fake_search)
        await prowlarr_recent_feed({"url": "u", "api_key": "k"}, "audiobook")

        # An empty query is the whole mechanism: Prowlarr answers it with each
        # indexer's recent items rather than treating it as a failed search.
        assert seen["query"] == ""
        assert seen["book_type"] == "audiobook"
        assert seen["limit"] == download_clients.PROWLARR_FEED_LIMIT

    @pytest.mark.asyncio
    async def test_a_400_about_unavailable_indexers_is_translated(self, monkeypatch):
        import httpx

        from app.services import download_clients
        from app.services.download_clients import ProwlarrIndexersUnavailable

        async def fake_search(*_a, **_kw):
            request = httpx.Request("GET", "http://prowlarr.test/api/v1/search")
            response = httpx.Response(
                400, request=request,
                json={"message": "Search failed due to all selected indexers being unavailable"},
            )
            raise httpx.HTTPStatusError("400", request=request, response=response)

        monkeypatch.setattr(download_clients, "prowlarr_search", fake_search)
        with pytest.raises(ProwlarrIndexersUnavailable):
            await prowlarr_recent_feed({"url": "u", "api_key": "k"}, "ebook")

    @pytest.mark.asyncio
    async def test_an_unrelated_http_error_is_not_swallowed(self, monkeypatch):
        import httpx

        from app.services import download_clients

        async def fake_search(*_a, **_kw):
            request = httpx.Request("GET", "http://prowlarr.test/api/v1/search")
            response = httpx.Response(500, request=request, text="boom")
            raise httpx.HTTPStatusError("500", request=request, response=response)

        monkeypatch.setattr(download_clients, "prowlarr_search", fake_search)
        with pytest.raises(httpx.HTTPStatusError):
            await prowlarr_recent_feed({"url": "u", "api_key": "k"}, "ebook")

    @pytest.mark.asyncio
    async def test_newest_first_with_undated_items_last(self, monkeypatch):
        from app.services import download_clients

        async def fake_search(*_a, **_kw):
            return [
                {"title": "old", "publishDate": "2026-11-01T00:00:00Z"},
                {"title": "undated"},
                {"title": "new", "publishDate": "2026-11-29T00:00:00Z"},
            ]

        monkeypatch.setattr(download_clients, "prowlarr_search", fake_search)
        feed = await prowlarr_recent_feed({"url": "u", "api_key": "k"}, "ebook")

        # Prowlarr returns indexers in whatever order they answer, so the caller
        # cannot assume recency. An undated item sorts last but is NOT dropped —
        # it is still a candidate.
        assert [i["title"] for i in feed] == ["new", "old", "undated"]


class TestPerIndexerFetch:
    """One call per indexer, so the slowest cannot decide the whole poll.

    Measured on the live Prowlarr: MyAnonamouse answers an empty-query feed in a
    median 17s and a p90 of 47s, while every other indexer answers under 2.5s.
    With a single combined call and a 30s timeout, 11 of 28 real calls lost the
    whole book type - including the fast indexer's items.
    """

    @pytest.mark.asyncio
    async def test_each_tagged_indexer_is_fetched_separately(self, monkeypatch):
        from app.services import download_clients

        asked = []

        async def fake_search(_s, _q, book_type="", limit=50, indexer_ids=None, timeout=None, **_kw):
            asked.append((tuple(indexer_ids or ()), timeout))
            return [{"title": f"from {indexer_ids}", "publishDate": "2026-11-01T00:00:00Z"}]

        async def fake_ids(*_a, **_kw):
            return [12, 2]

        monkeypatch.setattr(download_clients, "prowlarr_search", fake_search)
        monkeypatch.setattr(download_clients, "prowlarr_get_indexer_ids_for_tags", fake_ids)
        # No capability lookup over the wire: these tests are about the fan-out,
        # and an indexer with no book metadata is the JSON path they assert on.
        for iid in (12, 2):
            download_clients._BOOK_CAPS_CACHE[("u", iid)] = False

        items, failures = await download_clients.prowlarr_feed_by_indexer(
            {"url": "u", "api_key": "k", "tags": ["books"]}, "ebook"
        )

        assert sorted(a[0] for a in asked) == [(2,), (12,)]
        assert failures == []
        assert len(items) == 2, "both indexers' items are merged"
        # Nobody is waiting on a background poll, and the slow indexer needs it.
        assert all(a[1] == download_clients.PROWLARR_FEED_TIMEOUT for a in asked)
        assert download_clients.PROWLARR_FEED_TIMEOUT >= 60

    @pytest.mark.asyncio
    async def test_one_slow_indexer_does_not_lose_the_other(self, monkeypatch):
        """The failure this was built for: a timeout on one indexer only."""
        import httpx

        from app.services import download_clients

        async def fake_search(_s, _q, indexer_ids=None, **_kw):
            if indexer_ids == [12]:
                raise httpx.ReadTimeout("")
            return [{"title": "kept", "publishDate": "2026-11-01T00:00:00Z"}]

        async def fake_ids(*_a, **_kw):
            return [12, 2]

        monkeypatch.setattr(download_clients, "prowlarr_search", fake_search)
        monkeypatch.setattr(download_clients, "prowlarr_get_indexer_ids_for_tags", fake_ids)
        # No capability lookup over the wire: these tests are about the fan-out,
        # and an indexer with no book metadata is the JSON path they assert on.
        for iid in (12, 2):
            download_clients._BOOK_CAPS_CACHE[("u", iid)] = False

        items, failures = await download_clients.prowlarr_feed_by_indexer(
            {"url": "u", "api_key": "k", "tags": ["books"]}, "ebook"
        )

        assert [i["title"] for i in items] == ["kept"]
        assert len(failures) == 1
        # A timeout's str() is empty, so the type is the only description there is.
        assert "indexer 12" in failures[0] and "ReadTimeout" in failures[0]

    @pytest.mark.asyncio
    async def test_every_indexer_failing_still_raises(self, monkeypatch):
        """Reporting a quiet day when nothing was fetched is the one lie to refuse."""
        import httpx

        from app.services import download_clients

        async def fake_search(*_a, **_kw):
            raise httpx.ReadTimeout("")

        async def fake_ids(*_a, **_kw):
            return [12, 2]

        monkeypatch.setattr(download_clients, "prowlarr_search", fake_search)
        monkeypatch.setattr(download_clients, "prowlarr_get_indexer_ids_for_tags", fake_ids)
        # No capability lookup over the wire: these tests are about the fan-out,
        # and an indexer with no book metadata is the JSON path they assert on.
        for iid in (12, 2):
            download_clients._BOOK_CAPS_CACHE[("u", iid)] = False

        with pytest.raises(httpx.ReadTimeout):
            await download_clients.prowlarr_feed_by_indexer(
                {"url": "u", "api_key": "k", "tags": ["books"]}, "ebook"
            )

    @pytest.mark.asyncio
    async def test_no_tags_configured_stays_one_call(self, monkeypatch):
        """With no tag filter there are no ids to fan out over."""
        from app.services import download_clients

        calls = []

        async def fake_search(_s, _q, indexer_ids=None, **_kw):
            calls.append(indexer_ids)
            return []

        monkeypatch.setattr(download_clients, "prowlarr_search", fake_search)
        await download_clients.prowlarr_feed_by_indexer({"url": "u", "api_key": "k"}, "ebook")
        assert calls == [None], "one combined call, every indexer, as before"


class TestIncompleteFeedIsVisible:
    """A feed missing an indexer must not read as a quiet day."""

    @pytest.mark.asyncio
    async def test_the_result_names_the_indexer_that_failed(self, db_path, monkeypatch):
        async with aiosqlite.connect(db_path) as db:
            await _seed_request(db)

        _wire(monkeypatch, {"ebook": ([_release("something unrelated")],
                                      ["indexer 12: ReadTimeout"])})
        await run_rss_watch()

        async with aiosqlite.connect(db_path) as db:
            row = await (await db.execute(
                "SELECT last_result FROM task_state WHERE task='auto_search'"
            )).fetchone()
        result = row[0]
        assert "nothing matched" in result
        assert "indexer 12" in result, "a blind spot must be named, not implied"
        assert "ReadTimeout" in result


# ── Matching ───────────────────────────────────────────────────────────────────

class TestWhatTheFeedGrabs:

    @pytest.mark.asyncio
    async def test_grabs_an_exact_match_and_records_it_as_an_rss_grab(self, db_path, monkeypatch):
        async with aiosqlite.connect(db_path) as db:
            await _seed_request(db)

        client, _ = _wire(monkeypatch, {"ebook": [
            _release("Trading in Danger - Elizabeth Moon [epub]"),
        ]})
        await run_rss_watch()

        async with aiosqlite.connect(db_path) as db:
            db.row_factory = aiosqlite.Row
            dl = await (await db.execute(
                "SELECT title, grab_source, relevance_score, request_id FROM downloads"
            )).fetchall()
            req = await (await db.execute("SELECT status FROM requests WHERE id='r1'")).fetchone()

        assert len(dl) == 1, "the matching release should have been grabbed"
        # grab_source is the only thing distinguishing this from an auto-search
        # grab, and it is what makes a bad automatic grab traceable to the
        # threshold that allowed it rather than guessed at.
        assert dl[0]["grab_source"] == "rss"
        assert dl[0]["relevance_score"] >= DEFAULT_MIN_FEED_RELEVANCE
        assert req["status"] == "snatched"
        assert len(client.added) == 1

    @pytest.mark.asyncio
    async def test_noise_in_the_feed_is_not_grabbed(self, db_path, monkeypatch):
        """The measured failure mode: an ISO and a newspaper under book categories."""
        async with aiosqlite.connect(db_path) as db:
            await _seed_request(db)

        client, _ = _wire(monkeypatch, {"ebook": [
            _release("Windows 11 Pro 24H2 x64 Multilingual"),
            _release("The Times - 29 November 2026 [pdf]"),
            _release("Danger Close - Someone Else [epub]"),
            _release("Trading Places - Other Author [epub]"),
        ]})
        await run_rss_watch()

        async with aiosqlite.connect(db_path) as db:
            count = (await (await db.execute("SELECT COUNT(*) FROM downloads")).fetchone())[0]
            req = await (await db.execute("SELECT status FROM requests WHERE id='r1'")).fetchone()

        assert count == 0, "nothing in this feed is the requested book"
        assert req[0] == "requested"
        assert client.added == []

    @pytest.mark.asyncio
    async def test_the_default_threshold_declines_a_release_with_no_author(
        self, db_path, monkeypatch
    ):
        """What 85 actually costs, measured rather than assumed.

        The feed noise that motivated a strict threshold scores 27-40, so it is
        rejected at any threshold worth having and proves nothing about this
        number. The case the number really decides is a release with the right
        title and no author — "Trading in Danger [epub]" scores 77. At the
        targeted-search threshold of 60 it would be grabbed; at 85 it is not.

        That is a deliberate false negative. Unattended, against an unconstrained
        feed, a title-only match is also what a different book of the same name
        looks like, and the targeted search will still find this release the
        moment anyone asks. The cost is a slower catch; the alternative risks a
        wrong book filed under a right one, which is far more work to undo.
        """
        async with aiosqlite.connect(db_path) as db:
            await _seed_request(db)

        title_only = [_release("Trading in Danger [epub]")]
        client, _ = _wire(monkeypatch, {"ebook": title_only})
        await run_rss_watch()
        assert client.added == [], "77 is below the default of 85"

        # And it is the threshold doing the work, not the matching: the same
        # release is taken once an install says it wants that.
        relaxed = {**SETTINGS, "auto_search": {**SETTINGS["auto_search"], "min_feed_relevance": 60}}
        client, _ = _wire(monkeypatch, {"ebook": title_only}, settings=relaxed)
        await run_rss_watch()
        assert len(client.added) == 1

    @pytest.mark.asyncio
    async def test_nothing_matching_writes_no_request_events(self, db_path, monkeypatch):
        """Silence is required, not incidental.

        An event per wanted request per poll is thousands of rows a week all
        saying "the feed did not contain this book", which is the normal case and
        would bury the events that mean something.
        """
        async with aiosqlite.connect(db_path) as db:
            await _seed_request(db)

        _wire(monkeypatch, {"ebook": [_release("Something Unrelated [epub]")]})
        await run_rss_watch()

        async with aiosqlite.connect(db_path) as db:
            events = (await (await db.execute(
                "SELECT COUNT(*) FROM request_events WHERE request_id='r1'"
            )).fetchone())[0]
        assert events == 0

    @pytest.mark.asyncio
    async def test_a_release_that_already_failed_is_not_grabbed_again(self, db_path, monkeypatch):
        """A failed request stays eligible, so without this it retries forever."""
        async with aiosqlite.connect(db_path) as db:
            await _seed_request(db, status="failed")
            await db.execute(
                """INSERT INTO downloads
                     (id, kind, request_id, book_id, type, title, guid, status,
                      grabbed_at, updated_at)
                   VALUES ('d-old','request','r1','b-r1','ebook','Trading in Danger epub',
                           'guid-bad','failed','2026-01-01T00:00:00','t')"""
            )
            await db.commit()

        client, _ = _wire(monkeypatch, {"ebook": [
            _release("Trading in Danger - Elizabeth Moon [epub]", guid="guid-bad"),
        ]})
        await run_rss_watch()

        assert client.added == [], "the guid that already failed must not be re-grabbed"

    @pytest.mark.asyncio
    async def test_one_release_is_not_handed_to_two_requests(self, db_path, monkeypatch):
        """Two requests can score the same feed item highly; only one may have it."""
        async with aiosqlite.connect(db_path) as db:
            # The same book wanted twice, which a duplicate book row produces.
            await _seed_request(db, rid="r1")
            await _seed_request(db, rid="r2")

        client, _ = _wire(monkeypatch, {"ebook": [
            _release("Trading in Danger - Elizabeth Moon [epub]", guid="guid-one"),
        ]})
        await run_rss_watch()

        assert len(client.added) == 1, "the release must not be grabbed twice in one pass"

    @pytest.mark.asyncio
    async def test_one_feed_call_per_book_type_not_per_request(self, db_path, monkeypatch):
        """The saving that makes a 30-minute cadence cheaper than a 6-hourly search."""
        async with aiosqlite.connect(db_path) as db:
            await _seed_request(db, rid="r1", title="Trading in Danger", book_type="ebook")
            await _seed_request(db, rid="r2", title="Marque and Reprisal", book_type="ebook")
            await _seed_request(db, rid="r3", title="Engaging the Enemy", book_type="audiobook")

        _, calls = _wire(monkeypatch, {"ebook": [], "audiobook": []})
        await run_rss_watch()

        assert sorted(calls) == ["audiobook", "ebook"]

    @pytest.mark.asyncio
    async def test_a_request_is_never_abandoned_for_having_been_searched_often(
        self, db_path, monkeypatch
    ):
        """search_count is history now, not a gate — the whole point of ath-vdd."""
        async with aiosqlite.connect(db_path) as db:
            await _seed_request(db, search_count=999)

        client, _ = _wire(monkeypatch, {"ebook": [
            _release("Trading in Danger - Elizabeth Moon [epub]"),
        ]})
        await run_rss_watch()

        assert len(client.added) == 1, "a long-wanted request is still watched"

    @pytest.mark.asyncio
    async def test_an_unreleased_book_is_not_grabbed(self, db_path, monkeypatch):
        async with aiosqlite.connect(db_path) as db:
            await _seed_request(db, release_date="2099-01-01")

        client, calls = _wire(monkeypatch, {"ebook": [
            _release("Trading in Danger - Elizabeth Moon [epub]"),
        ]})
        await run_rss_watch()

        # Not yet published means anything claiming to be it is mislabelled at
        # best. The targeted search already declines these; the feed agrees, so
        # the two mechanisms cannot disagree about what is wanted.
        assert client.added == []
        assert calls == [], "no request is eligible, so no feed should be fetched"

    @pytest.mark.asyncio
    async def test_a_book_due_inside_the_lead_is_watched_before_release(self, db_path, monkeypatch):
        """The whole point of the lead: indexers post a release weeks early.

        Measured on the live indexers, a December title was on them in September.
        The feed window is 100 items per indexer, so a book first watched on its
        release day has already scrolled past.
        """
        due = (date.today() + timedelta(days=3)).isoformat()
        async with aiosqlite.connect(db_path) as db:
            await _seed_request(db, release_date=due)

        client, _ = _wire(monkeypatch, {"ebook": [
            _release("Trading in Danger - Elizabeth Moon [epub]"),
        ]})
        await run_rss_watch()

        assert len(client.added) == 1, "a book due inside the lead must be watched"

    @pytest.mark.asyncio
    async def test_a_book_just_beyond_the_lead_is_not_watched(self, db_path, monkeypatch):
        """The boundary is a date, so pin both sides of it."""
        due = (date.today() + timedelta(days=8)).isoformat()
        async with aiosqlite.connect(db_path) as db:
            await _seed_request(db, release_date=due)

        client, calls = _wire(monkeypatch, {"ebook": [
            _release("Trading in Danger - Elizabeth Moon [epub]"),
        ]})
        await run_rss_watch()

        assert client.added == []
        assert calls == [], "nothing eligible, so no feed should be fetched"

    @pytest.mark.asyncio
    async def test_the_lead_is_configurable(self, db_path, monkeypatch):
        """A longer lead reaches a book the default would not."""
        due = (date.today() + timedelta(days=40)).isoformat()
        async with aiosqlite.connect(db_path) as db:
            await _seed_request(db, release_date=due)

        settings = {**SETTINGS, "auto_search": {**SETTINGS["auto_search"], "watch_lead_days": 60}}
        client, _ = _wire(monkeypatch, {"ebook": [
            _release("Trading in Danger - Elizabeth Moon [epub]"),
        ]}, settings=settings)
        await run_rss_watch()

        assert len(client.added) == 1


class TestWatchHorizon:
    """watch_horizon turns the setting into a date, and must never throw."""

    def test_default_is_a_week(self):
        assert watch_horizon({}) == (date.today() + timedelta(days=7)).isoformat()

    def test_zero_means_release_day(self):
        assert watch_horizon({"watch_lead_days": 0}) == date.today().isoformat()

    @pytest.mark.parametrize("value", [None, "", "soon", -5, 3.7])
    def test_nonsense_never_throws(self, value):
        """Settings are user-editable YAML, and the scheduler must survive them.

        A negative lead would mean "watch only after release", which is not a
        thing anyone can usefully ask for, so it floors at the release date.
        """
        got = watch_horizon({"watch_lead_days": value})
        assert got >= date.today().isoformat()


class TestTaskState:
    """The task reports what it did, because 'nothing happened' has three causes."""

    @pytest.mark.asyncio
    async def test_unconfigured_prowlarr_says_so(self, db_path, monkeypatch):
        async with aiosqlite.connect(db_path) as db:
            await _seed_request(db)

        _wire(monkeypatch, {}, settings={"prowlarr": {}, "general": {}, "auto_search": {}})
        await run_rss_watch()

        async with aiosqlite.connect(db_path) as db:
            row = await (await db.execute(
                "SELECT running, last_result FROM task_state WHERE task='auto_search'"
            )).fetchone()
        assert row[0] == 0
        assert "not configured" in row[1]

    @pytest.mark.asyncio
    async def test_a_failed_feed_fetch_is_not_reported_as_a_quiet_day(self, db_path, monkeypatch):
        async with aiosqlite.connect(db_path) as db:
            await _seed_request(db)

        _wire(monkeypatch, RuntimeError("prowlarr exploded"))
        await run_rss_watch()

        async with aiosqlite.connect(db_path) as db:
            row = await (await db.execute(
                "SELECT last_result FROM task_state WHERE task='auto_search'"
            )).fetchone()
        # "the feeds were empty" and "we never got the feeds" look identical from
        # the outside and need different responses from the user.
        assert "failed" in row[0]

    @pytest.mark.asyncio
    async def test_indexers_in_prowlarr_backoff_are_named_as_the_cause(
        self, db_path, monkeypatch
    ):
        """Seen live: MyAnonamouse sat disabled for hours after its session expired.

        Prowlarr answers 400 "all selected indexers being unavailable" rather than
        an empty feed, and the fix is on its side of the line, so the task must say
        so instead of reporting a generic fetch failure.
        """
        from app.services.download_clients import ProwlarrIndexersUnavailable

        async with aiosqlite.connect(db_path) as db:
            await _seed_request(db)

        _wire(monkeypatch, ProwlarrIndexersUnavailable(
            "every indexer Prowlarr would search is currently disabled"
        ))
        await run_rss_watch()

        async with aiosqlite.connect(db_path) as db:
            row = await (await db.execute(
                "SELECT last_result FROM task_state WHERE task='auto_search'"
            )).fetchone()
        assert "disabled" in row[0]

    @pytest.mark.asyncio
    async def test_a_grab_is_counted_in_the_result(self, db_path, monkeypatch):
        async with aiosqlite.connect(db_path) as db:
            await _seed_request(db)

        _wire(monkeypatch, {"ebook": [_release("Trading in Danger - Elizabeth Moon [epub]")]})
        await run_rss_watch()

        async with aiosqlite.connect(db_path) as db:
            row = await (await db.execute(
                "SELECT last_result FROM task_state WHERE task='auto_search'"
            )).fetchone()
        assert "1 snatched" in row[0]


# ── Cadence migration ──────────────────────────────────────────────────────────

class TestCadenceMigration:
    """An existing install's cron was tuned for a mechanism that no longer exists."""

    @staticmethod
    def _wire_settings(monkeypatch, stored):
        from app.services import auto_search

        state = {"schedule": {"auto_search": stored}}
        saved = {}

        async def fake_get():
            return state

        async def fake_save(partial):
            saved.update(partial)
            state["schedule"].update(partial.get("schedule", {}))

        monkeypatch.setattr(auto_search, "get_settings", fake_get)
        monkeypatch.setattr(auto_search, "save_settings", fake_save)
        return saved

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stored", [
        "0 */6 * * *",      # the old shipped default
        "5 */4 * * * ",     # what prod actually had, trailing space included
        "0 3 * * *",        # once a day
    ])
    async def test_a_cron_coarser_than_hourly_is_re_paced(self, monkeypatch, stored):
        saved = self._wire_settings(monkeypatch, stored)
        assert await migrate_auto_search_cadence() == RSS_WATCH_CRON
        assert saved["schedule"]["auto_search"] == RSS_WATCH_CRON

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stored", [
        "",                 # blank means disabled, and that is a choice (ath-w03)
        "*/15 * * * *",     # already feed-shaped
        "*/30 * * * *",     # already migrated — so this is idempotent
        "0 * * * *",        # hourly, within the range *arrs use
        "nonsense",         # not a cron at all; leave it to the cron parser
    ])
    async def test_a_deliberate_cadence_is_left_alone(self, monkeypatch, stored):
        saved = self._wire_settings(monkeypatch, stored)
        assert await migrate_auto_search_cadence() is None
        assert saved == {}
