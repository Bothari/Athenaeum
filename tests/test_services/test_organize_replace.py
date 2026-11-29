"""Replacing a book must not leave the old copy beside the new one.

Good Omens was held as a single `Good Omens - Terry Pratchett.m4a`. Downloading a
replacement would have merged to a single `.m4b` (merge_multifile_audiobooks is
on), and the cleanup only removed files whose extension matched something it had
just placed — so the `.m4a` would have survived, two audiobooks' worth of audio
would have sat in one directory, and ABS would have read the item as a duplicate.
That is the same shape as the two-copies-of-The-Last-Town problem on the Pines
series.

The fix snapshots the format's media files before placing anything, then removes
whatever the new download did not overwrite. Ordering matters as much as scoping:
deleting first would mean an unusable download costs you the copy you had.
"""
from pathlib import Path

import pytest

from app.services.organizer import _preexisting_media, _remove_superseded


def _touch(directory: Path, *names: str) -> list[Path]:
    made = []
    for name in names:
        f = directory / name
        f.write_bytes(b"x")
        made.append(f)
    return made


def _placed(dest: Path, *names: str) -> set[Path]:
    """What auto_organize passes as the files it just wrote."""
    return {(dest / n).resolve() for n in names}


class TestSnapshot:
    def test_picks_up_the_formats_media_files(self, tmp_path):
        _touch(tmp_path, "Good Omens - Terry Pratchett.m4a", "part2.mp3")
        found = _preexisting_media(tmp_path, "audiobook")
        assert {f.name for f in found} == {
            "Good Omens - Terry Pratchett.m4a", "part2.mp3",
        }

    def test_ignores_sidecars_and_unknown_files(self, tmp_path):
        """Sidecars get rewritten by the organize step, so deleting them is both
        pointless and destructive. An unrecognised file is never ours to remove."""
        _touch(tmp_path, "book.m4b", "metadata.json", "cover.jpg", "desc.txt",
               "notes.txt", "something.zip")
        found = _preexisting_media(tmp_path, "audiobook")
        assert {f.name for f in found} == {"book.m4b"}

    def test_ignores_the_other_formats_files(self, tmp_path):
        """With separate_type_dirs off, both formats can share a directory. An
        audiobook replacement must not take the ebook with it."""
        _touch(tmp_path, "book.m4b", "book.epub", "book.pdf")
        assert {f.name for f in _preexisting_media(tmp_path, "audiobook")} == {"book.m4b"}
        assert {f.name for f in _preexisting_media(tmp_path, "ebook")} == {
            "book.epub", "book.pdf",
        }

    def test_a_missing_directory_is_empty_not_an_error(self, tmp_path):
        """The normal case: a first download, where nothing is there yet."""
        assert _preexisting_media(tmp_path / "nope", "audiobook") == set()

    def test_subdirectories_are_not_descended_into(self, tmp_path):
        """resolve_format_files is flat, and so is this — a nested directory is not
        something the organize step created, so it is not its to delete."""
        (tmp_path / "extras").mkdir()
        _touch(tmp_path / "extras", "bonus.mp3")
        _touch(tmp_path, "book.m4b")
        assert {f.name for f in _preexisting_media(tmp_path, "audiobook")} == {"book.m4b"}


class TestRemoveSuperseded:
    @pytest.mark.asyncio
    async def test_the_good_omens_case(self, tmp_path):
        """The regression, stated exactly: .m4a replaced by a merged .m4b."""
        old, = _touch(tmp_path, "Good Omens - Terry Pratchett.m4a")
        before = _preexisting_media(tmp_path, "audiobook")

        _touch(tmp_path, "Good Omens - Terry Pratchett.m4b")
        removed = await _remove_superseded(
            before, _placed(tmp_path, "Good Omens - Terry Pratchett.m4b")
        )

        assert not old.exists(), "the old .m4a survived the replacement"
        assert removed == [str(old.resolve())]
        assert [f.name for f in tmp_path.iterdir()] == [
            "Good Omens - Terry Pratchett.m4b"
        ]

    @pytest.mark.asyncio
    async def test_a_file_overwritten_in_place_is_not_then_deleted(self, tmp_path):
        """Same name, same extension: shutil.move already replaced the contents, so
        the path is in both sets and must be left alone. Deleting it here would
        remove the new download."""
        _touch(tmp_path, "book.m4b")
        before = _preexisting_media(tmp_path, "audiobook")

        removed = await _remove_superseded(before, _placed(tmp_path, "book.m4b"))

        assert removed == []
        assert (tmp_path / "book.m4b").exists(), "deleted the file it had just written"

    @pytest.mark.asyncio
    async def test_leftover_parts_of_a_longer_edition_go(self, tmp_path):
        """A 12-part edition replaced by an 8-part one must not keep parts 9-12,
        which would play as the end of the wrong recording."""
        _touch(tmp_path, *[f"Book - Author - {i:02d}.mp3" for i in range(1, 13)])
        before = _preexisting_media(tmp_path, "audiobook")

        placed = _placed(tmp_path, *[f"Book - Author - {i:02d}.mp3" for i in range(1, 9)])
        await _remove_superseded(before, placed)

        assert sorted(f.name for f in tmp_path.iterdir()) == [
            f"Book - Author - {i:02d}.mp3" for i in range(1, 9)
        ]

    @pytest.mark.asyncio
    async def test_the_resume_branch_removes_nothing(self, tmp_path):
        """When the source is gone because a previous attempt already moved the
        files, the existing files ARE the new ones: they appear in both sets, so
        nothing is removed without needing a special case for it."""
        _touch(tmp_path, "book.m4b")
        before = _preexisting_media(tmp_path, "audiobook")

        # What auto_organize does in that branch: organized_filenames comes from
        # whatever is already in the destination.
        placed = _placed(tmp_path, *[f.name for f in tmp_path.iterdir()])
        removed = await _remove_superseded(before, placed)

        assert removed == []
        assert (tmp_path / "book.m4b").exists()

    @pytest.mark.asyncio
    async def test_sidecars_survive_a_replacement(self, tmp_path):
        """They are not in the snapshot, so they cannot be removed — the organize
        step rewrites metadata.json afterwards and ABS keeps its cover."""
        _touch(tmp_path, "old.m4a", "metadata.json", "cover.jpg")
        before = _preexisting_media(tmp_path, "audiobook")

        _touch(tmp_path, "new.m4b")
        await _remove_superseded(before, _placed(tmp_path, "new.m4b"))

        assert sorted(f.name for f in tmp_path.iterdir()) == [
            "cover.jpg", "metadata.json", "new.m4b",
        ]

    @pytest.mark.asyncio
    async def test_an_unreadable_file_does_not_abort_the_rest(self, tmp_path, monkeypatch):
        """The new book is already in place by this point. A leftover is a mess to
        tidy by hand; aborting and leaving the request failed would be worse."""
        _touch(tmp_path, "a.m4a", "b.m4a")
        before = _preexisting_media(tmp_path, "audiobook")

        real_unlink = Path.unlink

        def flaky(self, *a, **kw):
            if self.name == "a.m4a":
                raise OSError("device busy")
            return real_unlink(self, *a, **kw)

        monkeypatch.setattr(Path, "unlink", flaky)

        _touch(tmp_path, "new.m4b")
        removed = await _remove_superseded(before, _placed(tmp_path, "new.m4b"))

        assert [Path(r).name for r in removed] == ["b.m4a"]
        assert (tmp_path / "a.m4a").exists(), "the failure should be reported, not retried"


class TestOrderingIsSafe:
    def test_nothing_is_deleted_before_the_new_files_land(self, tmp_path):
        """The ordering guarantee, pinned against the source rather than behaviour:
        auto_organize must snapshot before placing and clean up after, so a
        download that turns out to be unusable cannot cost you the copy you had.
        """
        import inspect

        from app.services import organizer

        src = inspect.getsource(organizer.auto_organize)
        snapshot = src.index("preexisting = _preexisting_media(")
        cleanup = src.index("await _remove_superseded(")
        move = src.index("shutil.move")

        assert snapshot < move < cleanup, (
            "the snapshot must precede the move and the cleanup must follow it"
        )
