"""Configurable organize path template (GH #8, ath-b9k.4).

fmaass: Audiobookshelf setups often split libraries by language
(/audiobooks/english/), and organizing into a fixed <Author>/<Title> under the
output root put files outside any library folder, needing a manual move after
every download.

The two things that matter beyond rendering: the default must reproduce the old
hardcoded layout byte for byte, and a template can never be allowed to write
outside the output directory.
"""
import pytest

from app.services.organizer import (
    DEFAULT_PATH_TEMPLATE,
    PATH_TEMPLATE_VARS,
    _build_dest_dir,
    path_template_errors,
    render_path_template,
)

VALUES = {
    "author": "Terry Pratchett",
    "title": "Good Omens",
    "series": "Discworld",
    "series_position": "3",
    "year": "1990",
    "narrator": "Rebecca Front",
    "type": "audiobook",
}


class TestRendering:
    def test_the_default_is_author_then_title(self):
        assert render_path_template(DEFAULT_PATH_TEMPLATE, VALUES) == [
            "Terry Pratchett", "Good Omens",
        ]

    def test_several_variables_in_one_level(self):
        assert render_path_template("{series} {series_position} - {title}", VALUES) == [
            "Discworld 3 - Good Omens",
        ]

    def test_a_literal_level_is_kept(self):
        """The GH #8 use case: a language folder is just a literal."""
        assert render_path_template("english/{author}/{title}", VALUES) == [
            "english", "Terry Pratchett", "Good Omens",
        ]

    def test_an_empty_level_is_dropped_not_left_blank(self):
        """A standalone book under "{series}/{title}" must land on its title, not
        inside a directory whose name is the empty string."""
        standalone = {**VALUES, "series": "", "series_position": ""}
        assert render_path_template("{series}/{title}", standalone) == ["Good Omens"]

    def test_a_level_that_is_only_punctuation_is_dropped(self):
        """"{series} - {series_position}" on a standalone book renders " - ", which
        sanitises to nothing useful and must not become a directory."""
        standalone = {**VALUES, "series": "", "series_position": ""}
        assert render_path_template("{series} - {series_position}/{title}", standalone) == [
            "Good Omens",
        ]

    def test_an_unknown_variable_renders_empty_rather_than_literally(self):
        """Settings validation rejects these, so this only happens to a template
        saved before a variable was removed. Writing "{language}" into a folder
        name would be worse."""
        assert render_path_template("{language}/{title}", VALUES) == ["Good Omens"]

    def test_every_advertised_variable_actually_substitutes(self):
        for var in PATH_TEMPLATE_VARS:
            out = render_path_template("{" + var + "}", VALUES)
            assert out and "{" not in out[0], f"{var} did not substitute"


class TestItCannotEscapeTheLibrary:
    """Sanitisation happens after substitution, so hostile metadata cannot invent
    path structure. A book title is attacker-adjacent: it comes from Hardcover or
    from an indexer release name."""

    def test_a_slash_in_a_value_does_not_create_a_level(self):
        out = render_path_template("{title}", {"title": "AC/DC Anthology"})
        assert out == ["ACDC Anthology"], "a slash in a title invented a directory"

    def test_dot_dot_in_a_value_cannot_climb_out(self):
        out = render_path_template("{title}", {"title": "../../etc/passwd"})
        assert out == ["etcpasswd"]
        assert not any(p == ".." for p in out)

    def test_a_value_that_is_only_dots_is_dropped(self):
        assert render_path_template("{title}/x", {"title": ".."}) == ["x"]

    def test_an_absolute_value_does_not_reroot(self):
        out = render_path_template("{author}/{title}", {"author": "/etc", "title": "x"})
        assert out == ["etc", "x"]


class TestValidation:
    def test_a_good_template_has_no_errors(self):
        for t in ("{author}/{title}", "english/{author}/{title}",
                  "{type}/{series}/{series_position} - {title}"):
            assert path_template_errors(t) == [], t

    def test_an_unknown_variable_is_named_and_the_valid_ones_listed(self):
        errors = path_template_errors("{language}/{title}")
        assert len(errors) == 1
        assert "{language}" in errors[0]
        assert "{author}" in errors[0], "the error should list what IS available"

    def test_an_absolute_template_is_rejected(self):
        assert path_template_errors("/mnt/books/{title}")
        assert path_template_errors("C:/books/{title}")

    def test_dot_dot_is_rejected(self):
        assert path_template_errors("../{title}")
        assert path_template_errors("{author}/../../{title}")

    def test_an_unmatched_brace_is_rejected(self):
        """Almost always a typo, and it would otherwise be written into a folder
        name verbatim."""
        assert path_template_errors("{author/{title}")
        assert path_template_errors("{author}}/{title}")

    def test_a_backslash_is_rejected(self):
        assert path_template_errors("{author}\\{title}")

    def test_an_empty_template_is_rejected(self):
        assert path_template_errors("")
        assert path_template_errors("   ")

    def test_a_dot_dot_inside_a_name_is_fine(self):
        """Only a whole '..' level is an escape; a filename containing dots is not."""
        assert path_template_errors("{author}/Vol..2 {title}") == []


class TestBackwardCompatibility:
    """An existing install must see no change until it opts in."""

    BASE = {"general": {"output_dir": "/output", "separate_type_dirs": True,
                        "audiobook_prefix": "Audiobooks", "ebook_prefix": "Ebooks"}}

    def test_no_template_configured_reproduces_the_old_layout(self):
        got = _build_dest_dir(self.BASE, "audiobook", VALUES)
        assert str(got) == "/output/Audiobooks/Terry Pratchett/Good Omens"

    def test_a_blank_template_also_reproduces_it(self):
        s = {"general": {**self.BASE["general"], "organize_path_template": ""}}
        assert str(_build_dest_dir(s, "audiobook", VALUES)) == (
            "/output/Audiobooks/Terry Pratchett/Good Omens"
        )

    def test_the_type_prefix_still_applies_above_the_template(self):
        """The template governs only what sits below the prefix, so turning the
        prefix off is still the way to flatten the tree."""
        s = {"general": {**self.BASE["general"],
                         "organize_path_template": "english/{author}/{title}"}}
        assert str(_build_dest_dir(s, "ebook", VALUES)) == (
            "/output/Ebooks/english/Terry Pratchett/Good Omens"
        )

    def test_separate_type_dirs_off_drops_the_prefix(self):
        s = {"general": {**self.BASE["general"], "separate_type_dirs": False,
                         "organize_path_template": "{author}/{title}"}}
        assert str(_build_dest_dir(s, "audiobook", VALUES)) == (
            "/output/Terry Pratchett/Good Omens"
        )

    def test_an_invalid_template_falls_back_rather_than_raising(self):
        """By the time a download has landed, refusing to file it is the worse
        failure. Settings validation is what rejects a bad template."""
        s = {"general": {**self.BASE["general"],
                         "organize_path_template": "/absolute/{title}"}}
        assert str(_build_dest_dir(s, "audiobook", VALUES)) == (
            "/output/Audiobooks/Terry Pratchett/Good Omens"
        )

    def test_a_template_rendering_fully_empty_falls_back(self):
        """Otherwise the book lands in the library root, which ABS then scans as
        one enormous item."""
        s = {"general": {**self.BASE["general"],
                         "organize_path_template": "{series}/{series_position}"}}
        standalone = {**VALUES, "series": "", "series_position": ""}
        assert str(_build_dest_dir(s, "audiobook", standalone)) == (
            "/output/Audiobooks/Terry Pratchett/Good Omens"
        )
