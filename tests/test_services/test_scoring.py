"""Unit tests for _score_result, build_prowlarr_query, and _author_surname."""
import pytest
from app.services.download_clients import (
    _author_surname,
    _normalise_release_title,
    _score_result,
    build_prowlarr_query,
)


class TestAuthorSurname:
    def test_simple(self):
        assert _author_surname("Patrick Rothfuss") == "Rothfuss"

    def test_initials(self):
        assert _author_surname("S. A. Chakraborty") == "Chakraborty"

    def test_middle_initial(self):
        assert _author_surname("R. J. Barker") == "Barker"

    def test_triple_initials(self):
        assert _author_surname("J. R. R. Tolkien") == "Tolkien"

    def test_medical_credential(self):
        # "MD" must not be returned as surname
        assert _author_surname("Daniel J. Siegel, MD") == "Siegel"

    def test_phd_credential(self):
        assert _author_surname("Tina Payne Bryson, PhD") == "Bryson"

    def test_jr_suffix(self):
        assert _author_surname("Martin Luther King Jr") == "King"

    def test_no_credential(self):
        assert _author_surname("Brandon Sanderson") == "Sanderson"


class TestBuildProwlarrQuery:
    def test_hyphen_replaced_with_space(self):
        # Hyphens pass through as NOT operators on some indexers
        assert build_prowlarr_query("No-Drama Discipline", "Daniel Siegel") == "No Drama Discipline Siegel"

    def test_credential_stripped_from_surname(self):
        # "MD" must not end up in the query
        q = build_prowlarr_query("No-Drama Discipline", "Daniel J. Siegel, MD")
        assert q == "No Drama Discipline Siegel"
        assert "MD" not in q and "md" not in q

    def test_subtitle_stripped(self):
        assert build_prowlarr_query("Exodus: The Helium Sea", "John Hemry") == "Exodus Hemry"

    def test_surname_only(self):
        assert build_prowlarr_query("The Name of the Wind", "Patrick Rothfuss") == "The Name of the Wind Rothfuss"

    def test_no_author(self):
        assert build_prowlarr_query("Dune") == "Dune"

    def test_hyphen_in_author_not_affected(self):
        # Author hyphen doesn't go through build_prowlarr_query (surname only)
        q = build_prowlarr_query("Some Book", "Ursula K. Le Guin")
        assert "Guin" in q

AUTO_DOWNLOAD_THRESHOLD = 60


def should_grab(result, title, author=""):
    return _score_result(result, title, author) >= AUTO_DOWNLOAD_THRESHOLD


def should_reject(result, title, author=""):
    return _score_result(result, title, author) < AUTO_DOWNLOAD_THRESHOLD


# ── Correct matches (must score >= 60) ────────────────────────────────────────

class TestCorrectMatches:
    def test_exact_with_format_tag(self):
        assert should_grab(
            "The Bone Ships by RJ Barker [MP3]",
            "The Bone Ships", "RJ Barker",
        )

    def test_exact_with_epub(self):
        assert should_grab(
            "Call of the Bone Ships by R J Barker [ENG / EPUB]",
            "Call of the Bone Ships", "RJ Barker",
        )

    def test_exact_with_m4b(self):
        assert should_grab(
            "Caine black knife - Matthew Woodring Stover.m4b",
            "Caine Black Knife", "Matthew Woodring Stover",
        )

    def test_exact_name_of_the_wind(self):
        assert should_grab(
            "The Name of the Wind Patrick Rothfuss Audiobook",
            "The Name of the Wind", "Patrick Rothfuss",
        )

    def test_exact_wise_mans_fear(self):
        assert should_grab(
            "A Wise Man's Fear - Patrick Rothfuss [MP3]",
            "A Wise Man's Fear", "Patrick Rothfuss",
        )

    def test_unabridged_prefix_ok(self):
        # "Unabridged" is noise — should not penalise
        assert should_grab(
            "Unabridged The Bone Ships RJ Barker",
            "The Bone Ships", "RJ Barker",
        )

    def test_author_pen_name_initials(self):
        # "S. A. Chakraborty" filed as "Shannon Chakraborty" — surname match saves it
        assert should_grab(
            "The City of Brass Shannon Chakraborty MP3",
            "The City of Brass", "S. A. Chakraborty",
        )

    def test_words_of_radiance(self):
        assert should_grab(
            "Words of Radiance Brandon Sanderson M4B",
            "Words of Radiance", "Brandon Sanderson",
        )

    def test_subtitle_present(self):
        # Subtitle appears in result — should score well
        assert should_grab(
            "Exodus The Helium Sea John Hemry MP3",
            "Exodus: The Helium Sea", "John Hemry",
        )

    def test_no_author(self):
        assert should_grab(
            "The Blade Itself Joe Abercrombie EPUB",
            "The Blade Itself",
        )

    def test_series_pack_exact(self):
        # Series pack search where title IS the series name
        assert should_grab(
            "The Acts of Caine Complete Series Matthew Stover M4B",
            "The Acts of Caine", "Matthew Woodring Stover",
        )

    def test_different_word_order_narrator(self):
        # Narrator name added — token_set_ratio handles extra tokens
        assert should_grab(
            "The Name of the Wind Rothfuss read by Nick Podehl MP3",
            "The Name of the Wind", "Patrick Rothfuss",
        )


# ── Wrong book — different title in same series (must score < 60) ─────────────

class TestWrongBook:
    def test_series_sequel_epub(self):
        # "Call of the Bone Ships" grabbed when searching for "The Bone Ships"
        assert should_reject(
            "Call of the Bone Ships by R J Barker [ENG / EPUB]",
            "The Bone Ships", "RJ Barker",
        )

    def test_series_sequel_mp3(self):
        assert should_reject(
            "Call of the Bone Ships by RJ Barker [MP3]",
            "The Bone Ships", "RJ Barker",
        )

    def test_series_name_not_book(self):
        # "The Acts of Caine" is the series; "Caine Black Knife" is book 3
        assert should_reject(
            "The Acts of Caine Matthew Woodring Stover M4B",
            "Caine Black Knife", "Matthew Woodring Stover",
        )

    def test_different_stormlight_book(self):
        assert should_reject(
            "The Way of Kings Brandon Sanderson M4B",
            "Words of Radiance", "Brandon Sanderson",
        )

    def test_different_kingkiller_book(self):
        assert should_reject(
            "A Wise Man's Fear Patrick Rothfuss MP3",
            "The Name of the Wind", "Patrick Rothfuss",
        )

    def test_prequel_title(self):
        assert should_reject(
            "The Final Empire Brandon Sanderson EPUB",
            "The Well of Ascension", "Brandon Sanderson",
        )

    def test_multi_word_prefix(self):
        # Two meaningful prefix words — should be rejected firmly
        assert should_reject(
            "Shadow and Bone by Leigh Bardugo [EPUB]",
            "Bone Ships", "RJ Barker",
        )

    def test_reverse_sequel_check(self):
        # Don't grab "The Bone Ships" when searching for "Call of the Bone Ships"
        assert should_reject(
            "The Bone Ships by RJ Barker [MP3]",
            "Call of the Bone Ships", "RJ Barker",
        )

    def test_subtitle_mismatch(self):
        # Same series prefix, different subtitle → wrong book
        assert should_reject(
            "Exodus The Archimedes Engine John Hemry MP3",
            "Exodus: The Helium Sea", "John Hemry",
        )


# ── Score boundary sanity ──────────────────────────────────────────────────────

class TestScoreBoundaries:
    def test_score_range(self):
        s = _score_result("The Bone Ships by RJ Barker MP3", "The Bone Ships", "RJ Barker")
        assert 0 <= s <= 100

    def test_prefix_penalty_caps_at_55(self):
        # One meaningful prefix word → capped at 55
        s = _score_result(
            "Call of the Bone Ships by RJ Barker EPUB",
            "The Bone Ships", "RJ Barker",
        )
        assert s <= 55

    def test_missing_keyword_caps_at_40(self):
        # "ships" is entirely absent from "Shadow and Bone" → missing keyword penalty
        s = _score_result(
            "Shadow and Bone by Leigh Bardugo EPUB",
            "Bone Ships", "RJ Barker",
        )
        assert s <= 40

    def test_two_meaningful_prefix_words_caps_at_40(self):
        # "New Spring" are two meaningful words before "The Wheel of Time" keywords
        s = _score_result(
            "New Spring Robert Jordan MP3",
            "The Wheel of Time", "Robert Jordan",
        )
        assert s <= 40

    def test_correct_match_well_above_threshold(self):
        s = _score_result(
            "The Bone Ships RJ Barker MP3",
            "The Bone Ships", "RJ Barker",
        )
        assert s >= 75


# ── Usenet naming conventions (ath-1wh) ────────────────────────────────────────

class TestDotSeparatedNames:
    """Nzb.su names releases 'Will.Wight.-.The.Commander.(epub)'.

    199 of the 200 items in a live snapshot of its feed were dot-separated. Until
    the separators were folded, the whole title fuzzed as a single token and a
    perfect match scored 60 — under the targeted search's floor, never mind the
    feed's threshold.
    """

    def test_dots_score_the_same_as_spaces(self):
        dotted = _score_result(
            "Will.Wight.-.The.Commander.(epub)", "The Commander", "Will Wight"
        )
        spaced = _score_result(
            "Will Wight - The Commander (epub)", "The Commander", "Will Wight"
        )
        assert dotted == spaced == 100

    def test_underscores_too(self):
        assert _score_result(
            "Will_Wight_-_The_Commander_epub", "The Commander", "Will Wight"
        ) == 100

    def test_a_decimal_is_not_a_separator(self):
        """'1.5' is a series position, not two tokens."""
        assert _normalise_release_title("Series.1.5.The.Thing") == "series 1.5 the thing"

    def test_initials_still_fold(self):
        """'S.A..Chakraborty' is a name, and its dots are separators."""
        assert _normalise_release_title("S.A..Chakraborty.-.x") == "s a chakraborty - x"

    def test_a_year_glued_to_a_word_folds(self):
        assert _normalise_release_title("The.Commander.2026.Will.Wight") == (
            "the commander 2026 will wight"
        )


class TestBracketedMetadata:
    """A bracketed segment is the indexer's metadata, not part of the title.

    Nzb.su puts the series in front of it: '[The Last Horizon 05] - The
    Commander'. Positionally that is indistinguishable from the prefix-extra
    signal the wrong-book penalty looks for, so every such release was capped at
    40 — including the three Last Horizon books Nzb.su was carrying for requests
    we had open.
    """

    def test_leading_series_bracket_does_not_cap(self):
        assert _score_result(
            "Will Wight - [The Last Horizon 05] - The Commander (epub)",
            "The Commander", "Will Wight",
        ) == 100

    def test_both_conventions_at_once(self):
        """The real Nzb.su shape: dots and a leading series bracket."""
        assert _score_result(
            "Will.Wight.-.[The.Last.Horizon.05].-.The.Commander.(epub)",
            "The Commander", "Will Wight",
        ) == 100

    def test_multi_format_group_is_not_a_decimal(self):
        assert _score_result(
            "Will.Wight.-.[Last.Horizon.03].-.The.Knight.(azw3.epub.mobi)",
            "The Knight", "Will Wight",
        ) == 100

    def test_an_unbracketed_wrong_title_is_still_capped(self):
        """The penalty must keep working where it was right all along."""
        assert _score_result(
            "Call.of.the.Bone.Ships.-.R.J.Barker.(epub)",
            "The Bone Ships", "RJ Barker",
        ) <= 55

    def test_a_wrong_book_behind_a_bracket_is_still_capped(self):
        """Stripping brackets must not smuggle a different book past the check."""
        assert _score_result(
            "R J Barker - [Tide Child 02] - Call of the Bone Ships (retail) (epub)",
            "The Bone Ships", "RJ Barker",
        ) <= 55


class TestSuffixExtraWords:
    """A sequel whose title merely extends the wanted one.

    token_set_ratio ignores tokens the result has and the query does not, so
    'The Bone Ships Wake' scored a perfect 100 against a request for 'The Bone
    Ships'. Folding the separators exposed this: the bracketed series segment
    used to cap such a release by accident, and once that stopped, a real
    wrong-book grab was live at the feed's threshold.

    The cap is 80, not 55: a trailing word is weaker evidence than a leading one,
    since '(retail)', a year and a narrator credit all legitimately follow a
    title. 80 is below the feed's 85 and above the targeted search's 60, so
    nothing of this shape is grabbed unattended but a person who searched still
    sees it.
    """

    def test_extended_title_is_not_grabbable_unattended(self):
        s = _score_result(
            "R.J.Barker.-.[Tide.Child.03].-.The.Bone.Ships.Wake.(retail).(epub)",
            "The Bone Ships", "RJ Barker",
        )
        assert s <= 80, "a sequel must not reach the feed's 85"
        assert s >= 60, "but a targeted search should still rank it"

    def test_trailing_noise_is_not_an_extra_word(self):
        """Format, language, year and the author's own name follow legitimately."""
        assert _score_result(
            "The.Commander.2026.Will.Wight.M4B", "The Commander", "Will Wight"
        ) == 100

    def test_bracketed_trailing_metadata_is_not_an_extra_word(self):
        assert _score_result(
            "The Commander by Will Wight [ENG / EPUB] [VIP]",
            "The Commander", "Will Wight",
        ) == 100

    def test_retail_tag_after_the_title_is_fine(self):
        assert _score_result(
            "R J Barker - [Tide Child 01] - The Bone Ships (retail) (epub)",
            "The Bone Ships", "RJ Barker",
        ) == 100


class TestApostrophes:
    """An apostrophe inside a word is not a separator.

    Spacing it out tokenised "The Bone Ship's Wake" as ship + s + wake, which
    does not contain "ships" - so the wanted title was not recognised as a
    prefix of the release's and the sequel escaped the extra-word cap at 82.
    """

    def test_a_possessive_does_not_split_the_word(self):
        assert _normalise_release_title("The Bone Ship's Wake") == "the bone ships wake"

    def test_a_typographic_apostrophe_too(self):
        assert _normalise_release_title("The Bone Ship’s Wake") == "the bone ships wake"

    def test_the_sequel_is_capped_not_merely_lowered(self):
        s = _score_result("The Bone Ship's Wake by R J Barker [ENG / MP3]",
                          "The Bone Ships", "RJ Barker")
        assert s <= 80, "a trailing extra word caps at 80 on the name path"
