"""One-time repairs around organize paths (ath-fxx).

Two independent jobs, both automatic so every install gets them:

  backfill_organized_paths()  — record where each format's files actually are.
  migrate_type_dirs_to_template() — express separate_type_dirs as a template.

Neither is a PRAGMA user_version migration, deliberately. The backfill stats the
NAS, which measured 26s for 2766 rows and is unbounded under load — the compose
notes record the NAS stalling for 2.5 minutes during PMM's nightly run. init_db()
blocks serving, the container healthcheck has a 10s start period, and autoheal is
attached, so a slow pass inline would fail healthchecks, get restarted, and start
over. It runs as a background task instead, which is how the rest of startup
handles work of unknown duration.

The settings half IS cheap, and is self-idempotent rather than needing a marker:
once it has written a template, its own "skip if a template is set" guard stops
it ever running again.
"""
import asyncio
import logging
import re
from pathlib import Path

from ..database import get_db
from ..settings import get_settings, save_settings
from .organizer import DEFAULT_PATH_TEMPLATE, _FORMAT_EXTS, _sanitise_path_component

logger = logging.getLogger(__name__)


def _historical_rel(author: str, title: str) -> str:
    """The layout every book predating path templates was filed under.

    Deliberately NOT the configured template. This locates files that already
    exist, and they were placed by the old hardcoded <author>/<title> rule; asking
    where the CURRENT template would put them answers a different question and
    would miss everything the moment someone customises it.
    """
    return f"{_sanitise_path_component(author)}/{_sanitise_path_component(title)}"


def _locate(root: Path, rel: str, book_type: str) -> list[Path]:
    """Every directory at the prefix level holding this format's media at `rel`.

    The prefix is searched, never inferred from the format. ABS reads a mergerfs
    union whose branches are the prefix directories, merged at the SAME relative
    path, so a file's branch is invisible to ABS and nothing keeps an ebook on the
    ebook branch — an earlier script of Max's wrote 13 of them onto the audiobook
    branch via category.create=ff, and there is a third directory ("Spicy") at
    that level besides the two prefixes. Enumerating is the only honest approach.
    """
    exts = _FORMAT_EXTS.get(book_type, set())
    if not exts:
        return []
    found = []
    try:
        prefixes = sorted(p for p in root.iterdir() if p.is_dir())
    except OSError as e:
        logger.warning("backfill: cannot list %s: %s", root, e)
        return []

    for prefix in prefixes:
        candidate = prefix / rel
        try:
            if candidate.is_dir() and any(
                f.is_file() and f.suffix.lower() in exts for f in candidate.iterdir()
            ):
                found.append(candidate)
        except OSError:
            continue   # a branch went away mid-scan; the others still count
    return found


class _AbsProbe:
    """Tracks whether ABS lookups are working, so a wholesale outage is reported.

    These were logged at debug, which meant that when ABS was unreachable every
    fallback failed silently and hundreds of rows were left unrecorded with
    nothing in the log to say why. Found exactly that way: a dry run on the host
    could not resolve the ABS docker hostname and reported 235 unlocatable rows
    as if they genuinely had no files.
    """

    def __init__(self):
        self.attempted = 0
        self.failed = 0
        self._warned = False

    def record_failure(self, abs_id: str, err: Exception) -> None:
        self.failed += 1
        if not self._warned:
            self._warned = True
            logger.warning(
                "backfill: ABS lookup failed (%s: %s) — rows that need ABS to be "
                "located will stay unrecorded until it is reachable. The backfill "
                "retries them on the next startup.",
                type(err).__name__, err,
            )
        else:
            logger.debug("backfill: ABS lookup failed for %s: %s", abs_id, err)

    def summarise(self) -> None:
        if self.failed:
            logger.warning(
                "backfill: %d of %d ABS lookups failed", self.failed, self.attempted
            )


async def _abs_rel_path(abs_id: str, settings: dict, probe: "_AbsProbe") -> str | None:
    """ABS's own folder name for an item, which is what ABS is actually good for.

    Its absolute `path` is in ABS's mount namespace and useless here, but
    `relPath` is the real on-disk directory below the library root — including
    characters _sanitise_path_component strips, which is why derivation cannot
    reproduce some paths at all (a folder named "Binti: The Night Masquerade").
    """
    abs_cfg = settings.get("audiobookshelf", {})
    if not abs_cfg.get("url") or not abs_cfg.get("api_key"):
        return None
    from .audiobookshelf import AudiobookshelfService

    probe.attempted += 1
    try:
        return await AudiobookshelfService(abs_cfg).get_item_rel_path(abs_id)
    except Exception as e:
        probe.record_failure(abs_id, e)
        return None


async def backfill_organized_paths() -> dict:
    """Fill book_formats.organized_path for rows that have none.

    Migration 19 records the path for anything organized from then on, which left
    every pre-existing row NULL — so the whole existing library could still only
    be located by guessing, which is what breaks delete and replace when a layout
    changes.

    NULL stays meaningful afterwards: "we do not know, so derive", which at least
    always tries. A recorded path that does not exist would be strictly worse,
    because it stops that fallback and sends resolve somewhere nothing will ever
    be. So a path is recorded only once its files have been seen.

    Idempotent: only NULL rows are touched, so it is safe to run on every startup
    and cheap once there is nothing left to do.
    """
    settings = await get_settings()
    root = Path(settings.get("general", {}).get("output_dir") or "/output")

    async with get_db() as db:
        rows = await (
            await db.execute(
                """SELECT bf.id, bf.type, bf.abs_id, b.title,
                          (SELECT a.name FROM authors a
                            JOIN book_authors ba ON ba.author_id = a.id
                            WHERE ba.book_id = b.id
                            ORDER BY ba.author_position LIMIT 1) AS author
                     FROM book_formats bf JOIN books b ON b.id = bf.book_id
                    WHERE bf.organized_path IS NULL"""
            )
        ).fetchall()

    if not rows:
        return {"located": 0, "ambiguous": 0, "unlocatable": 0, "total": 0}

    if not root.is_dir():
        logger.warning("backfill: output_dir %s is not a directory, skipping", root)
        return {"located": 0, "ambiguous": 0, "unlocatable": len(rows), "total": len(rows)}

    logger.info("backfill: %d format(s) have no recorded path, locating", len(rows))

    located = ambiguous = unlocatable = 0
    probe = _AbsProbe()
    for row in rows:
        candidates = [_historical_rel(row["author"] or "Unknown", row["title"] or "")]

        hits = _locate(root, candidates[0], row["type"])

        # Only ask ABS when the cheap offline guess failed. On this library that
        # is about one row in eleven, so the HTTP cost stays small.
        if not hits and row["abs_id"]:
            rel = await _abs_rel_path(row["abs_id"], settings, probe)
            if rel and rel not in candidates:
                candidates.append(rel)
                hits = _locate(root, rel, row["type"])

        if len(hits) == 1:
            async with get_db() as db:
                await db.execute(
                    "UPDATE book_formats SET organized_path = ? WHERE id = ?",
                    (str(hits[0]), row["id"]),
                )
                await db.commit()
            located += 1
        elif hits:
            # The same format under two prefixes is a real problem the user should
            # see, not something to pick a winner for.
            ambiguous += 1
            logger.warning(
                "backfill: %r (%s) found under %d prefixes, leaving unrecorded: %s",
                row["title"], row["type"], len(hits), [str(h) for h in hits],
            )
        else:
            unlocatable += 1

        # Yield between rows: this is thousands of NFS round trips and must not
        # monopolise the loop while the app is serving.
        await asyncio.sleep(0)

    probe.summarise()
    logger.info(
        "backfill: recorded %d, ambiguous %d, could not locate %d (of %d)",
        located, ambiguous, unlocatable, len(rows),
    )
    return {"located": located, "ambiguous": ambiguous,
            "unlocatable": unlocatable, "total": len(rows)}


async def migrate_type_dirs_to_template() -> str | None:
    """Express separate_type_dirs + the prefixes as an organize_path_template.

    Layout preserving by construction: {type_directory} resolves to the same
    audiobook_prefix/ebook_prefix the automatic level used, so the destination is
    unchanged for both formats. The prefixes are NOT removed — they are what
    {type_directory} reads, not legacy.

    Returns the template written, or None when there was nothing to do.
    """
    settings = await get_settings()
    general = settings.get("general", {}) or {}

    # Self-idempotent: anyone who already has a template has either been migrated
    # or opted in by hand, and must not be overwritten either way.
    if (general.get("organize_path_template") or "").strip():
        return None

    if general.get("separate_type_dirs", True):
        template = "{type_directory}/" + DEFAULT_PATH_TEMPLATE
        update = {"organize_path_template": template, "separate_type_dirs": False}
    else:
        template = DEFAULT_PATH_TEMPLATE
        update = {"organize_path_template": template}

    await save_settings({"general": update})
    logger.info(
        "settings: organize_path_template set to %r%s",
        template,
        " and separate_type_dirs turned off (the template now places that folder)"
        if "separate_type_dirs" in update else "",
    )
    return template
