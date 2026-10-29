"""Which Prowlarr categories each format asks for.

Ebook search sent 7020 (Books/EBook) alone. Indexers do not agree on where a
book belongs, so that silently excluded valid releases with no indication
anything had been filtered: measured on the live Prowlarr, IPTorrents does not
declare 7020 at all and had therefore been returning nothing for every ebook
search ever run (ath-66m).

The asymmetry between the two formats is the interesting part and the thing most
likely to be "tidied" by someone later, so it is pinned here with the reason.
"""
import pytest

from app.services.download_clients import PROWLARR_CATEGORIES, prowlarr_search


class TestTheCategoryLists:
    def test_ebook_covers_the_categories_indexers_actually_use(self):
        """7040 Books/Technical is the specific gap: MyAnonamouse files
        non-fiction there, and 'The Mosquito' was invisible without it."""
        ebook = set(PROWLARR_CATEGORIES["ebook"])
        assert {7000, 7020, 7040} <= ebook, (
            "7000 Books, 7020 Books/EBook and 7040 Books/Technical are all needed; "
            "7000 is not a reliable parent — a MyAnonamouse result carried [7040] "
            "with no 7000, so the parent alone does not pick up subcategories"
        )

    def test_audiobook_asks_only_for_3030(self):
        """Deliberate asymmetry, and NOT an oversight.

        Widening audiobook into the book tree raised results from 22 to 37 for
        "Good Omens", but every added item was an ebook — mobi, azw3, epub, pdf —
        and 3 of 15 had no format detectable from the title. rejection_reason only
        rejects a format it can DETECT, so those three would have been live
        candidates to satisfy an audiobook request. 3030 Audio/Audiobook is what
        indexers actually use.
        """
        assert PROWLARR_CATEGORIES["audiobook"] == [3030], (
            "widening this leaks ebooks into audiobook searches — see the comment "
            "on PROWLARR_CATEGORIES before changing it"
        )

    def test_no_audiobook_category_leaks_into_the_ebook_list(self):
        assert 3030 not in PROWLARR_CATEGORIES["ebook"]

    def test_comics_and_magazines_are_not_requested(self):
        """7030 Books/Comics and 7010 Books/Mags are not what this app is for.
        Comics still arrive via 7050 Books/Other on some indexers, where
        allowed_ebook_formats rejects cbz/cbr — but we do not go asking."""
        ebook = set(PROWLARR_CATEGORIES["ebook"])
        assert 7030 not in ebook and 7010 not in ebook


class TestTheyReachTheRequest:
    @pytest.mark.asyncio
    async def test_every_category_is_sent_as_a_repeated_param(self, monkeypatch):
        """Prowlarr takes repeated `categories`, not a comma-joined list. Joining
        them would send one bogus category and match nothing."""
        seen = {}

        class FakeResponse:
            status_code = 200

            def raise_for_status(self):
                return None

            def json(self):
                return []

        class FakeClient:
            def __init__(self, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def get(self, url, params=None, headers=None, **kw):
                seen["url"] = url
                seen["params"] = params
                return FakeResponse()

        monkeypatch.setattr("app.services.download_clients.httpx.AsyncClient", FakeClient)

        await prowlarr_search(
            {"url": "http://prowlarr:9696", "api_key": "k"},
            "Some Book", book_type="ebook",
        )

        cats = [v for k, v in seen["params"] if k == "categories"]
        assert cats == [str(c) for c in PROWLARR_CATEGORIES["ebook"]], (
            f"categories reached Prowlarr as {cats!r}"
        )
        assert ("query", "Some Book") in seen["params"]

    @pytest.mark.asyncio
    async def test_an_unknown_book_type_sends_no_category_filter(self, monkeypatch):
        """Rather than inventing one. No filter is a wide search, which is the
        safer failure than a filter that matches nothing."""
        seen = {}

        class FakeResponse:
            def raise_for_status(self):
                return None

            def json(self):
                return []

        class FakeClient:
            def __init__(self, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def get(self, url, params=None, headers=None, **kw):
                seen["params"] = params
                return FakeResponse()

        monkeypatch.setattr("app.services.download_clients.httpx.AsyncClient", FakeClient)
        await prowlarr_search(
            {"url": "http://p", "api_key": "k"}, "X", book_type="comic",
        )
        assert [v for k, v in seen["params"] if k == "categories"] == []
