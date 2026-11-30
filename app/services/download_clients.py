"""Prowlarr, qBittorrent, SABnzbd, and Deluge client wrappers."""
import asyncio
import base64
import hashlib
import logging
import os
import re
import struct
from datetime import datetime, timezone

import httpx

logger = logging.getLogger(__name__)

AUDIO_EXTENSIONS = {".mp3", ".m4a", ".m4b", ".flac", ".ogg", ".opus", ".aac", ".wav"}


# ── Prowlarr ───────────────────────────────────────────────────────────────────

def prowlarr_configured_tags(settings: dict) -> list[str]:
    """Tag names to filter indexers by.

    `tags` (a list) is the current setting. `tag` (a single string) is the older
    form and is still honoured so existing configs keep working — it was for a
    long time the only one the backend actually read, even though both were
    stored.
    """
    raw = settings.get("tags")
    if isinstance(raw, str):
        raw = [raw]
    tags = [str(t).strip() for t in (raw or []) if str(t).strip()]
    if tags:
        return tags

    legacy = str(settings.get("tag") or "").strip()
    return [legacy] if legacy else []


async def prowlarr_get_indexer_ids_for_tags(url: str, api_key: str, tags: list[str]) -> list[int]:
    """IDs of enabled indexers carrying ANY of the given tag names (case-insensitive).

    A union rather than an intersection: configuring "books, audiobooks" means
    search both, which is what having several tags is for. Unknown tag names are
    warned about and skipped, so one typo does not silently disable searching.
    """
    if not tags:
        return []

    wanted = {t.lower() for t in tags}

    async with httpx.AsyncClient(timeout=10.0) as client:
        # Prowlarr identifies tags by id, so resolve the names first.
        tags_resp = await client.get(f"{url}/api/v1/tag", headers={"X-Api-Key": api_key})
        tags_resp.raise_for_status()

        by_label = {t.get("label", "").lower(): t.get("id") for t in tags_resp.json()}
        tag_ids = {by_label[name] for name in wanted if name in by_label}

        missing = sorted(wanted - set(by_label))
        if missing:
            logger.warning("Prowlarr tags not found, ignoring: %s", missing)
        if not tag_ids:
            return []

        idx_resp = await client.get(f"{url}/api/v1/indexer", headers={"X-Api-Key": api_key})
        idx_resp.raise_for_status()
        return [
            i["id"] for i in idx_resp.json()
            if i.get("enable") and tag_ids.intersection(i.get("tags") or [])
        ]


# Categories sent to Prowlarr per format.
#
# Ebook was 7020 (Books/EBook) alone, which silently hid valid releases: indexers
# do not agree on where a book goes. Measured against the live Prowlarr on
# 2026-10-29 — IPTorrents does not declare 7020 AT ALL, so it had been returning
# nothing for every ebook search ever run. Widening added 4 and 9 results for two
# test books, all from indexers that had been contributing zero, and no indexer
# lost a single result.
#
# Two things make this safe, both checked rather than assumed:
#
#  1. Prowlarr intersects per-indexer. Asking a Torznab indexer directly for a
#     category it does not declare matches nothing rather than being ignored, so
#     a static wide list would be the wrong fix against raw Torznab. Prowlarr's
#     aggregate /api/v1/search knows each indexer's declared capabilities and
#     narrows per indexer, so the wide list costs nothing where it does not apply.
#     Verified: adding 7040/7050/7060 did not reduce results from NZBgeek or
#     Nzb.su, which declare neither.
#  2. Widening ebook leaks no audiobooks. The added releases were epub, azw3,
#     mobi, cbz and cbr only; comics are then rejected by allowed_ebook_formats.
#
# AUDIOBOOK DELIBERATELY STAYS 3030. Widening it into the book tree looked
# tempting — 22 results became 37 for "Good Omens" — but every added item was an
# EBOOK (mobi, azw3, epub, pdf), and 3 of 15 had no detectable format in the
# title at all. rejection_reason only rejects a format it can detect, so those
# three would have been live candidates for an audiobook request. 3030 is what
# indexers actually use for audiobooks; leave it alone.
#
# Which categories an indexer uses is really an indexer property, so this may
# eventually belong in settings rather than here (ath-66m).
PROWLARR_CATEGORIES = {
    "audiobook": [3030],
    "ebook": [7000, 7020, 7040, 7050, 7060],
}


# Words that are noise when detecting whether a result title has a meaningful
# prefix that changes book identity (e.g. "Call of the" in "Call of the Bone Ships").
_SCORE_STOP = frozenset({
    "a", "an", "the", "of", "by", "and", "in", "to", "for", "&", "or", "with",
    "from", "at", "on", "its",
})
# A dot or underscore between words is a separator, not punctuation: usenet
# indexers name releases 'Will.Wight.-.The.Commander.(epub)' as a matter of
# course. Without folding these to spaces the whole release title fuzzes as one
# token, which cost a correct match 40 points (ath-1wh).
# Preserved only between two digits, so a version or series position ('1.5')
# survives while '2026.Will' and 'S.A.' both fold.
_SEPARATOR_RE = re.compile(r'\.(?!\d)|(?<!\d)\.|_')

# A bracketed segment is metadata the indexer bolted on - series, language,
# format, flags - never part of the book's title. It therefore must not be read
# as evidence that this is a different book; see _apply_prefix_penalty.
_BRACKETED_RE = re.compile(r'[\[\(\{][^\]\)\}]*[\]\)\}]')


# An apostrophe inside a word is not a separator either, and spacing it out
# silently defeated the extra-word checks: "The Bone Ship's Wake" tokenised as
# ship + s + wake, which does not contain "ships", so the wanted title was not
# recognised as a prefix of it and the release escaped the cap at 82 (ath-ugc).
_APOSTROPHES = str.maketrans({"'": "", "\u2019": "", "\u02bc": ""})


def _depunctuate(text: str) -> str:
    """Drop apostrophes, then treat every other punctuation mark as a space."""
    return re.sub(r'[^\w\s]', ' ', text.translate(_APOSTROPHES))


def _normalise_release_title(title: str) -> str:
    """Lowercase a release title and fold separator punctuation to spaces."""
    folded = _SEPARATOR_RE.sub(' ', title.lower().translate(_APOSTROPHES))
    return re.sub(r'\s+', ' ', folded).strip()


_SCORE_FORMAT_NOISE = frozenset({
    "mp3", "m4b", "m4a", "flac", "epub", "mobi", "pdf", "azw3", "lit", "ogg",
    "opus", "aac", "wav", "cbz", "cbr", "audiobook", "ebook", "unabridged",
    "abridged", "eng", "english",
})


def _strip_subtitle(title: str) -> str:
    """Return the title with any subtitle after ': ' removed.

    Indexers almost never include the colon-separated subtitle in their release
    titles, so including it tends to produce zero results.  We keep everything
    before the first ': ' (e.g. 'You with the Sad Eyes: A Memoir' →
    'You with the Sad Eyes').  Single-word or no-space colons (e.g. URLs) are
    left untouched.
    """
    return re.split(r':\s+', title, maxsplit=1)[0].strip()


def _author_surname(author: str) -> str:
    """Return the surname from an author name, skipping initials and credentials.

    Handles formats like "Daniel J. Siegel, MD" → "Siegel",
    "S. A. Chakraborty" → "Chakraborty", "J. R. R. Tolkien" → "Tolkien".
    """
    _CREDENTIALS = frozenset({"md", "phd", "jr", "sr", "ii", "iii", "iv", "dds", "esq", "rn", "do", "mph"})
    tokens = re.sub(r"[^\w\s]", " ", author).split()
    for token in reversed(tokens):
        if len(token) > 2 and token.lower() not in _CREDENTIALS:
            return token
    return tokens[-1] if tokens else ""


# "Frankenstein, or The Modern Prometheus" is one book with a subtitle, not a
# title with an extra word bolted on, and the check in score_metadata is strict
# enough that the difference decides a grab. Colon subtitles are already handled
# by _strip_subtitle; this is the other common form.
_OR_SUBTITLE_RE = re.compile(r',\s+or\s+.*$', re.IGNORECASE)

# An apostrophe inside a word is not a separator: spacing it out tokenises
# "ship's" as ship + s, and "The Bone Ship's Wake" then does not contain
# "ships", which is exactly how a sequel passed for the book it is a sequel to
# (ath-ugc). Done inline rather than through a shared helper so this branch does
# not depend on the release-name scoring work, which fixes the same thing for
# the other path.
_TITLE_APOSTROPHES = str.maketrans({"'": "", "\u2019": "", "\u02bc": ""})


def _title_tokens(title: str) -> list[str]:
    """Meaningful words of a title, for comparing one clean title against another."""
    stripped = _OR_SUBTITLE_RE.sub("", _strip_subtitle(title)).lower()
    stripped = stripped.translate(_TITLE_APOSTROPHES)
    return [
        t for t in re.sub(r"[^\w\s]", " ", stripped).split()
        if t not in _SCORE_STOP and len(t) > 1
    ]


def score_metadata(
    release_title: str, release_author: str, wanted_title: str, wanted_author: str = ""
) -> int:
    """Score an indexer's structured book metadata against a wanted book.

    This is the comparison _score_result has to approximate when all it has is a
    release name. Here both sides are already clean fields, so the question is
    simply whether two titles are the same title — no separators to fold, no
    bracketed metadata, no format tags, no narrator credits.

    That makes strictness affordable, and necessary: the sequel trap is still
    here. 'The Bone Ship's Wake' really is a different book from 'The Bone
    Ships', and a fuzzy ratio over short titles cannot be trusted to say so. So
    an exact token match scores 100, a wanted title that is merely a prefix of
    the release's scores 70 — below any feed threshold, above the targeted
    search's floor, because a person who searched should still see it — and
    anything else falls back to a ratio over the sorted tokens.

    An author list ('Lauren James, Wren James') counts as a match if the wanted
    author appears anywhere in it, which is what a co-authored book looks like.
    """
    try:
        from rapidfuzz import fuzz
    except ImportError:
        return 50

    want = _title_tokens(wanted_title)
    got = _title_tokens(release_title)
    if not want or not got:
        return 0

    cap = None
    if want == got:
        t_score = 100
    elif set(want) == set(got):
        # Same words, different order: a reordered title is still that title.
        t_score = 95
    elif set(want) <= set(got):
        # The release's title contains ours and adds to it, so they are not the
        # same book. Clean fields let us say *where* the extra words are, which
        # the release-name heuristics can only guess at: trailing words are the
        # weaker signal (a subtitle that survived, a volume marker), leading ones
        # are nearly always a different title - 'Call of the Bone Ships' against
        # 'The Bone Ships'. The caps match what _score_result applies, so the two
        # paths agree about the same book.
        t_score = int(fuzz.token_sort_ratio(" ".join(want), " ".join(got)))
        # Firmly, and unlike the release-name path: a booktitle attribute holds a
        # title and nothing else. There is no '(retail)', no year and no narrator
        # credit to excuse an extra word, so an extra word means a different book
        # - 'The Bone Ship's Wake' is not 'The Bone Ships'. The name path keeps
        # its softer 80 for a trailing extra, where the extra really might be
        # noise (ath-5qw).
        cap = 55
    else:
        t_score = int(fuzz.token_sort_ratio(" ".join(want), " ".join(got)))

    if not wanted_author:
        return t_score if cap is None else min(t_score, cap)

    release_author = (release_author or "").lower()
    author_tokens = re.sub(r"[^\w\s]", " ", release_author).split()
    surname = _author_surname(wanted_author).lower()

    # Match the surname against the author field's *tokens*, not as a substring
    # of the whole field. A substring ratio inflates badly against a list of
    # several authors: measured on the live feed, 'Martin' scored well enough
    # against 'Jean Craighead George' - a shared first name - to put The Moon of
    # the Winter Bird at 60 for a request for The Winds of Winter.
    if surname:
        a_score = max((int(fuzz.ratio(surname, t)) for t in author_tokens), default=0)
    else:
        a_score = int(fuzz.token_set_ratio(wanted_author.lower(), release_author))

    # A clean author field that does not contain the wanted author is the indexer
    # stating plainly that this is someone else's book. Worth being firm about: a
    # same-titled book by a different author is a classic wrong grab, and a
    # release name alone could never settle it this cleanly.
    if release_author and surname and a_score < 85:
        cap = min(cap, 55) if cap is not None else 55

    score = int(t_score * 0.7 + a_score * 0.3)
    return score if cap is None else min(score, cap)


def score_release(result: dict, wanted_title: str, wanted_author: str = "") -> int:
    """Score a Prowlarr result, preferring structured metadata over its name.

    An indexer that tells us the author and title of what it is offering has
    answered the question directly; parsing its release name is what we do when
    it does not. MyAnonamouse supplies both on effectively every item, Nzb.su on
    none, so both paths are live at once and the choice is per result, not per
    install (ath-j1f).
    """
    book_title = (result.get("book_title") or "").strip()
    if book_title:
        return score_metadata(
            book_title, result.get("book_author") or "", wanted_title, wanted_author
        )
    return _score_result(result.get("title", ""), wanted_title, wanted_author)


def _score_result(result_title: str, original_title: str, author: str = "") -> int:
    """Score a Prowlarr result title against the book title+author (0–100).

    Uses token-set ratio so word order and extra tokens (e.g. '[MP3]', narrator
    name) don't hurt the score.  Author matching also checks the surname alone
    so pen-name initials (S. A. Chakraborty) match results filed under the
    author's full first name (Shannon Chakraborty).

    Extra penalty: if meaningful (non-noise) words appear in the result BEFORE
    the query's keywords, that strongly signals a different book (e.g. "Call of
    the Bone Ships" when searching for "The Bone Ships").  Score is capped low
    in that case so auto-search does not grab the wrong book.
    """
    try:
        from rapidfuzz import fuzz
    except ImportError:
        return 50
    clean_result = _normalise_release_title(result_title)
    full = original_title.lower()
    main = _strip_subtitle(original_title).lower()

    if main != full:
        # Title has a subtitle — it's the only thing distinguishing books in the
        # same series.  Subtitle must appear in the result or the score is capped.
        subtitle = full[len(main):].lstrip(': ').strip()
        subtitle_score = fuzz.partial_ratio(subtitle, clean_result) if subtitle else 100
        if subtitle_score < 60:
            t_score = int(subtitle_score * 0.5)
        else:
            t_score = int(fuzz.token_set_ratio(full, clean_result) * 0.6 + subtitle_score * 0.4)
    else:
        t_score = fuzz.token_set_ratio(full, clean_result)

    if author:
        a_full = fuzz.token_set_ratio(author.lower(), clean_result)
        surname = _author_surname(author).lower()
        a_surname = fuzz.partial_ratio(surname, clean_result) if surname else 0
        a_score = max(a_full, a_surname)
        score = int(t_score * 0.7 + a_score * 0.3)
    else:
        score = t_score

    # Prefix-word penalty: if meaningful words appear in the result *before* any
    # keyword from the query title, they almost certainly mean this is a different
    # book (e.g. "Call of the" preceding "Bone Ships").  Cap the score so
    # auto-search won't grab it automatically; the user can still pick it manually.
    score = _apply_prefix_penalty(score, clean_result, full, author)

    return score


def _apply_prefix_penalty(score: int, clean_result: str, full_title: str, author: str = "") -> int:
    """Cap score for two signals that a result is the wrong book:

    1. Missing keywords — query words that don't appear (even fuzzily) in the
       result (e.g. searching "Call of the Bone Ships" but result is "The Bone
       Ships").  If ≥33 % of meaningful query words are absent, cap the score.

    2. Prefix extra words — meaningful words in the result that appear *before*
       the query's first keyword (e.g. "Call of the" before "Bone Ships" when
       searching for "The Bone Ships").  Those words almost certainly mean it is
       a different book.
    """
    try:
        from rapidfuzz import fuzz as _fuzz
    except ImportError:
        return score

    noise = _SCORE_STOP | _SCORE_FORMAT_NOISE
    if author:
        noise = noise | set(_depunctuate(author.lower()).split())

    # For the positional check below, drop bracketed metadata first. A series
    # designation sitting in front of the title ('[The Last Horizon 05] - The
    # Commander') is not the signal this penalty is looking for, but it reads
    # identically to one positionally, and capped every such release at 40.
    unbracketed_tokens = _depunctuate(_BRACKETED_RE.sub(' ', clean_result)).split()
    query_keywords = [
        t for t in _depunctuate(full_title).split()
        if t not in _SCORE_STOP and len(t) > 1
    ]
    if not query_keywords:
        return score

    # 1. Missing keyword penalty
    missing = [kw for kw in query_keywords if _fuzz.partial_ratio(kw, clean_result) < 80]
    if missing:
        missing_ratio = len(missing) / len(query_keywords)
        if missing_ratio >= 0.33:
            cap = 40 if missing_ratio >= 0.5 else 55
            score = min(score, cap)

    # 2. Prefix extra word penalty
    query_kw_set = set(query_keywords)
    first_match = next(
        (i for i, t in enumerate(unbracketed_tokens) if t in query_kw_set),
        len(unbracketed_tokens),
    )
    prefix_extra = [
        t for t in unbracketed_tokens[:first_match]
        # A bare number in front of the title is a series position or a year,
        # not a word from a different title.
        if t not in noise and len(t) > 1 and not t.isdigit()
    ]
    if prefix_extra:
        cap = 55 if len(prefix_extra) == 1 else 40
        score = min(score, cap)

    # 3. Suffix extra words. token_set_ratio ignores tokens the result has and
    #    the query does not, so a sequel whose title merely extends the wanted
    #    one scores a perfect 100: 'The Bone Ships Wake' against a request for
    #    'The Bone Ships'. Before separator folding this was masked by accident
    #    for dot-separated names, because the bracketed series segment capped
    #    them anyway (ath-1wh) - so the masking went away with that fix, and a
    #    real wrong-book grab was live at the feed's threshold.
    #
    #    A trailing word is weaker evidence than a leading one: '(retail)',
    #    '(epub)', a year and a narrator credit all legitimately follow a title,
    #    which is why the cap here is 80 rather than 55. That is below the feed's
    #    85, so nothing of this shape is grabbed unattended, and above the
    #    targeted search's 60, so a person who searched still sees it ranked.
    last_match = max(
        (i for i, t in enumerate(unbracketed_tokens) if t in query_kw_set),
        default=-1,
    )
    if last_match >= 0:
        suffix_extra = [
            t for t in unbracketed_tokens[last_match + 1:]
            if t not in noise and len(t) > 1 and not t.isdigit()
        ]
        if suffix_extra:
            score = min(score, 80)

    return score


_FORMAT_RE = re.compile(
    r'\b(m4b|mp3|flac|opus|ogg|aac|wav|epub|pdf|mobi|azw3|lit|cbz|cbr)\b',
    re.IGNORECASE,
)


def _detect_format(title: str) -> str | None:
    """Return the first recognised format token found in a result title, or None."""
    m = _FORMAT_RE.search(title)
    return m.group(1).lower() if m else None


def build_prowlarr_query(title: str, author: str = "") -> str:
    """Build a Prowlarr search query, stripping subtitles indexers typically omit.

    Uses only the author's surname so pen-name initials (S. A. Chakraborty)
    don't prevent indexers from matching results filed under the full name.
    Hyphens are replaced with spaces — some indexers interpret a leading hyphen
    as a NOT operator (e.g. "No-Drama" → "No AND NOT Drama").
    """
    main = _strip_subtitle(title).replace("-", " ")
    surname = _author_surname(author)
    return f"{main} {surname}".strip() if surname else main


async def prowlarr_search(
    settings: dict,
    query: str,
    book_type: str = "",
    title: str = "",
    author: str = "",
    allowed_formats: list | None = None,
    limit: int = 50,
    indexer_ids: list[int] | None = None,
    timeout: float = 30.0,
) -> list[dict]:
    """Search Prowlarr indexers. Filtered to configured tag if set.

    Pass `title` and `author` to enable relevance scoring — results are sorted
    by score descending so the best match surfaces first.  Pass `allowed_formats`
    to filter out results whose format tag is recognised but not in the list.

    An empty `query` is not a degenerate search: Prowlarr answers it with each
    indexer's recent-items feed, which is what prowlarr_recent_feed uses.
    """
    url = (settings.get("url") or "").rstrip("/")
    api_key = settings.get("api_key") or ""
    if not url or not api_key:
        return []

    tags = prowlarr_configured_tags(settings)
    if indexer_ids is None:
        indexer_ids = []
    elif not indexer_ids:
        # An explicit empty list would silently mean "every indexer", which is
        # the opposite of what a caller asking for specific ones wants.
        return []
    else:
        tags = []
    fan_out = False
    if tags:
        try:
            indexer_ids = await prowlarr_get_indexer_ids_for_tags(url, api_key, tags)
            if not indexer_ids:
                logger.warning("Prowlarr tags %s matched no enabled indexers — returning empty results", tags)
                return []
            logger.info("Prowlarr tags %s → indexer IDs: %s", tags, indexer_ids)
            fan_out = True
        except Exception as e:
            logger.warning("Prowlarr tag lookup failed, searching all indexers: %s", e)

    if fan_out:
        # Ask each indexer separately, so a book-aware indexer can be read
        # through its torznab feed and its author/booktitle reach the scorer
        # (ath-m5n). A caller that named indexer_ids itself is asking for one
        # specific call and gets the JSON path below, which is also what stops
        # this recursing through _json_fetch.
        results, failures = await _search_by_indexer(
            settings, indexer_ids, book_type, limit, query, timeout
        )
        if failures and not results:
            raise failures[0][1]
        for iid, exc in failures:
            logger.warning(
                "prowlarr: indexer %s failed for %r: %s",
                iid, query, str(exc) or type(exc).__name__,
            )
        return _rank_and_filter(results, title, author, allowed_formats)

    # Build params as list of tuples so we can repeat indexerIds/categories for each value
    params: list[tuple] = [("query", query), ("type", "search"), ("limit", str(limit))]
    for iid in indexer_ids:
        params.append(("indexerIds", str(iid)))
    for cat in PROWLARR_CATEGORIES.get(book_type, []):
        params.append(("categories", str(cat)))

    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.get(
            f"{url}/api/v1/search",
            params=params,
            headers={"X-Api-Key": api_key},
        )
        resp.raise_for_status()
        results = resp.json()

    return _rank_and_filter(results, title, author, allowed_formats)


def _rank_and_filter(
    results: list[dict], title: str, author: str, allowed_formats: list | None
) -> list[dict]:
    """Relevance order and the format filter, shared by both fetch paths.

    Scoring goes through score_release, so a result carrying the indexer's own
    author and title is ordered by that rather than by its filename.
    """
    if title and results:
        results = sorted(
            results, key=lambda r: score_release(r, title, author), reverse=True
        )
    if allowed_formats:
        allowed_lower = {f.lower() for f in allowed_formats}
        results = [
            r for r in results
            if (fmt := _detect_format(r.get("title", ""))) is None or fmt in allowed_lower
        ]
    return results


# How many recent items to ask each indexer for per poll. Measured against the
# live Prowlarr: the busy indexers return exactly 100 and stop, so 100 is the
# useful ceiling rather than an arbitrary cap. A 30-minute cadence against a
# 100-item window is the assumption that nothing is missed — an indexer that
# posts more than 100 book releases in half an hour would outrun the feed, which
# none of the nine does.
PROWLARR_FEED_LIMIT = 100

# The feed fetch gets a far longer timeout than a targeted search. Nobody is
# waiting on it, and MyAnonamouse answers an empty-query feed in a median 17s
# with a p90 of 47s - 11 of 28 live calls took over 30s, which was the old
# shared timeout, so roughly 40% of polls lost that indexer entirely (ath-vdd).
PROWLARR_FEED_TIMEOUT = 120.0


class ProwlarrIndexersUnavailable(Exception):
    """Prowlarr refused the search because every selected indexer is in backoff.

    Prowlarr disables an indexer that has been failing and answers HTTP 400 with
    "Search failed due to all selected indexers being unavailable" rather than an
    empty list. Measured on the live instance: MyAnonamouse sat in backoff for
    hours after its session expired, which an unexplained 400 reports as a feed
    error when the real message is "fix this indexer".
    """


async def prowlarr_recent_feed(settings: dict, book_type: str, limit: int = PROWLARR_FEED_LIMIT) -> list[dict]:
    """Return each indexer's recent items for a book type, newest first.

    This is the *arr RSS-sync shape: the same /api/v1/search endpoint with no
    search terms, so what comes back is "what has appeared lately" rather than
    "what matches this title". Prowlarr has no monitor-and-notify feature of its
    own, so the watching and the matching are ours; this is only the fetch.

    Sorted by publishDate descending — Prowlarr returns indexers in whatever
    order they answer, and a caller comparing against a high-water mark needs the
    newest first. Items without a publishDate sort last rather than being dropped,
    since an undated item is still a candidate.
    """
    items, _failures = await prowlarr_feed_by_indexer(settings, book_type, limit=limit)
    return items


async def _json_fetch(
    settings: dict,
    book_type: str,
    limit: int,
    indexer_ids: list[int] | None,
    query: str = "",
    timeout: float = PROWLARR_FEED_TIMEOUT,
) -> list[dict]:
    """One call through Prowlarr's JSON API, for an indexer with no book metadata.

    The 400 Prowlarr answers with when every selected indexer is in its failure
    backoff is translated here into something sayable, rather than surfacing as
    an unexplained HTTP error.
    """
    try:
        return await prowlarr_search(
            settings, query, book_type=book_type, limit=limit,
            indexer_ids=indexer_ids, timeout=timeout,
        )
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 400 and "indexers being unavailable" in (e.response.text or ""):
            raise ProwlarrIndexersUnavailable(
                "every indexer Prowlarr would search is currently disabled by "
                "Prowlarr after repeated failures — check the indexers themselves"
            ) from e
        raise


# Prowlarr proxies each indexer's raw torznab/newznab feed at /{id}/api. That
# layer carries per-item book metadata - author and booktitle - which the JSON
# /api/v1/search model has no field for and therefore drops. Measured on 100
# live MyAnonamouse items: booktitle on 100, author on 99. Nzb.su supplies
# neither, so this is a per-indexer upgrade, not a replacement (ath-j1f).
_TORZNAB_NS = {"torznab": "http://torznab.com/schemas/2015/feed"}

_PROTOCOL_BY_ENCLOSURE = {
    "application/x-bittorrent": "torrent",
    "application/x-nzb": "usenet",
}

# Whether an indexer advertises book search, cached for the life of the process.
# Capabilities change only when Prowlarr's indexer definition does, which means a
# Prowlarr upgrade and, in practice, a restart of this process too.
_BOOK_CAPS_CACHE: dict[tuple[str, int], bool] = {}


async def prowlarr_indexer_has_book_metadata(url: str, api_key: str, indexer_id: int) -> bool:
    """Whether this indexer's own capabilities claim book search.

    Used as the signal for "this indexer will describe a book as a book". An
    indexer answering no keeps the JSON path and release-name scoring, which is
    all it could offer anyway.
    """
    key = (url, int(indexer_id))
    if key in _BOOK_CAPS_CACHE:
        return _BOOK_CAPS_CACHE[key]

    import xml.etree.ElementTree as ET

    available = False
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                f"{url}/{indexer_id}/api", params={"t": "caps", "apikey": api_key}
            )
            resp.raise_for_status()
        node = ET.fromstring(resp.text).find("./searching/book-search")
        available = node is not None and (node.get("available") or "").lower() == "yes"
    except Exception as e:
        logger.warning("prowlarr: caps lookup failed for indexer %s: %s", indexer_id, e)

    _BOOK_CAPS_CACHE[key] = available
    return available


def _parse_torznab_feed(xml_text: str) -> list[dict]:
    """Parse a torznab/newznab feed into the dicts /api/v1/search would return.

    Deliberately the same shape, so everything downstream - ranking, the format
    filter, the failed-release check, the grab itself - cannot tell which fetch
    an item came from. The two extra keys, book_author and book_title, are what
    this whole path exists for; score_release uses them when they are there.

    Verified field by field against the JSON API for the same 100 guids: title,
    size, seeders, protocol, indexer and infoUrl are identical, and so is guid,
    which is what the failed-release check keys on. The download URL is not -
    Prowlarr mints its opaque `link=` token per request, so the two APIs hand
    out different tokens for the same item. Both resolve: fetching one from this
    path returned a 3906-byte application/x-bittorrent body.
    """
    import xml.etree.ElementTree as ET
    from email.utils import parsedate_to_datetime

    root = ET.fromstring(xml_text)
    out: list[dict] = []
    for item in root.iter("item"):
        attrs: dict[str, str] = {}
        for attr in item.findall("torznab:attr", _TORZNAB_NS):
            name = attr.get("name") or ""
            if name and name not in attrs:
                attrs[name] = attr.get("value") or ""

        enclosure = item.find("enclosure")
        enc_url = enclosure.get("url") if enclosure is not None else None
        enc_type = (enclosure.get("type") or "") if enclosure is not None else ""

        size = attrs.get("size") or item.findtext("size") or (
            enclosure.get("length") if enclosure is not None else None
        )
        try:
            size = int(size) if size else 0
        except (TypeError, ValueError):
            size = 0

        published = ""
        age_days = 0
        raw_date = item.findtext("pubDate")
        if raw_date:
            try:
                when = parsedate_to_datetime(raw_date)
                published = when.astimezone(timezone.utc).isoformat()
                age_days = max(0, (datetime.now(timezone.utc) - when).days)
            except (TypeError, ValueError):
                published = raw_date

        seeders = attrs.get("seeders")
        try:
            seeders = int(seeders) if seeders not in (None, "") else None
        except (TypeError, ValueError):
            seeders = None

        indexer_node = item.find("prowlarrindexer")
        try:
            indexer_id = int(indexer_node.get("id")) if indexer_node is not None else None
        except (TypeError, ValueError):
            indexer_id = None

        out.append({
            "title": item.findtext("title") or "",
            "guid": item.findtext("guid") or "",
            "downloadUrl": item.findtext("link") or enc_url or "",
            "infoUrl": item.findtext("comments") or "",
            "publishDate": published,
            "age": age_days,
            "size": size,
            "seeders": seeders,
            "protocol": _PROTOCOL_BY_ENCLOSURE.get(enc_type.lower(), ""),
            "indexer": (indexer_node.text if indexer_node is not None else "") or "",
            "indexerId": indexer_id,
            "categories": [
                {"id": int(c)} for c in
                (a.get("value") for a in item.findall("torznab:attr", _TORZNAB_NS)
                 if (a.get("name") or "") == "category")
                if (c or "").isdigit()
            ],
            # The point of all this.
            "book_author": attrs.get("author", ""),
            "book_title": attrs.get("booktitle", ""),
        })
    return out


async def _torznab_fetch(
    settings: dict,
    indexer_id: int,
    book_type: str,
    limit: int,
    query: str = "",
    timeout: float = PROWLARR_FEED_TIMEOUT,
) -> list[dict]:
    """One indexer, through its torznab feed, with or without search terms.

    An empty query is the recent-items feed; a query is an ordinary search.
    Verified against the JSON API for the same indexer: four different queries
    returned identical guid sets, so this is the same search with more fields.
    """
    url = (settings.get("url") or "").rstrip("/")
    api_key = settings.get("api_key") or ""
    params: dict = {"t": "search", "apikey": api_key, "limit": str(limit)}
    if query:
        params["q"] = query
    cats = PROWLARR_CATEGORIES.get(book_type, [])
    if cats:
        params["cat"] = ",".join(str(c) for c in cats)

    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.get(f"{url}/{indexer_id}/api", params=params)
        resp.raise_for_status()
    return _parse_torznab_feed(resp.text)


async def prowlarr_feed_by_indexer(
    settings: dict, book_type: str, limit: int = PROWLARR_FEED_LIMIT
) -> tuple[list[dict], list[str]]:
    """The feed fetch, one call per indexer, as (items newest-first, failures).

    Fetching each indexer separately is about fault isolation, not limits.
    Measured on the live Prowlarr: MyAnonamouse answers an empty-query feed in a
    median 17s, p90 47s, worst 49s, while every other indexer answers in under
    2.5s. In a single combined call the slowest indexer decides the whole
    request, so one slow indexer returned nothing at all for the book type and
    the poll went blind on the fast ones too.

    Failures are described rather than raised, so a poll that reached three of
    four indexers still matches against what it did get and can say what it
    missed. If every indexer failed, the first exception is raised instead —
    silently reporting "nothing new" when nothing was actually fetched is the
    one outcome worth refusing to paper over.

    Per-indexer fan-out needs the ids, which come from the configured tag
    filter. With no tags set there is nothing to enumerate from, so that case
    stays a single combined call.
    """
    url = (settings.get("url") or "").rstrip("/")
    api_key = settings.get("api_key") or ""
    if not url or not api_key:
        return [], []

    indexer_ids: list[int] = []
    tags = prowlarr_configured_tags(settings)
    if tags:
        try:
            indexer_ids = await prowlarr_get_indexer_ids_for_tags(url, api_key, tags)
        except Exception as e:
            logger.warning("feed: indexer lookup failed, falling back to one call: %s", e)

    if not indexer_ids:
        items = await _json_fetch(settings, book_type, limit, None)
        return _newest_first(items), []

    items, failures = await _search_by_indexer(
        settings, indexer_ids, book_type, limit, "", PROWLARR_FEED_TIMEOUT
    )
    if failures and not items:
        raise failures[0][1]

    described = []
    for iid, exc in failures:
        # A timeout's str() is empty, so the type is the only description there
        # is — without it the log said "feed fetch failed for ebook: ".
        detail = str(exc) or type(exc).__name__
        described.append(f"indexer {iid}: {detail}")
        logger.warning("feed: indexer %s failed for %s: %s", iid, book_type, detail)

    return _newest_first(items), described


async def _search_by_indexer(
    settings: dict,
    indexer_ids: list[int],
    book_type: str,
    limit: int,
    query: str,
    timeout: float,
) -> tuple[list[dict], list[tuple[int, BaseException]]]:
    """Ask each indexer separately, concurrently, and merge what answered.

    One fetch path for both the background feed (an empty query) and a targeted
    search, because the reasons for going per indexer are the same either way:

    Fault isolation. Measured on the live Prowlarr, MyAnonamouse answers an
    empty-query feed in a median 17s, p90 47s, worst 49s, while every other
    indexer answers under 2.5s. In a single combined call the slowest indexer
    decides the whole request, so one slow indexer returned nothing for the book
    type and the poll went blind on the fast ones too.

    Metadata. The choice of API is per indexer, and only a per-indexer call can
    make it: one that advertises book search is read through its torznab feed,
    where author and booktitle survive, and one that does not keeps the JSON
    path and gains nothing from the extra parsing (ath-j1f, ath-m5n).

    Failures are returned, not raised, so a call that reached three of four
    indexers still works with what it got and can say what it missed. The
    caller decides what to do when everything failed.
    """
    url = (settings.get("url") or "").rstrip("/")
    api_key = settings.get("api_key") or ""

    async def fetch_one(iid: int) -> list[dict]:
        if await prowlarr_indexer_has_book_metadata(url, api_key, iid):
            return await _torznab_fetch(settings, iid, book_type, limit, query, timeout)
        return await _json_fetch(settings, book_type, limit, [iid], query, timeout)

    settled = await asyncio.gather(
        *(fetch_one(iid) for iid in indexer_ids), return_exceptions=True
    )

    items: list[dict] = []
    failures: list[tuple[int, BaseException]] = []
    for iid, outcome in zip(indexer_ids, settled):
        if isinstance(outcome, BaseException):
            failures.append((iid, outcome))
        else:
            items.extend(outcome)
    return items, failures


def _newest_first(items: list[dict]) -> list[dict]:
    return sorted(items, key=lambda r: r.get("publishDate") or "", reverse=True)


# ── Downloader lookup helpers ──────────────────────────────────────────────────

def _make_client(dl: dict):
    """Instantiate the appropriate client class for a downloader entry."""
    t = dl.get("type", "")
    if t == "qbittorrent":
        return QBittorrentClient(dl)
    if t == "sabnzbd":
        return SABnzbdClient(dl)
    if t == "deluge":
        return DelugeClient(dl)
    return None


def get_torrent_client(settings: dict) -> tuple:
    """Return (client, client_ref) for the first enabled torrent downloader."""
    for dl in settings.get("downloaders", []):
        if dl.get("type") in ("qbittorrent", "deluge") and dl.get("enabled", True) and dl.get("url"):
            return _make_client(dl), dl.get("id", dl["type"])
    cfg = settings.get("qbittorrent", {})
    if isinstance(cfg, dict) and cfg.get("url"):
        return QBittorrentClient(cfg), "qbittorrent"
    return None, None


def get_usenet_client(settings: dict) -> tuple:
    """Return (SABnzbdClient, client_ref) for the first enabled usenet downloader."""
    for dl in settings.get("downloaders", []):
        if dl.get("type") == "sabnzbd" and dl.get("enabled", True) and dl.get("url"):
            return SABnzbdClient(dl), dl.get("id", "sabnzbd")
    cfg = settings.get("sabnzbd", {})
    if isinstance(cfg, dict) and cfg.get("url"):
        return SABnzbdClient(cfg), "sabnzbd"
    return None, None


def get_client_for_download(settings: dict, client_ref: str) -> tuple:
    """Return (client, type_str) for a download_client reference stored in the DB.

    Handles both new downloader IDs and legacy type-name strings.
    """
    for dl in settings.get("downloaders", []):
        if dl.get("id") == client_ref:
            return _make_client(dl), dl.get("type", "")
    for dl in settings.get("downloaders", []):
        if dl.get("type") == client_ref and dl.get("enabled", True):
            return _make_client(dl), dl.get("type", "")
    if client_ref == "qbittorrent":
        cfg = settings.get("qbittorrent", {})
        if isinstance(cfg, dict) and cfg.get("url"):
            return QBittorrentClient(cfg), "qbittorrent"
    elif client_ref == "sabnzbd":
        cfg = settings.get("sabnzbd", {})
        if isinstance(cfg, dict) and cfg.get("url"):
            return SABnzbdClient(cfg), "sabnzbd"
    return None, None


_TORRENT_CLIENT_TYPES = frozenset({"qbittorrent", "deluge"})


def is_torrent_client(client_ref: str, settings: dict) -> bool:
    """Return True if client_ref refers to a torrent download client.

    Accepts both downloader IDs (e.g. 'qbittorrent-1') and legacy type strings
    (e.g. 'qbittorrent').  Torrent clients need shutil.copy2 so the source file
    stays in place for continued seeding.
    """
    for dl in settings.get("downloaders", []):
        if dl.get("id") == client_ref or dl.get("type") == client_ref:
            return dl.get("type") in _TORRENT_CLIENT_TYPES
    return client_ref in _TORRENT_CLIENT_TYPES


# ── qBittorrent ────────────────────────────────────────────────────────────────

class QBittorrentClient:
    def __init__(self, settings: dict):
        self._url = (settings.get("url") or "").rstrip("/")
        self._username = settings.get("username") or ""
        self._password = settings.get("password") or ""
        self._download_dir = settings.get("download_dir") or ""
        self._cookies: dict = {}

    async def _login(self, client: httpx.AsyncClient):
        resp = await client.post(
            f"{self._url}/api/v2/auth/login",
            data={"username": self._username, "password": self._password},
        )
        resp.raise_for_status()
        self._cookies = dict(resp.cookies)

    async def _request(self, client: httpx.AsyncClient, method: str, path: str, **kwargs):
        resp = await client.request(
            method, f"{self._url}{path}", cookies=self._cookies, **kwargs
        )
        if resp.status_code == 403:
            await self._login(client)
            resp = await client.request(
                method, f"{self._url}{path}", cookies=self._cookies, **kwargs
            )
        resp.raise_for_status()
        return resp

    async def add(self, download_url: str) -> str:
        """Add torrent/magnet. Returns the torrent hash."""
        async with httpx.AsyncClient(timeout=30.0) as client:
            await self._login(client)
            data = {"urls": download_url}
            if self._download_dir:
                data["savepath"] = self._download_dir
            data["category"] = "athenaeum"
            await self._request(client, "POST", "/api/v2/torrents/add", data=data)

            # Resolve hash
            if "magnet:" in download_url.lower():
                m = re.search(r"btih:([a-fA-F0-9]{40})", download_url, re.IGNORECASE)
                if not m:
                    raise ValueError(f"Cannot parse hash from magnet: {download_url}")
                torrent_hash = m.group(1).lower()
            else:
                # Download .torrent file and extract hash
                dl = await client.get(download_url, follow_redirects=True)
                dl.raise_for_status()
                torrent_hash = _bencode_info_hash(dl.content)

            # Poll until the torrent appears
            for _ in range(20):
                await asyncio.sleep(0.5)
                r = await self._request(
                    client, "GET", f"/api/v2/torrents/info?hashes={torrent_hash}"
                )
                items = r.json()
                if items:
                    return torrent_hash
            raise TimeoutError(f"Torrent {torrent_hash} not seen after 10s")

    async def check(self, torrent_hash: str) -> dict:
        """Returns {'status': normalised_str, 'progress': 0-1, 'eta': int, 'speed': int, 'path': str}."""
        async with httpx.AsyncClient(timeout=10.0) as client:
            await self._login(client)
            r = await self._request(
                client, "GET", f"/api/v2/torrents/info?hashes={torrent_hash}"
            )
            items = r.json()
        if not items:
            return {"status": "unknown"}
        t = items[0]
        state = t.get("state", "")
        path = t.get("content_path") or (
            (t.get("save_path") or "").rstrip("/") + "/" + (t.get("name") or "")
        )
        return {
            "status": _qbit_state(state),
            "reason": _QBIT_FAILURE_REASONS.get(state),
            "progress": t.get("progress", 0),
            "eta": t.get("eta", -1),
            "speed": t.get("dlspeed", 0),
            "path": path,
            "size": t.get("size", 0),
        }


_QBIT_FAILURE_REASONS = {
    "error": "the client reported an error",
    "missingFiles": "the downloaded files are missing",
}


def _qbit_state(state: str) -> str:
    if state in ("uploading", "stalledUP", "forcedUP", "pausedUP", "queuedUP"):
        return "completed"
    if state in ("downloading", "stalledDL", "forcedDL", "metaDL"):
        return "downloading"
    if state in ("pausedDL", "queuedDL"):
        return "paused"
    if state in ("error", "missingFiles"):
        return "failed"
    return "downloading"


def _bencode_info_hash(data: bytes) -> str:
    """Extract the SHA1 hash of the 'info' dict from a bencoded .torrent file."""
    # Minimal bencode parser: find the 'info' key and hash the value bytes
    idx = data.find(b"4:info")
    if idx == -1:
        raise ValueError("No 'info' key found in torrent file")
    start = idx + 6  # skip "4:info"
    end = _bencode_end(data, start)
    return hashlib.sha1(data[start:end]).hexdigest()


def _bencode_end(data: bytes, pos: int) -> int:
    """Return the index just past the bencoded value starting at pos."""
    b = data[pos:pos + 1]
    if b == b"i":
        end = data.index(b"e", pos + 1)
        return end + 1
    if b == b"l":
        pos += 1
        while data[pos:pos + 1] != b"e":
            pos = _bencode_end(data, pos)
        return pos + 1
    if b == b"d":
        pos += 1
        while data[pos:pos + 1] != b"e":
            pos = _bencode_end(data, pos)  # key
            pos = _bencode_end(data, pos)  # value
        return pos + 1
    # string: N:...
    colon = data.index(b":", pos)
    n = int(data[pos:colon])
    return colon + 1 + n


# ── SABnzbd ────────────────────────────────────────────────────────────────────

class SABnzbdClient:
    def __init__(self, settings: dict):
        self._url = (settings.get("url") or "").rstrip("/")
        self._api_key = settings.get("api_key") or ""
        self._category = settings.get("category") or "Default"
        self.remove_completed = bool(settings.get("remove_completed", False))

    async def add(self, download_url: str) -> str:
        """Add NZB URL. Returns the SABnzbd job ID."""
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                f"{self._url}/api",
                data={
                    "mode": "addurl",
                    "name": download_url,
                    "apikey": self._api_key,
                    "output": "json",
                    "cat": self._category,
                },
            )
            resp.raise_for_status()
            data = resp.json()
            nzo_ids = data.get("nzo_ids") or []
            if not nzo_ids:
                raise ValueError(f"SABnzbd did not return a job ID: {data}")
            return nzo_ids[0]

    async def check(self, job_id: str) -> dict:
        """Returns {'status': normalised_str, 'progress': 0-1, 'eta': str, 'speed': int, 'path': str}."""
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                f"{self._url}/api",
                params={
                    "mode": "queue",
                    "apikey": self._api_key,
                    "output": "json",
                },
            )
            resp.raise_for_status()
            queue = resp.json().get("queue", {})

        for slot in queue.get("slots", []):
            if slot.get("nzo_id") == job_id:
                status = slot.get("status", "").lower()
                mb_total = float(slot.get("mb", 0) or 0)
                mb_left = float(slot.get("mbleft", 0) or 0)
                progress = (1 - mb_left / mb_total) if mb_total else 0
                return {
                    "status": "downloading",
                    "progress": progress,
                    "eta": slot.get("timeleft", ""),
                    "speed": 0,
                    "path": "",
                    "size": int(mb_total * 1024 * 1024),
                }

        # Not in queue — check history
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                f"{self._url}/api",
                params={
                    "mode": "history",
                    "apikey": self._api_key,
                    "output": "json",
                },
            )
            resp.raise_for_status()
            history = resp.json().get("history", {})

        for slot in history.get("slots", []):
            if slot.get("nzo_id") == job_id:
                status = slot.get("status", "").lower()
                path = slot.get("storage") or ""
                if status == "completed":
                    return {"status": "completed", "progress": 1.0, "path": path, "eta": "", "speed": 0, "size": 0}
                if status == "failed":
                    return {"status": "failed", "progress": 0, "path": "", "eta": "",
                            "speed": 0, "size": 0,
                            "reason": (slot.get("fail_message") or "").strip() or None}

        return {"status": "unknown"}

    async def remove(self, job_id: str) -> None:
        """Remove a completed job from SABnzbd history, keeping the downloaded files."""
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                f"{self._url}/api",
                params={
                    "mode": "history",
                    "name": "delete",
                    "value": job_id,
                    "del_files": "0",
                    "apikey": self._api_key,
                    "output": "json",
                },
            )
            resp.raise_for_status()


# ── Deluge ─────────────────────────────────────────────────────────────────────

class DelugeClient:
    """Client for the Deluge Web UI JSON-RPC API."""

    def __init__(self, settings: dict):
        self._url = (settings.get("url") or "").rstrip("/")
        self._password = settings.get("password") or ""
        self._download_dir = settings.get("download_dir") or ""
        self._cookies: dict = {}
        self._rpc_id = 0

    def _next_id(self) -> int:
        self._rpc_id += 1
        return self._rpc_id

    async def _call(self, client: httpx.AsyncClient, method: str, params: list):
        resp = await client.post(
            f"{self._url}/json",
            json={"method": method, "params": params, "id": self._next_id()},
            cookies=self._cookies,
            timeout=15.0,
        )
        resp.raise_for_status()
        self._cookies.update(dict(resp.cookies))
        data = resp.json()
        if data.get("error"):
            raise ValueError(f"Deluge error in {method}: {data['error'].get('message', data['error'])}")
        return data.get("result")

    async def _login(self, client: httpx.AsyncClient) -> None:
        ok = await self._call(client, "auth.login", [self._password])
        if not ok:
            raise ValueError("Deluge login failed — check password")
        connected = await self._call(client, "web.connected", [])
        if not connected:
            hosts = await self._call(client, "web.get_hosts", []) or []
            if not hosts:
                raise ValueError("Deluge: no daemon hosts configured in the web UI")
            await self._call(client, "web.connect", [hosts[0][0]])

    async def add(self, download_url: str) -> str:
        """Add a torrent/magnet. Returns the torrent hash."""
        options: dict = {}
        if self._download_dir:
            options["download_location"] = self._download_dir

        async with httpx.AsyncClient(timeout=30.0) as client:
            await self._login(client)
            if download_url.lower().startswith("magnet:"):
                torrent_hash = await self._call(client, "core.add_torrent_magnet", [download_url, options])
            else:
                dl = await client.get(download_url, follow_redirects=True)
                dl.raise_for_status()
                filename = (download_url.split("/")[-1].split("?")[0] or "download.torrent")
                if not filename.lower().endswith(".torrent"):
                    filename = "download.torrent"
                torrent_b64 = base64.b64encode(dl.content).decode()
                torrent_hash = await self._call(client, "core.add_torrent_file", [filename, torrent_b64, options])

        if not torrent_hash:
            raise ValueError("Deluge did not return a torrent hash")
        return torrent_hash.lower()

    async def check(self, torrent_hash: str) -> dict:
        """Returns {'status': normalised_str, 'progress': 0-1, 'eta': int, 'speed': int, 'path': str}."""
        fields = ["state", "progress", "save_path", "name", "eta",
                  "download_payload_rate", "total_size", "message"]
        async with httpx.AsyncClient(timeout=10.0) as client:
            await self._login(client)
            info = await self._call(client, "core.get_torrent_status", [torrent_hash, fields])

        if not info:
            return {"status": "unknown"}

        state = (info.get("state") or "").lower()
        progress = float(info.get("progress", 0)) / 100.0
        save_path = info.get("save_path") or ""
        name = info.get("name") or ""
        full_path = os.path.join(save_path, name) if save_path and name else save_path

        if state in ("seeding", "moving") or (state == "paused" and progress >= 1.0):
            return {"status": "completed", "progress": 1.0, "path": full_path,
                    "eta": 0, "speed": 0, "size": info.get("total_size", 0)}
        if state == "error":
            return {"status": "failed", "progress": 0, "path": "", "eta": 0,
                    "speed": 0, "size": 0,
                    "reason": (info.get("message") or "").strip() or None}

        return {"status": "downloading", "progress": progress, "path": "",
                "eta": info.get("eta", -1), "speed": info.get("download_payload_rate", 0),
                "size": info.get("total_size", 0)}
