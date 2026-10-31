import os
from contextlib import asynccontextmanager

import aiosqlite

DB_PATH = os.path.join(os.environ.get("DATA_DIR", "/data"), "athenaeum.db")

SCHEMA_VERSION = 1

SCHEMA_V1 = """
CREATE TABLE books (
    id              TEXT PRIMARY KEY,
    title           TEXT NOT NULL,
    cover_url       TEXT,
    metadata_source TEXT,
    metadata_url    TEXT,
    abs_checked_at  TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE authors (
    id         TEXT PRIMARY KEY,
    name       TEXT UNIQUE NOT NULL,
    bio        TEXT,
    image_url  TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX idx_authors_name ON authors(name);

CREATE TABLE author_links (
    id                  TEXT PRIMARY KEY,
    author_id           TEXT UNIQUE REFERENCES authors(id),
    hardcover_author_id TEXT UNIQUE,
    abs_author_id       TEXT UNIQUE,
    linked_at           TEXT
);

CREATE TABLE series (
    id          TEXT PRIMARY KEY,
    name        TEXT UNIQUE NOT NULL,
    description TEXT,
    total_books INTEGER,
    image_url   TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX idx_series_name ON series(name);

CREATE TABLE series_links (
    id                  TEXT PRIMARY KEY,
    series_id           TEXT UNIQUE REFERENCES series(id),
    hardcover_series_id TEXT UNIQUE,
    abs_series_id       TEXT UNIQUE,
    linked_at           TEXT
);

CREATE TABLE book_authors (
    id              TEXT PRIMARY KEY,
    book_id         TEXT NOT NULL REFERENCES books(id),
    author_id       TEXT NOT NULL REFERENCES authors(id),
    author_position INTEGER NOT NULL DEFAULT 1,
    created_at      TEXT NOT NULL,
    UNIQUE(book_id, author_id)
);
CREATE INDEX idx_book_authors_book   ON book_authors(book_id);
CREATE INDEX idx_book_authors_author ON book_authors(author_id);

CREATE TABLE book_series (
    id         TEXT PRIMARY KEY,
    book_id    TEXT NOT NULL REFERENCES books(id),
    series_id  TEXT NOT NULL REFERENCES series(id),
    position   TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(book_id, series_id)
);
CREATE INDEX idx_book_series_book   ON book_series(book_id);
CREATE INDEX idx_book_series_series ON book_series(series_id);

CREATE TABLE book_links (
    id             TEXT PRIMARY KEY,
    book_id        TEXT UNIQUE REFERENCES books(id),
    abs_id         TEXT UNIQUE,
    hardcover_id   TEXT UNIQUE,
    hardcover_slug TEXT,
    linked_at      TEXT NOT NULL
);
CREATE INDEX idx_book_links_book      ON book_links(book_id);
CREATE INDEX idx_book_links_hardcover ON book_links(hardcover_id);
CREATE INDEX idx_book_links_abs       ON book_links(abs_id);

CREATE TABLE requests (
    id               TEXT PRIMARY KEY,
    book_id          TEXT NOT NULL REFERENCES books(id),
    type             TEXT NOT NULL,
    status           TEXT NOT NULL,
    narrator         TEXT,
    isbn             TEXT,
    asin             TEXT,
    abs_id           TEXT,
    abs_url          TEXT,
    last_searched_at TEXT,
    search_count     INTEGER DEFAULT 0,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
CREATE INDEX idx_requests_book   ON requests(book_id);
CREATE INDEX idx_requests_status ON requests(status);

CREATE TABLE downloads (
    id              TEXT PRIMARY KEY,
    request_id      TEXT NOT NULL REFERENCES requests(id) ON DELETE CASCADE,
    title           TEXT,
    indexer         TEXT,
    guid            TEXT UNIQUE,
    info_url        TEXT,
    protocol        TEXT,
    size            INTEGER,
    download_client TEXT,
    download_id     TEXT,
    download_path   TEXT,
    status          TEXT,
    grabbed_at      TEXT NOT NULL
);

CREATE TABLE merge_jobs (
    id             TEXT PRIMARY KEY,
    request_id     TEXT REFERENCES requests(id) ON DELETE CASCADE,
    download_id    TEXT REFERENCES downloads(id) ON DELETE CASCADE,
    source_path    TEXT NOT NULL,
    file_count     INTEGER NOT NULL,
    merged_path    TEXT,
    organized_path TEXT,
    merge_error    TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);

CREATE TABLE metadata_cache (
    id           TEXT PRIMARY KEY,
    query        TEXT NOT NULL,
    source       TEXT NOT NULL,
    results_json TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    expires_at   TEXT NOT NULL
);
CREATE UNIQUE INDEX metadata_cache_query_source ON metadata_cache (query, source);
CREATE INDEX metadata_cache_expires ON metadata_cache (expires_at);

CREATE TABLE task_state (
    task        TEXT PRIMARY KEY,
    running     INTEGER NOT NULL DEFAULT 0,
    last_run    TEXT,
    last_result TEXT
);
"""


def _fold(s):
    """Lowercase + strip diacritics for accent-insensitive search."""
    import unicodedata
    if s is None:
        return None
    return unicodedata.normalize("NFD", s.lower()).encode("ascii", "ignore").decode("ascii")


@asynccontextmanager
async def get_db():
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute("PRAGMA busy_timeout=5000")
        await db.execute("PRAGMA foreign_keys=ON")
        await db.create_function("fold", 1, _fold)
        yield db


async def _run_migrations(db):
    # Migrations must run with FK enforcement OFF. Table rebuilds (CREATE new →
    # copy → DROP old → RENAME) fail under foreign_keys=ON whenever another table
    # holds references to the rebuilt one (e.g. requests.requested_by_user_id →
    # users.id) — and only on POPULATED databases, so fresh-DB test runs never see
    # it. Plain connections default to OFF, but get_db() turns it ON: pin it here
    # so migrations stay correct no matter what connection they are handed.
    await db.execute("PRAGMA foreign_keys=OFF")
    row = await (await db.execute("PRAGMA user_version")).fetchone()
    current = row[0]

    if current < 1:
        await db.executescript(SCHEMA_V1)
        await db.execute("PRAGMA user_version = 1")

    if current < 2:
        await db.execute("ALTER TABLE author_links ADD COLUMN hardcover_author_slug TEXT")
        await db.execute("ALTER TABLE series_links ADD COLUMN hardcover_series_slug TEXT")
        await db.execute("PRAGMA user_version = 2")

    if current < 3:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS book_formats (
                id                      TEXT PRIMARY KEY,
                book_id                 TEXT NOT NULL REFERENCES books(id),
                type                    TEXT NOT NULL,
                narrator                TEXT,
                abs_id                  TEXT,
                abs_url                 TEXT,
                fulfilled_by_request_id TEXT REFERENCES requests(id),
                created_at              TEXT NOT NULL,
                updated_at              TEXT NOT NULL,
                UNIQUE(book_id, type, narrator)
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_book_formats_book ON book_formats(book_id)")
        # Migrate existing in_library request rows into book_formats
        await db.execute("""
            INSERT OR IGNORE INTO book_formats
                (id, book_id, type, narrator, abs_id, abs_url, fulfilled_by_request_id, created_at, updated_at)
            SELECT id, book_id, type, narrator, abs_id, abs_url, NULL, created_at, updated_at
            FROM requests WHERE status = 'in_library'
        """)
        await db.execute("DELETE FROM requests WHERE status = 'in_library'")
        await db.execute("PRAGMA user_version = 3")

    if current < 4:
        # Fix: UNIQUE(book_id, type, narrator) allows multiple NULLs in SQLite.
        # Deduplicate then normalize narrator NULL -> '' and recreate with NOT NULL.
        await db.execute("""
            DELETE FROM book_formats WHERE id NOT IN (
                SELECT MIN(id) FROM book_formats GROUP BY book_id, type, COALESCE(narrator, '')
            )
        """)
        await db.execute("UPDATE book_formats SET narrator = '' WHERE narrator IS NULL")
        await db.execute("UPDATE requests SET narrator = '' WHERE narrator IS NULL")
        await db.execute("""
            CREATE TABLE book_formats_new (
                id                      TEXT PRIMARY KEY,
                book_id                 TEXT NOT NULL REFERENCES books(id),
                type                    TEXT NOT NULL,
                narrator                TEXT NOT NULL DEFAULT '',
                abs_id                  TEXT,
                abs_url                 TEXT,
                fulfilled_by_request_id TEXT REFERENCES requests(id),
                created_at              TEXT NOT NULL,
                updated_at              TEXT NOT NULL,
                UNIQUE(book_id, type, narrator)
            )
        """)
        await db.execute("INSERT INTO book_formats_new SELECT * FROM book_formats")
        await db.execute("DROP TABLE book_formats")
        await db.execute("ALTER TABLE book_formats_new RENAME TO book_formats")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_book_formats_book ON book_formats(book_id)")
        await db.execute("PRAGMA user_version = 4")

    if current < 5:
        await db.execute("ALTER TABLE books ADD COLUMN release_date TEXT")
        await db.execute("PRAGMA user_version = 5")

    if current < 6:
        await db.execute("ALTER TABLE series ADD COLUMN show_secondary_works INTEGER DEFAULT 0")
        await db.execute("PRAGMA user_version = 6")

    if current < 7:
        await db.execute("ALTER TABLE books ADD COLUMN release_date_fetched INTEGER DEFAULT 0")
        await db.execute("PRAGMA user_version = 7")

    if current < 8:
        # ABS items have exactly one narrator — collapse UNIQUE(book_id, type, narrator)
        # to UNIQUE(book_id, type). Keep the row with a non-empty narrator per (book_id, type);
        # fall back to MIN(id) when all are empty.
        await db.execute("""
            DELETE FROM book_formats WHERE id NOT IN (
                SELECT COALESCE(
                    MIN(CASE WHEN narrator != '' THEN id END),
                    MIN(id)
                )
                FROM book_formats GROUP BY book_id, type
            )
        """)
        await db.execute("""
            CREATE TABLE book_formats_new (
                id                      TEXT PRIMARY KEY,
                book_id                 TEXT NOT NULL REFERENCES books(id),
                type                    TEXT NOT NULL,
                narrator                TEXT NOT NULL DEFAULT '',
                abs_id                  TEXT,
                abs_url                 TEXT,
                fulfilled_by_request_id TEXT REFERENCES requests(id),
                created_at              TEXT NOT NULL,
                updated_at              TEXT NOT NULL,
                UNIQUE(book_id, type)
            )
        """)
        await db.execute("INSERT INTO book_formats_new SELECT * FROM book_formats")
        await db.execute("DROP TABLE book_formats")
        await db.execute("ALTER TABLE book_formats_new RENAME TO book_formats")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_book_formats_book ON book_formats(book_id)")
        await db.execute("PRAGMA user_version = 8")

    if current < 9:
        await db.execute("""
            CREATE TABLE users (
                id                    TEXT PRIMARY KEY,
                username              TEXT NOT NULL UNIQUE,
                email                 TEXT,
                password_hash         TEXT,
                role                  TEXT NOT NULL DEFAULT 'user',
                oidc_sub              TEXT UNIQUE,
                force_password_change INTEGER NOT NULL DEFAULT 0,
                created_at            TEXT NOT NULL,
                updated_at            TEXT NOT NULL
            )
        """)
        await db.execute("CREATE INDEX idx_users_username ON users(username)")
        await db.execute("CREATE INDEX idx_users_oidc_sub ON users(oidc_sub)")
        await db.execute("ALTER TABLE requests ADD COLUMN requested_by_user_id TEXT REFERENCES users(id)")
        await db.execute("PRAGMA user_version = 9")

    if current < 10:
        # Recreate book_formats with ON DELETE SET NULL on fulfilled_by_request_id
        # so that deleting a request doesn't violate the FK when the format still exists.
        await db.execute("""
            CREATE TABLE book_formats_new (
                id                      TEXT PRIMARY KEY,
                book_id                 TEXT NOT NULL REFERENCES books(id),
                type                    TEXT NOT NULL,
                narrator                TEXT NOT NULL DEFAULT '',
                abs_id                  TEXT,
                abs_url                 TEXT,
                fulfilled_by_request_id TEXT REFERENCES requests(id) ON DELETE SET NULL,
                created_at              TEXT NOT NULL,
                updated_at              TEXT NOT NULL,
                UNIQUE(book_id, type)
            )
        """)
        await db.execute("INSERT INTO book_formats_new SELECT * FROM book_formats")
        await db.execute("DROP TABLE book_formats")
        await db.execute("ALTER TABLE book_formats_new RENAME TO book_formats")
        await db.execute("CREATE INDEX idx_book_formats_book ON book_formats(book_id)")
        await db.execute("PRAGMA user_version = 10")

    if current < 11:
        await db.execute("""
            CREATE TABLE series_downloads (
                id              TEXT PRIMARY KEY,
                series_id       TEXT NOT NULL REFERENCES series(id),
                type            TEXT NOT NULL DEFAULT 'ebook',
                title           TEXT,
                indexer         TEXT,
                guid            TEXT UNIQUE,
                info_url        TEXT,
                protocol        TEXT,
                size            INTEGER,
                download_client TEXT,
                download_id     TEXT,
                download_path   TEXT,
                status          TEXT NOT NULL DEFAULT 'snatched',
                grabbed_at      TEXT NOT NULL,
                updated_at      TEXT NOT NULL
            )
        """)
        await db.execute("CREATE INDEX idx_series_downloads_series ON series_downloads(series_id)")
        await db.execute("PRAGMA user_version = 11")

    if current < 12:
        await db.execute("ALTER TABLE series_downloads ADD COLUMN proposed_mappings TEXT")
        await db.execute("PRAGMA user_version = 12")

    if current < 13:
        await db.execute("ALTER TABLE books ADD COLUMN metadata_refreshed_at TEXT")
        await db.execute("PRAGMA user_version = 13")

    if current < 14:
        await db.execute("""
            CREATE TABLE request_events (
                id          TEXT PRIMARY KEY,
                request_id  TEXT NOT NULL,
                book_id     TEXT NOT NULL,
                event_type  TEXT NOT NULL,
                detail      TEXT,
                created_at  TEXT NOT NULL
            )
        """)
        await db.execute("CREATE INDEX idx_request_events_request ON request_events(request_id)")
        await db.execute("CREATE INDEX idx_request_events_book    ON request_events(book_id)")
        await db.execute("PRAGMA user_version = 14")

    if current < 15:
        # OIDC identity is (issuer, subject), not subject alone: the same `sub` value
        # can be minted by different issuers, so a bare UNIQUE(oidc_sub) would let one
        # issuer's user collide with (and inherit the account of) another's. Add
        # oidc_iss and rebuild the table so the identity key is the (oidc_iss, oidc_sub)
        # pair — dropping the standalone UNIQUE(oidc_sub).
        await db.execute("""
            CREATE TABLE users_new (
                id                    TEXT PRIMARY KEY,
                username              TEXT NOT NULL UNIQUE,
                email                 TEXT,
                password_hash         TEXT,
                role                  TEXT NOT NULL DEFAULT 'user',
                oidc_sub              TEXT,
                oidc_iss              TEXT,
                force_password_change INTEGER NOT NULL DEFAULT 0,
                created_at            TEXT NOT NULL,
                updated_at            TEXT NOT NULL,
                UNIQUE(oidc_iss, oidc_sub)
            )
        """)
        await db.execute("""
            INSERT INTO users_new
                (id, username, email, password_hash, role, oidc_sub, oidc_iss,
                 force_password_change, created_at, updated_at)
            SELECT id, username, email, password_hash, role, oidc_sub, NULL,
                   force_password_change, created_at, updated_at
            FROM users
        """)
        await db.execute("DROP TABLE users")
        await db.execute("ALTER TABLE users_new RENAME TO users")
        await db.execute("CREATE INDEX idx_users_username ON users(username)")
        await db.execute("CREATE INDEX idx_users_oidc ON users(oidc_iss, oidc_sub)")
        await db.execute("PRAGMA user_version = 15")

    if current < 16:
        # Unify `downloads` and `series_downloads`. They were near-identical tables
        # that had already drifted: separate poller loops, separate organizer entry
        # points, and two different words for "done" ('completed' vs 'downloaded').
        # One table with a `kind` discriminator means every later fix is written once.
        #
        # Uniqueness moves from a global UNIQUE(guid) to per-scope pairs. The global
        # constraint could not survive the merge (a guid present in both tables would
        # collide) and was wrong anyway: it stopped the same release ever being
        # recorded against two different requests. SQLite treats NULLs as distinct in
        # a UNIQUE, so series rows (request_id NULL) do not constrain request rows,
        # and vice versa.
        await db.execute("""
            CREATE TABLE downloads_new (
                id                TEXT PRIMARY KEY,
                kind              TEXT NOT NULL DEFAULT 'request',
                request_id        TEXT REFERENCES requests(id) ON DELETE CASCADE,
                series_id         TEXT REFERENCES series(id),
                type              TEXT,
                title             TEXT,
                indexer           TEXT,
                guid              TEXT,
                info_url          TEXT,
                protocol          TEXT,
                size              INTEGER,
                download_client   TEXT,
                download_id       TEXT,
                download_path     TEXT,
                proposed_mappings TEXT,
                status            TEXT,
                grabbed_at        TEXT NOT NULL,
                updated_at        TEXT NOT NULL,
                UNIQUE(request_id, guid),
                UNIQUE(series_id, guid)
            )
        """)
        await db.execute("""
            INSERT INTO downloads_new
                (id, kind, request_id, series_id, type, title, indexer, guid,
                 info_url, protocol, size, download_client, download_id,
                 download_path, proposed_mappings, status, grabbed_at, updated_at)
            SELECT id, 'request', request_id, NULL, NULL, title, indexer, guid,
                   info_url, protocol, size, download_client, download_id,
                   download_path, NULL, status, grabbed_at, grabbed_at
            FROM downloads
        """)
        # The two tables used 'completed' for different things: a finished
        # DOWNLOAD in `downloads`, but a fully ORGANISED pack in series_downloads,
        # which called a finished download 'downloaded'. Mapping downloaded ->
        # completed alone would collapse the series terminal state into a
        # mid-pipeline one, and the startup sweep would re-organise finished packs.
        # So rename both: downloaded -> completed (download finished, matching
        # `downloads`) and completed -> organized (the pack terminal state).
        # A single CASE is safe because SQL evaluates it against the source value.
        await db.execute("""
            INSERT INTO downloads_new
                (id, kind, request_id, series_id, type, title, indexer, guid,
                 info_url, protocol, size, download_client, download_id,
                 download_path, proposed_mappings, status, grabbed_at, updated_at)
            SELECT id, 'series_pack', NULL, series_id, type, title, indexer, guid,
                   info_url, protocol, size, download_client, download_id,
                   download_path, proposed_mappings,
                   CASE status
                       WHEN 'downloaded' THEN 'completed'
                       WHEN 'completed' THEN 'organized'
                       ELSE status
                   END,
                   grabbed_at, updated_at
            FROM series_downloads
        """)
        await db.execute("DROP TABLE downloads")
        await db.execute("DROP TABLE series_downloads")
        await db.execute("ALTER TABLE downloads_new RENAME TO downloads")
        await db.execute("CREATE INDEX idx_downloads_request ON downloads(request_id)")
        await db.execute("CREATE INDEX idx_downloads_series  ON downloads(series_id)")
        await db.execute("CREATE INDEX idx_downloads_status  ON downloads(status)")
        await db.execute("PRAGMA user_version = 16")

    if current < 17:
        # ABS reports whole-number sequences as floats, so positions arrived as
        # '1.0' and were stored verbatim: a shelf showed '1' for most books and
        # '1.0' for the ones that happened to come through that way, and the decimal
        # was written back out to ABS and the opf sidecar. The write paths normalise
        # now; this is the backlog (ath-099).
        #
        # Only values whose fractional part is zero. A real fraction is a novella
        # (3.5) and must survive, and non-numeric sequences like '1-2' are left
        # alone — hence the GLOB guard rather than a blanket CAST, which would
        # silently rewrite anything unparseable to '0'.
        await db.execute("""
            UPDATE book_series
               SET position = CAST(CAST(position AS INTEGER) AS TEXT)
             WHERE position IS NOT NULL
               AND position != ''
               AND position GLOB '[0-9]*.[0]*'
               AND CAST(position AS REAL) = CAST(position AS INTEGER)
        """)
        await db.execute("PRAGMA user_version = 17")

    if current < 18:
        # Download history has to outlive the things it describes. request_id was
        # ON DELETE CASCADE, so deleting a request destroyed the record of what had
        # been grabbed for it — demonstrated twice on production, once on a download
        # that had succeeded, where the release title, indexer, guid and path all
        # went with the request.
        #
        # So: no foreign keys at all, which is exactly why request_events survives
        # everything. A dangling request_id or book_id is the intended outcome, not
        # a defect — it means the request or book is gone and the history is not.
        # book_id is added so a surviving row can still be traced to its book, and
        # is backfilled from requests while those rows still exist.
        #
        # grab_source and relevance_score record WHY a release was chosen, so a bad
        # automatic grab can be traced back to the threshold that let it through.
        # failure_reason is what the download client said when it gave up.
        await db.execute("""
            CREATE TABLE downloads_new (
                id                TEXT PRIMARY KEY,
                kind              TEXT NOT NULL DEFAULT 'request',
                request_id        TEXT,
                book_id           TEXT,
                series_id         TEXT,
                type              TEXT,
                title             TEXT,
                indexer           TEXT,
                guid              TEXT,
                info_url          TEXT,
                protocol          TEXT,
                size              INTEGER,
                download_client   TEXT,
                download_id       TEXT,
                download_path     TEXT,
                proposed_mappings TEXT,
                status            TEXT,
                grab_source       TEXT,
                relevance_score   INTEGER,
                failure_reason    TEXT,
                grabbed_at        TEXT NOT NULL,
                updated_at        TEXT NOT NULL,
                UNIQUE(request_id, guid),
                UNIQUE(series_id, guid)
            )
        """)
        await db.execute("""
            INSERT INTO downloads_new
                (id, kind, request_id, book_id, series_id, type, title, indexer,
                 guid, info_url, protocol, size, download_client, download_id,
                 download_path, proposed_mappings, status, grab_source,
                 relevance_score, failure_reason, grabbed_at, updated_at)
            SELECT d.id, d.kind, d.request_id,
                   (SELECT r.book_id FROM requests r WHERE r.id = d.request_id),
                   d.series_id, d.type, d.title, d.indexer, d.guid, d.info_url,
                   d.protocol, d.size, d.download_client, d.download_id,
                   d.download_path, d.proposed_mappings, d.status,
                   NULL, NULL, NULL, d.grabbed_at, d.updated_at
            FROM downloads d
        """)
        await db.execute("DROP TABLE downloads")
        await db.execute("ALTER TABLE downloads_new RENAME TO downloads")
        await db.execute("CREATE INDEX idx_downloads_request ON downloads(request_id)")
        await db.execute("CREATE INDEX idx_downloads_book    ON downloads(book_id)")
        await db.execute("CREATE INDEX idx_downloads_series  ON downloads(series_id)")
        await db.execute("CREATE INDEX idx_downloads_status  ON downloads(status)")
        await db.execute("CREATE INDEX idx_downloads_grabbed ON downloads(grabbed_at)")
        await db.execute("PRAGMA user_version = 18")

    if current < 19:
        # Record where a format was actually organized to.
        #
        # Until now the destination was only ever re-derived from the book's author
        # and title, which resolve_format_files openly called a guess: a Hardcover
        # title rewrite already orphaned the files from delete. Making the layout
        # user-configurable (ath-b9k.4) turns that from a corner case into a
        # certainty — the moment someone edits their template, every previously
        # organized book becomes unfindable, so delete would silently do nothing
        # and a replacement could not supersede the old copy.
        #
        # Nullable, and derivation stays as the fallback: existing rows have no
        # recorded path and must keep working.
        await db.execute("ALTER TABLE book_formats ADD COLUMN organized_path TEXT")
        await db.execute("PRAGMA user_version = 19")

    await db.commit()


async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await _run_migrations(db)
