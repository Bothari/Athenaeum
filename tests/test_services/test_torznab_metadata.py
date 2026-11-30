"""Matching on what the indexer says a book is, rather than on its filename.

Prowlarr's JSON search model has no field for book metadata, so everything had
to be inferred from the release name. The torznab feed Prowlarr proxies at
/{id}/api does carry it: measured on 100 live MyAnonamouse items, booktitle on
100 and author on 99. Nzb.su supplies neither and its book search is not even
functional, so both paths stay live and the choice is per result.

These tests pin the three halves: the feed parses into the same shape the rest
of the pipeline already consumes, the capability gate decides which indexers are
read that way, and the scorer prefers structured fields while still refusing the
wrong book.
"""
import pytest

from app.services.download_clients import (
    _parse_torznab_feed,
    prowlarr_indexer_has_book_metadata,
    score_metadata,
    score_release,
)


def _feed(items_xml: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0" xmlns:torznab="http://torznab.com/schemas/2015/feed">'
        f"<channel>{items_xml}</channel></rss>"
    )


_ITEM = """
<item>
  <title>Alma Vampires by Elena Armas [ENG / EPUB]</title>
  <guid>https://www.myanonamouse.net/t/1286077</guid>
  <comments>https://www.myanonamouse.net/t/1286077</comments>
  <pubDate>Mon, 30 Nov 2026 07:50:40 -0800</pubDate>
  <size>1288490188</size>
  <link>http://prowlarr:9696/12/download?apikey=k&amp;link=TOKEN</link>
  <prowlarrindexer id="12" type="private">MyAnonamouse</prowlarrindexer>
  <enclosure url="http://prowlarr:9696/12/download?apikey=k&amp;link=TOKEN"
             length="1288490188" type="application/x-bittorrent" />
  <torznab:attr name="category" value="7020" />
  <torznab:attr name="seeders" value="35" />
  <torznab:attr name="author" value="Elena Armas" />
  <torznab:attr name="booktitle" value="Alma Vampires" />
</item>
"""


class TestFeedParsing:
    """The parsed item must be indistinguishable from a JSON one downstream."""

    def test_the_fields_the_pipeline_reads(self):
        item = _parse_torznab_feed(_feed(_ITEM))[0]
        assert item["title"] == "Alma Vampires by Elena Armas [ENG / EPUB]"
        assert item["guid"] == "https://www.myanonamouse.net/t/1286077"
        assert item["downloadUrl"].startswith("http://prowlarr:9696/12/download")
        assert item["infoUrl"] == "https://www.myanonamouse.net/t/1286077"
        assert item["size"] == 1288490188
        assert item["seeders"] == 35
        assert item["indexer"] == "MyAnonamouse"
        assert item["indexerId"] == 12
        # Stored against the download and compared for dedupe, so it has to be
        # a real timestamp rather than the RFC 822 string it arrives as.
        assert item["publishDate"].startswith("2026-11-30T15:50:40")

    def test_protocol_comes_from_the_enclosure(self):
        """A torrent sent to a usenet client is the worst kind of wrong."""
        assert _parse_torznab_feed(_feed(_ITEM))[0]["protocol"] == "torrent"
        nzb = _ITEM.replace("application/x-bittorrent", "application/x-nzb")
        assert _parse_torznab_feed(_feed(nzb))[0]["protocol"] == "usenet"

    def test_the_metadata_is_carried(self):
        item = _parse_torznab_feed(_feed(_ITEM))[0]
        assert item["book_author"] == "Elena Armas"
        assert item["book_title"] == "Alma Vampires"

    def test_an_item_without_metadata_parses_with_empty_fields(self):
        """Nzb.su's items are valid, they just say nothing about books."""
        bare = _ITEM
        for line in ('<torznab:attr name="author" value="Elena Armas" />',
                     '<torznab:attr name="booktitle" value="Alma Vampires" />'):
            bare = bare.replace(line, "")
        item = _parse_torznab_feed(_feed(bare))[0]
        assert item["book_title"] == ""
        assert item["title"], "the release name is still there to fall back on"

    def test_a_malformed_date_does_not_lose_the_item(self):
        broken = _ITEM.replace("Mon, 30 Nov 2026 07:50:40 -0800", "whenever")
        item = _parse_torznab_feed(_feed(broken))[0]
        assert item["guid"], "an unparsable date must not drop a release"
        assert item["age"] == 0

    def test_an_empty_feed_is_not_an_error(self):
        assert _parse_torznab_feed(_feed("")) == []


class TestCapabilityGate:
    """Which indexers get read through the richer feed."""

    @staticmethod
    def _caps(available: str) -> str:
        return (
            '<?xml version="1.0" encoding="UTF-8"?><caps><searching>'
            '<search available="yes" supportedParams="q" />'
            f'<book-search available="{available}" supportedParams="q" />'
            "</searching></caps>"
        )

    @pytest.mark.asyncio
    async def test_an_indexer_claiming_book_search_is_used(self, monkeypatch):
        from app.services import download_clients

        download_clients._BOOK_CAPS_CACHE.clear()
        monkeypatch.setattr(download_clients.httpx, "AsyncClient",
                            _fake_client(self._caps("yes")))
        assert await prowlarr_indexer_has_book_metadata("http://p", "k", 12) is True

    @pytest.mark.asyncio
    async def test_an_indexer_declining_it_is_not(self, monkeypatch):
        from app.services import download_clients

        download_clients._BOOK_CAPS_CACHE.clear()
        monkeypatch.setattr(download_clients.httpx, "AsyncClient",
                            _fake_client(self._caps("no")))
        assert await prowlarr_indexer_has_book_metadata("http://p", "k", 2) is False

    @pytest.mark.asyncio
    async def test_a_caps_failure_falls_back_rather_than_raising(self, monkeypatch):
        """Prowlarr being unreachable must not take the whole poll down."""
        from app.services import download_clients

        download_clients._BOOK_CAPS_CACHE.clear()
        monkeypatch.setattr(download_clients.httpx, "AsyncClient",
                            _fake_client("", boom=True))
        assert await prowlarr_indexer_has_book_metadata("http://p", "k", 2) is False

    @pytest.mark.asyncio
    async def test_the_answer_is_cached(self, monkeypatch):
        """Capabilities change with a Prowlarr upgrade, not between polls."""
        from app.services import download_clients

        download_clients._BOOK_CAPS_CACHE.clear()
        calls = []
        monkeypatch.setattr(download_clients.httpx, "AsyncClient",
                            _fake_client(self._caps("yes"), calls=calls))
        await prowlarr_indexer_has_book_metadata("http://p", "k", 12)
        await prowlarr_indexer_has_book_metadata("http://p", "k", 12)
        assert len(calls) == 1


def _fake_client(text, boom=False, calls=None):
    class _Resp:
        def __init__(self, t):
            self.text = t

        def raise_for_status(self):
            return None

    class _Client:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def get(self, _url, **_kw):
            if calls is not None:
                calls.append(_url)
            if boom:
                raise RuntimeError("prowlarr unreachable")
            return _Resp(text)

    return _Client


class TestStructuredScoring:
    """Clean fields let us be strict, and strictness is the point."""

    def test_an_exact_match_is_certain(self):
        assert score_metadata("The Commander", "Will Wight",
                              "The Commander", "Will Wight") == 100

    def test_a_subtitle_on_the_release_does_not_count_against_it(self):
        """Indexers carry the full title; a request usually holds the short one."""
        assert score_metadata(
            "Money to Burn: The Unvarnished Truth About Leon Black",
            "William D Cohan", "Money to Burn", "William D. Cohan",
        ) == 100

    def test_a_co_authored_book_matches_either_author(self):
        assert score_metadata("Quiet at the End of the World",
                              "Lauren James, Wren James",
                              "Quiet at the End of the World", "Lauren James") == 100

    def test_a_pen_name_matches_on_surname(self):
        assert score_metadata("The City of Brass", "Shannon Chakraborty",
                              "The City of Brass", "S. A. Chakraborty") == 100

    def test_leading_extra_words_are_a_different_book(self):
        """'Call of the Bone Ships' is not 'The Bone Ships', and this is the
        case release-name scoring also caps at 55, so the two paths agree."""
        assert score_metadata("Call of the Bone Ships", "R J Barker",
                              "The Bone Ships", "RJ Barker") <= 55

    def test_a_trailing_extension_is_not_grabbable_unattended(self):
        s = score_metadata("The Bone Ships Wake", "R J Barker",
                           "The Bone Ships", "RJ Barker")
        assert s <= 80, "a sequel must not reach the feed's 85"

    def test_another_book_by_the_same_author_is_declined(self):
        assert score_metadata("The Engineer", "Will Wight",
                              "The Commander", "Will Wight") < 60

    def test_the_same_title_by_someone_else_is_declined(self):
        """The wrong grab structured data is best placed to prevent."""
        assert score_metadata("The Commander", "Someone Else",
                              "The Commander", "Will Wight") <= 55

    def test_reordered_words_are_still_the_same_title(self):
        assert score_metadata("Bone Ships, The", "R J Barker",
                              "The Bone Ships", "RJ Barker") >= 85


class TestScoreReleaseChoosesAPath:
    """One release at a time: rich data when offered, the name when not."""

    def test_metadata_is_preferred_when_present(self):
        """The release name here is deliberately useless; the metadata is not."""
        result = {
            "title": "Will.Wight.-.[The.Last.Horizon.05].-.The.Commander.(epub)",
            "book_title": "The Commander",
            "book_author": "Will Wight",
        }
        assert score_release(result, "The Commander", "Will Wight") == 100

    def test_the_name_is_used_when_metadata_is_absent(self):
        result = {"title": "The Commander by Will Wight [ENG / EPUB]"}
        assert score_release(result, "The Commander", "Will Wight") == 100

    def test_an_empty_metadata_field_does_not_count_as_metadata(self):
        """Nzb.su returns the keys with nothing in them; that is not an answer."""
        result = {
            "title": "The Commander by Will Wight [ENG / EPUB]",
            "book_title": "   ",
            "book_author": "",
        }
        assert score_release(result, "The Commander", "Will Wight") == 100

    def test_metadata_can_decline_what_the_name_would_have_passed(self):
        """The name says the right book; the indexer says otherwise. Believe it."""
        result = {
            "title": "The Commander by Will Wight [ENG / EPUB]",
            "book_title": "The Commander",
            "book_author": "Someone Else Entirely",
        }
        assert score_release(result, "The Commander", "Will Wight") <= 55

    def test_a_shared_first_name_is_not_an_author_match(self):
        """Found on the live feed: 'Martin' as a substring ratio against 'Jean
        Craighead George' scored high enough to put The Moon of the Winter Bird
        at 60 for a request for The Winds of Winter. The surname has to match a
        token of the author field, not the field as a whole."""
        assert score_metadata("The Moon of the Winter Bird", "Jean Craighead George",
                              "The Winds of Winter", "George R.R. Martin") <= 55

    def test_an_unrelated_book_from_a_list_of_authors(self):
        """The other live false positive at 60, same cause."""
        assert score_metadata("A Throne Betrayed", "Julie Kagawa, J T Nicholas",
                              "The Thorn of Emberlain", "Scott Lynch") <= 55


class TestSearchUsesTheSamePaths:
    """A targeted search is the same fan-out as the feed, with search terms.

    Before ath-m5n only the background poll read the richer feed, so a person
    searching by hand - and search-on-request, which is the only targeted search
    a request ever gets - still had everything judged by filename. Verified
    against the live indexer: four queries returned identical guid sets through
    both APIs, so this is the same search with more fields.
    """

    @pytest.fixture(autouse=True)
    def _clear_caps(self):
        from app.services import download_clients

        download_clients._BOOK_CAPS_CACHE.clear()
        yield
        download_clients._BOOK_CAPS_CACHE.clear()

    @pytest.mark.asyncio
    async def test_a_book_aware_indexer_is_queried_through_torznab(self, monkeypatch):
        from app.services import download_clients

        asked: dict = {}

        async def fake_torznab(settings, indexer_id, book_type, limit, query="", timeout=None):
            asked["torznab"] = (indexer_id, query, book_type)
            return [{"title": "x", "book_title": "The Commander", "book_author": "Will Wight"}]

        async def fake_ids(*_a, **_kw):
            return [12]

        download_clients._BOOK_CAPS_CACHE[("http://p", 12)] = True
        monkeypatch.setattr(download_clients, "_torznab_fetch", fake_torznab)
        monkeypatch.setattr(download_clients, "prowlarr_get_indexer_ids_for_tags", fake_ids)

        out = await download_clients.prowlarr_search(
            {"url": "http://p", "api_key": "k", "tags": ["books"]},
            "The Commander Wight", book_type="ebook",
            title="The Commander", author="Will Wight",
        )

        assert asked["torznab"] == (12, "The Commander Wight", "ebook")
        assert out[0]["book_title"] == "The Commander"

    @pytest.mark.asyncio
    async def test_an_indexer_without_metadata_still_uses_the_json_api(self, monkeypatch):
        from app.services import download_clients

        asked: dict = {}

        async def fake_json(settings, book_type, limit, indexer_ids, query="", timeout=None):
            asked["json"] = (tuple(indexer_ids or ()), query)
            return [{"title": "The Commander by Will Wight [ENG / EPUB]"}]

        async def fake_ids(*_a, **_kw):
            return [2]

        download_clients._BOOK_CAPS_CACHE[("http://p", 2)] = False
        monkeypatch.setattr(download_clients, "_json_fetch", fake_json)
        monkeypatch.setattr(download_clients, "prowlarr_get_indexer_ids_for_tags", fake_ids)

        out = await download_clients.prowlarr_search(
            {"url": "http://p", "api_key": "k", "tags": ["books"]},
            "The Commander Wight", book_type="ebook",
            title="The Commander", author="Will Wight",
        )

        assert asked["json"] == ((2,), "The Commander Wight")
        assert out[0]["title"].startswith("The Commander by")

    @pytest.mark.asyncio
    async def test_both_kinds_of_indexer_in_one_search(self, monkeypatch):
        """The live case: metadata from one indexer, filenames from the other,
        ordered together by relevance."""
        from app.services import download_clients

        async def fake_torznab(_s, _iid, _bt, _l, query="", timeout=None):
            return [{"title": "The Bone Ship's Wake by R J Barker [ENG / EPUB]",
                     "book_title": "The Bone Ship's Wake", "book_author": "R J Barker"},
                    {"title": "The Bone Ships by R J Barker [ENG / EPUB]",
                     "book_title": "The Bone Ships", "book_author": "R J Barker"}]

        async def fake_json(_s, _bt, _l, _ids, query="", timeout=None):
            return [{"title": "R.J.Barker.-.[Tide.Child.01].-.The.Bone.Ships.(epub)"}]

        async def fake_ids(*_a, **_kw):
            return [12, 2]

        download_clients._BOOK_CAPS_CACHE[("http://p", 12)] = True
        download_clients._BOOK_CAPS_CACHE[("http://p", 2)] = False
        monkeypatch.setattr(download_clients, "_torznab_fetch", fake_torznab)
        monkeypatch.setattr(download_clients, "_json_fetch", fake_json)
        monkeypatch.setattr(download_clients, "prowlarr_get_indexer_ids_for_tags", fake_ids)

        out = await download_clients.prowlarr_search(
            {"url": "http://p", "api_key": "k", "tags": ["books"]},
            "Bone Ships Barker", book_type="ebook",
            title="The Bone Ships", author="RJ Barker",
        )

        assert len(out) == 3, "every indexer's results are merged"
        # The exact match leads, and it leads because of the metadata.
        assert out[0]["book_title"] == "The Bone Ships"

    @pytest.mark.asyncio
    async def test_one_indexer_failing_does_not_lose_the_search(self, monkeypatch):
        from app.services import download_clients

        async def fake_torznab(*_a, **_kw):
            raise TimeoutError()

        async def fake_json(*_a, **_kw):
            return [{"title": "kept"}]

        async def fake_ids(*_a, **_kw):
            return [12, 2]

        download_clients._BOOK_CAPS_CACHE[("http://p", 12)] = True
        download_clients._BOOK_CAPS_CACHE[("http://p", 2)] = False
        monkeypatch.setattr(download_clients, "_torznab_fetch", fake_torznab)
        monkeypatch.setattr(download_clients, "_json_fetch", fake_json)
        monkeypatch.setattr(download_clients, "prowlarr_get_indexer_ids_for_tags", fake_ids)

        out = await download_clients.prowlarr_search(
            {"url": "http://p", "api_key": "k", "tags": ["books"]}, "q",
        )
        assert [r["title"] for r in out] == ["kept"]

    @pytest.mark.asyncio
    async def test_every_indexer_failing_raises(self, monkeypatch):
        """A search that reached nothing must not look like a search with no hits."""
        from app.services import download_clients

        async def boom(*_a, **_kw):
            raise TimeoutError()

        async def fake_ids(*_a, **_kw):
            return [12]

        download_clients._BOOK_CAPS_CACHE[("http://p", 12)] = True
        monkeypatch.setattr(download_clients, "_torznab_fetch", boom)
        monkeypatch.setattr(download_clients, "prowlarr_get_indexer_ids_for_tags", fake_ids)

        with pytest.raises(TimeoutError):
            await download_clients.prowlarr_search(
                {"url": "http://p", "api_key": "k", "tags": ["books"]}, "q",
            )

    @pytest.mark.asyncio
    async def test_named_indexer_ids_stay_a_single_call(self, monkeypatch):
        """What stops the fan-out recursing: an explicit id list is one call."""
        from app.services import download_clients

        calls = []

        class _Resp:
            def raise_for_status(self):
                return None

            def json(self):
                return [{"title": "one"}]

        class _Client:
            def __init__(self, **_kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return False

            async def get(self, url, **kw):
                calls.append(url)
                return _Resp()

        monkeypatch.setattr(download_clients.httpx, "AsyncClient", _Client)
        out = await download_clients.prowlarr_search(
            {"url": "http://p", "api_key": "k", "tags": ["books"]}, "q", indexer_ids=[12],
        )
        assert [c for c in calls if c.endswith("/api/v1/search")], "the JSON API, once"
        assert len(calls) == 1
        assert out == [{"title": "one"}]


class TestAnExtraWordInAStructuredTitle:
    """A booktitle field holds a title and nothing else.

    Reported from the dogfood UI: 'The Bone Ship's Wake' showed an 82% match for
    a request for 'The Bone Ships'. Two faults behind it - the apostrophe stopped
    the extra word being recognised, and the trailing-extra cap was the release
    name path's lenient 80. There is no '(retail)' or narrator credit in a
    booktitle to excuse an extra word, so here it means a different book.
    """

    def test_the_reported_case_is_declined(self):
        s = score_metadata("The Bone Ship's Wake", "R J Barker",
                           "The Bone Ships", "RJ Barker")
        assert s <= 55, "a sequel must not pass the targeted search's 60 either"

    def test_a_colon_subtitle_is_still_the_same_book(self):
        assert score_metadata("Money to Burn: The Unvarnished Truth About Leon Black",
                              "William D Cohan", "Money to Burn", "William D. Cohan") == 100

    def test_an_or_subtitle_is_still_the_same_book(self):
        """The strictness must not refuse 'Frankenstein, or The Modern
        Prometheus' for a request recorded as 'Frankenstein'."""
        assert score_metadata("Frankenstein, or The Modern Prometheus", "Mary Shelley",
                              "Frankenstein", "Mary Shelley") == 100
