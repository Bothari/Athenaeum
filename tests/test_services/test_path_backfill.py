"""Backfilling organized_path, and migrating separate_type_dirs into a template.

Migration 19 records where files went, but only for books organized from then on,
which left every pre-existing row NULL — so the whole existing library could still
only be located by guessing, which is what breaks delete and replace when a layout
changes (ath-fxx).

The prefix is SEARCHED, never inferred from the format. ABS reads a mergerfs union
whose branches are the prefix directories merged at the same relative path, so a
file's branch is invisible to ABS and nothing holds an ebook on the ebook branch:
an earlier script wrote 13 of them onto the audiobook branch, and there is a third
directory at that level besides the two prefixes.
"""
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.services.path_backfill import (
    backfill_organized_paths,
    migrate_type_dirs_to_template,
)

NOW = datetime.now(timezone.utc).isoformat()


@pytest.fixture
def library(tmp_path):
    """An output root with three prefix directories, as on prod."""
    for p in ("Audiobooks", "Ebooks", "Spicy"):
        (tmp_path / p).mkdir()
    return tmp_path


def _place(root, prefix, rel, filename):
    d = root / prefix / rel
    d.mkdir(parents=True, exist_ok=True)
    (d / filename).write_bytes(b"x")
    return d


async def _seed(book_id, title, author, fmt, abs_id=None, path=None):
    from app.database import get_db

    async with get_db() as db:
        await db.execute(
            "INSERT OR IGNORE INTO books (id,title,created_at,updated_at) VALUES (?,?,?,?)",
            (book_id, title, NOW, NOW))
        aid = f"au-{book_id}"
        await db.execute(
            "INSERT OR IGNORE INTO authors (id,name,created_at,updated_at) VALUES (?,?,?,?)",
            (aid, author, NOW, NOW))
        await db.execute(
            "INSERT OR IGNORE INTO book_authors (book_id,author_id,author_position,created_at)"
            " VALUES (?,?,0,?)", (book_id, aid, NOW))
        await db.execute(
            "INSERT INTO book_formats (id,book_id,type,narrator,abs_id,organized_path,"
            " created_at,updated_at) VALUES (?,?,?,'',?,?,?,?)",
            (f"bf-{book_id}-{fmt}", book_id, fmt, abs_id, path, NOW, NOW))
        await db.commit()


async def _settings(output_dir, monkeypatch, settings_home=None, **general):
    """settings.yaml deliberately lives OUTSIDE output_dir: one test points
    output_dir at a path that does not exist, and the config file must still be
    writable there."""
    import tempfile

    from app import settings as settings_module

    home = settings_home or tempfile.mkdtemp()
    monkeypatch.setattr(settings_module, "SETTINGS_PATH", str(Path(home) / "settings.yaml"))
    from app.settings import save_settings

    await save_settings({"general": {"output_dir": str(output_dir), **general}})


async def _recorded(fmt_id):
    from app.database import get_db

    async with get_db() as db:
        row = await (await db.execute(
            "SELECT organized_path FROM book_formats WHERE id=?", (fmt_id,))).fetchone()
    return row["organized_path"]


class TestBackfill:
    @pytest.mark.asyncio
    async def test_it_finds_a_book_under_the_matching_prefix(self, db_path, library, monkeypatch):
        await _settings(library, monkeypatch)
        d = _place(library, "Audiobooks", "Terry Pratchett/Good Omens", "book.m4b")
        await _seed("bk1", "Good Omens", "Terry Pratchett", "audiobook")

        res = await backfill_organized_paths()

        assert res["located"] == 1
        assert await _recorded("bf-bk1-audiobook") == str(d)

    @pytest.mark.asyncio
    async def test_it_finds_an_ebook_on_the_audiobook_branch(self, db_path, library, monkeypatch):
        """The 13 real cases. Inferring the prefix from the format would miss these
        entirely, and they are invisible to ABS either way."""
        await _settings(library, monkeypatch)
        d = _place(library, "Audiobooks", "Jim Butcher/Battle Ground", "bg.epub")
        await _seed("bk2", "Battle Ground", "Jim Butcher", "ebook")

        res = await backfill_organized_paths()

        assert res["located"] == 1
        assert await _recorded("bf-bk2-ebook") == str(d)

    @pytest.mark.asyncio
    async def test_it_searches_prefixes_it_was_never_told_about(self, db_path, library, monkeypatch):
        """"Spicy" is a real third directory at that level. Any design that
        enumerates Audiobooks and Ebooks is already wrong."""
        await _settings(library, monkeypatch)
        d = _place(library, "Spicy", "Some Author/Some Book", "x.m4b")
        await _seed("bk3", "Some Book", "Some Author", "audiobook")

        await backfill_organized_paths()
        assert await _recorded("bf-bk3-audiobook") == str(d)

    @pytest.mark.asyncio
    async def test_a_format_with_no_media_is_not_recorded(self, db_path, library, monkeypatch):
        """A directory holding only a sidecar is not evidence the book is there."""
        await _settings(library, monkeypatch)
        d = library / "Ebooks" / "A B/C D"
        d.mkdir(parents=True)
        (d / "metadata.opf").write_bytes(b"x")
        await _seed("bk4", "C D", "A B", "ebook")

        res = await backfill_organized_paths()
        assert res["unlocatable"] == 1
        assert await _recorded("bf-bk4-ebook") is None

    @pytest.mark.asyncio
    async def test_the_wrong_format_in_the_right_place_is_not_recorded(
        self, db_path, library, monkeypatch
    ):
        """An audiobook request must not latch onto the epub sitting beside it."""
        await _settings(library, monkeypatch)
        _place(library, "Ebooks", "A B/C D", "c.epub")
        await _seed("bk5", "C D", "A B", "audiobook")

        res = await backfill_organized_paths()
        assert res["unlocatable"] == 1
        assert await _recorded("bf-bk5-audiobook") is None

    @pytest.mark.asyncio
    async def test_two_prefixes_holding_the_same_format_is_ambiguous(
        self, db_path, library, monkeypatch
    ):
        """Picking a winner would be a guess. The user should see this instead."""
        await _settings(library, monkeypatch)
        _place(library, "Audiobooks", "A B/C D", "x.epub")
        _place(library, "Ebooks", "A B/C D", "x.epub")
        await _seed("bk6", "C D", "A B", "ebook")

        res = await backfill_organized_paths()
        assert res["ambiguous"] == 1
        assert await _recorded("bf-bk6-ebook") is None

    @pytest.mark.asyncio
    async def test_it_leaves_an_already_recorded_row_alone(self, db_path, library, monkeypatch):
        """Idempotence, and the reason it is safe to run on every startup."""
        await _settings(library, monkeypatch)
        _place(library, "Audiobooks", "A B/C D", "x.m4b")
        await _seed("bk7", "C D", "A B", "audiobook", path="/somewhere/else")

        res = await backfill_organized_paths()
        assert res["total"] == 0, "a recorded row must not be revisited"
        assert await _recorded("bf-bk7-audiobook") == "/somewhere/else"

    @pytest.mark.asyncio
    async def test_a_missing_output_dir_does_not_record_anything(
        self, db_path, tmp_path, monkeypatch
    ):
        """A mount that has not come up must not be read as an empty library."""
        await _settings(tmp_path / "gone", monkeypatch)
        await _seed("bk8", "C D", "A B", "audiobook")

        res = await backfill_organized_paths()
        assert res["located"] == 0
        assert await _recorded("bf-bk8-audiobook") is None

    @pytest.mark.asyncio
    async def test_abs_rel_path_rescues_what_derivation_cannot(
        self, db_path, library, monkeypatch
    ):
        """The folder on disk is "Binti: The Night Masquerade" — with a colon,
        which _sanitise_path_component strips, so derivation can never reproduce
        that path. ABS reports the real name."""
        await _settings(library, monkeypatch)
        from app.settings import save_settings
        await save_settings({"audiobookshelf": {"url": "http://abs", "api_key": "k"}})

        d = _place(library, "Audiobooks",
                   "Nnedi Okorafor/Binti: The Night Masquerade", "x.m4b")
        await _seed("bk9", "Binti: The Night Masquerade", "Nnedi Okorafor",
                    "audiobook", abs_id="abs-9")

        async def fake_item(self, item_id):
            assert item_id == "abs-9"
            return "Nnedi Okorafor/Binti: The Night Masquerade"

        monkeypatch.setattr(
            "app.services.audiobookshelf.AudiobookshelfService.get_item_rel_path", fake_item)

        res = await backfill_organized_paths()
        assert res["located"] == 1
        assert await _recorded("bf-bk9-audiobook") == str(d)

    @pytest.mark.asyncio
    async def test_abs_is_not_consulted_when_derivation_already_worked(
        self, db_path, library, monkeypatch
    ):
        """One HTTP call per row would be thousands of them for no gain."""
        await _settings(library, monkeypatch)
        _place(library, "Audiobooks", "A B/C D", "x.m4b")
        await _seed("bk10", "C D", "A B", "audiobook", abs_id="abs-10")

        called = []

        async def fake_item(self, item_id):
            called.append(item_id)
            return None

        monkeypatch.setattr(
            "app.services.audiobookshelf.AudiobookshelfService.get_item_rel_path", fake_item)

        await backfill_organized_paths()
        assert called == [], "ABS was consulted despite the offline guess succeeding"


class TestSettingsMigration:
    @pytest.mark.asyncio
    async def test_separate_type_dirs_becomes_a_type_directory_template(
        self, db_path, tmp_path, monkeypatch
    ):
        await _settings(tmp_path, monkeypatch, separate_type_dirs=True,
                        audiobook_prefix="Audiobooks", ebook_prefix="Ebooks")

        written = await migrate_type_dirs_to_template()

        from app.settings import get_settings
        general = (await get_settings())["general"]
        assert written == "{type_directory}/{author}/{title}"
        assert general["organize_path_template"] == written
        assert general["separate_type_dirs"] is False, (
            "leaving this on would double the folder, which the settings route refuses"
        )

    @pytest.mark.asyncio
    async def test_the_prefixes_are_kept(self, db_path, tmp_path, monkeypatch):
        """{type_directory} READS them. They are the source of the folder name,
        not legacy settings to be cleaned up."""
        await _settings(tmp_path, monkeypatch, separate_type_dirs=True,
                        audiobook_prefix="Audiobooks", ebook_prefix="Ebooks")
        await migrate_type_dirs_to_template()

        from app.settings import get_settings
        general = (await get_settings())["general"]
        assert general["audiobook_prefix"] == "Audiobooks"
        assert general["ebook_prefix"] == "Ebooks"

    @pytest.mark.asyncio
    async def test_without_separate_type_dirs_it_is_just_author_title(
        self, db_path, tmp_path, monkeypatch
    ):
        await _settings(tmp_path, monkeypatch, separate_type_dirs=False)
        assert await migrate_type_dirs_to_template() == "{author}/{title}"

    @pytest.mark.asyncio
    async def test_an_existing_template_is_never_overwritten(
        self, db_path, tmp_path, monkeypatch
    ):
        """Someone who opted in by hand, or who has already been migrated. This
        guard is also what makes the whole thing self-idempotent — no marker."""
        await _settings(tmp_path, monkeypatch, separate_type_dirs=True,
                        organize_path_template="english/{author}/{title}")

        assert await migrate_type_dirs_to_template() is None

        from app.settings import get_settings
        assert (await get_settings())["general"]["organize_path_template"] == (
            "english/{author}/{title}")

    @pytest.mark.asyncio
    async def test_running_twice_changes_nothing_the_second_time(
        self, db_path, tmp_path, monkeypatch
    ):
        await _settings(tmp_path, monkeypatch, separate_type_dirs=True,
                        audiobook_prefix="Audiobooks", ebook_prefix="Ebooks")
        first = await migrate_type_dirs_to_template()
        second = await migrate_type_dirs_to_template()
        assert first and second is None


class TestRoundTripEquivalence:
    """The property that makes the settings migration safe, asserted rather than
    reasoned about: the destination must be identical before and after."""

    VALUES = {"author": "Terry Pratchett", "title": "Good Omens", "series": "",
              "series_position": "", "year": "1990", "narrator": "", "type": "audiobook"}

    @pytest.mark.parametrize("separate,audio_prefix,ebook_prefix", [
        (True, "Audiobooks", "Ebooks"),
        (True, "audio", "books"),
        (True, "", ""),            # on, but no prefixes: the level never existed
        (False, "Audiobooks", "Ebooks"),
    ])
    @pytest.mark.asyncio
    async def test_destinations_match_before_and_after(
        self, db_path, tmp_path, monkeypatch, separate, audio_prefix, ebook_prefix
    ):
        from app.services.organizer import _build_dest_dir
        from app.settings import get_settings

        before = {"general": {"output_dir": str(tmp_path),
                              "separate_type_dirs": separate,
                              "audiobook_prefix": audio_prefix,
                              "ebook_prefix": ebook_prefix}}

        await _settings(tmp_path, monkeypatch, separate_type_dirs=separate,
                        audiobook_prefix=audio_prefix, ebook_prefix=ebook_prefix)
        await migrate_type_dirs_to_template()
        after = {"general": (await get_settings())["general"]}

        for fmt in ("audiobook", "ebook"):
            values = {**self.VALUES, "type": fmt}
            assert str(_build_dest_dir(before, fmt, values)) == \
                   str(_build_dest_dir(after, fmt, values)), (
                f"{fmt} destination moved (separate={separate}, "
                f"prefixes={audio_prefix!r}/{ebook_prefix!r})"
            )


class TestAbsOutageIsReported:
    """These failures were logged at debug, so an ABS outage left hundreds of rows
    unrecorded with nothing in the log to explain it. Found that way: a dry run on
    the host could not resolve the ABS docker hostname and reported 235 rows as
    having no files."""

    @pytest.mark.asyncio
    async def test_a_wholesale_failure_warns_once_and_summarises(
        self, db_path, library, monkeypatch, caplog
    ):
        import logging

        await _settings(library, monkeypatch)
        from app.settings import save_settings
        await save_settings({"audiobookshelf": {"url": "http://abs:13378", "api_key": "k"}})

        # Three rows whose files cannot be found offline, so all three need ABS.
        # Distinct author names: _seed derives the author id from the book id, and
        # authors.name is unique, so a shared name silently drops the row and the
        # book_authors FK then fails.
        for i in range(3):
            await _seed(f"out{i}", f"Title {i}", f"Author {i}", "audiobook",
                        abs_id=f"abs-{i}")

        async def boom(self, item_id):
            raise OSError("Temporary failure in name resolution")

        monkeypatch.setattr(
            "app.services.audiobookshelf.AudiobookshelfService.get_item_rel_path", boom)

        with caplog.at_level(logging.WARNING):
            res = await backfill_organized_paths()

        assert res["unlocatable"] == 3
        warnings = [r.getMessage() for r in caplog.records
                    if r.levelno >= logging.WARNING]
        assert any("ABS lookup failed" in w for w in warnings), (
            "an ABS outage must be visible, not silent"
        )
        assert any("3 of 3 ABS lookups failed" in w for w in warnings), (
            "the summary should say how widespread it was"
        )

    @pytest.mark.asyncio
    async def test_nothing_is_warned_when_abs_is_not_needed(
        self, db_path, library, monkeypatch, caplog
    ):
        import logging

        await _settings(library, monkeypatch)
        _place(library, "Audiobooks", "A B/C D", "x.m4b")
        await _seed("fine", "C D", "A B", "audiobook", abs_id="abs-fine")

        with caplog.at_level(logging.WARNING):
            await backfill_organized_paths()

        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
