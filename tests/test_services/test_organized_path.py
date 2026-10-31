"""book_formats.organized_path: where the files actually went.

The destination was never recorded, only re-derived from the book's author and
title — resolve_format_files openly called it a guess, and a Hardcover title
rewrite already orphaned the files from delete. Making the layout configurable
(ath-b9k.4) turns that from a corner case into a certainty: the moment someone
edits their template, every previously organized book becomes unfindable, so
delete silently does nothing and a replacement cannot supersede the old copy.

Migration 19 records it. Derivation stays as the fallback, because rows written
before the migration have no recorded path and must keep working.
"""
from datetime import datetime, timezone

import pytest

from app.services.organizer import resolve_format_files

NOW = datetime.now(timezone.utc).isoformat()


def _settings(output_dir, template=None):
    general = {"output_dir": str(output_dir), "separate_type_dirs": False}
    if template is not None:
        general["organize_path_template"] = template
    return {"general": general}


async def _seed(db, organized_path=None):
    await db.execute(
        "INSERT INTO books (id,title,created_at,updated_at) VALUES ('bk1','Good Omens',?,?)",
        (NOW, NOW))
    await db.execute(
        "INSERT INTO authors (id,name,created_at,updated_at) VALUES ('au1','Terry Pratchett',?,?)",
        (NOW, NOW))
    await db.execute(
        "INSERT INTO book_authors (book_id,author_id,author_position,created_at)"
        " VALUES ('bk1','au1',0,?)", (NOW,))
    await db.execute(
        "INSERT INTO book_formats (id,book_id,type,narrator,organized_path,created_at,updated_at)"
        " VALUES ('bf1','bk1','audiobook','',?,?,?)", (organized_path, NOW, NOW))
    await db.commit()


class TestTheRecordedPathWins:
    @pytest.mark.asyncio
    async def test_a_template_change_does_not_orphan_the_files(self, db_path, tmp_path):
        """The regression this column exists for."""
        from app.database import get_db

        # Organized under the old default layout.
        real = tmp_path / "Terry Pratchett" / "Good Omens"
        real.mkdir(parents=True)
        (real / "Good Omens - Terry Pratchett.m4b").write_bytes(b"x")

        async with get_db() as db:
            await _seed(db, organized_path=str(real))

            # The user then switches to a language-prefixed layout. Deriving now
            # points at .../english/Terry Pratchett/Good Omens, which does not exist.
            found = await resolve_format_files(
                _settings(tmp_path, "english/{author}/{title}"), db, "bk1", "audiobook")

        assert found["dir"] == str(real), "followed the new template instead of the files"
        assert [f["path"] for f in found["files"]] == [
            str(real / "Good Omens - Terry Pratchett.m4b")
        ]
        assert found["derived"] is False, "this location was read, not guessed"

    @pytest.mark.asyncio
    async def test_a_title_rewrite_does_not_orphan_the_files(self, db_path, tmp_path):
        """The pre-existing bug the column also fixes: _hc_refresh_book_titles
        rewrites books.title from Hardcover, and the derived path moved with it
        while the files did not."""
        from app.database import get_db

        real = tmp_path / "Terry Pratchett" / "Good Omens"
        real.mkdir(parents=True)
        (real / "book.m4b").write_bytes(b"x")

        async with get_db() as db:
            await _seed(db, organized_path=str(real))
            await db.execute(
                "UPDATE books SET title='Good Omens: The Nice and Accurate Prophecies'"
                " WHERE id='bk1'")
            await db.commit()
            found = await resolve_format_files(_settings(tmp_path), db, "bk1", "audiobook")

        assert found["dir"] == str(real)
        assert len(found["files"]) == 1


class TestDerivationIsStillTheFallback:
    @pytest.mark.asyncio
    async def test_a_row_with_no_recorded_path_still_resolves(self, db_path, tmp_path):
        """Everything organized before migration 19."""
        from app.database import get_db

        real = tmp_path / "Terry Pratchett" / "Good Omens"
        real.mkdir(parents=True)
        (real / "book.m4b").write_bytes(b"x")

        async with get_db() as db:
            await _seed(db, organized_path=None)
            found = await resolve_format_files(_settings(tmp_path), db, "bk1", "audiobook")

        assert found["dir"] == str(real)
        assert len(found["files"]) == 1
        assert found["derived"] is True, "a guessed location must say so"

    @pytest.mark.asyncio
    async def test_derivation_follows_the_configured_template(self, db_path, tmp_path):
        """A pre-migration row in a library that has since been re-laid-out: the
        guess at least uses the current template rather than the old hardcoded one."""
        from app.database import get_db

        real = tmp_path / "english" / "Terry Pratchett" / "Good Omens"
        real.mkdir(parents=True)
        (real / "book.m4b").write_bytes(b"x")

        async with get_db() as db:
            await _seed(db, organized_path=None)
            found = await resolve_format_files(
                _settings(tmp_path, "english/{author}/{title}"), db, "bk1", "audiobook")

        assert found["dir"] == str(real)
        assert len(found["files"]) == 1
