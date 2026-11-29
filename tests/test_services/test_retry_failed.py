"""Retrying a failed request: why it failed, and which retry is the right one.

Two unrelated things both leave a request with status 'failed':

  1. the download never landed (the release was fake, the RARs did not verify,
     the torrent errored), or
  2. the download landed and the organize step broke.

Before ath-b9k.5 the UI offered one "Retry all failed" button, which only ever
re-ran organize. For case 1 that logs "no download_path" and changes nothing,
which reads as the retry being broken; and the reason the download failed was
discarded entirely, so finding out meant querying the downloader by hand before
its own history pruned the entry.

These tests pin the three halves of the fix: the clients surface a reason, the
eligibility rule tells the two cases apart, and a retry cannot re-snatch the
release that already failed.
"""
import aiosqlite
import pytest

from app.services.auto_search import SEARCHABLE_REQUEST_SQL
from app.services.download_clients import _QBIT_FAILURE_REASONS, _qbit_state


# ── Clients report why ─────────────────────────────────────────────────────────

class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


class _FakeHttpx:
    """Stands in for httpx.AsyncClient. `handler(params)` returns the JSON body."""

    def __init__(self, handler):
        self._handler = handler

    def __call__(self, **_kw):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return False

    async def get(self, _url, params=None, **_kw):
        return _FakeResponse(self._handler(params or {}))

    async def post(self, _url, **kw):
        return _FakeResponse(self._handler(kw.get("json") or {}))


class TestFailureReasonFromClients:
    """Each client's check() must carry a reason when it reports 'failed'."""

    @staticmethod
    def _sab(monkeypatch, fail_message):
        from app.services.download_clients import SABnzbdClient

        def handler(params):
            if params.get("mode") == "queue":
                return {"queue": {"slots": []}}
            return {"history": {"slots": [{
                "nzo_id": "nzo1", "status": "Failed",
                "fail_message": fail_message, "storage": "",
            }]}}

        monkeypatch.setattr("app.services.download_clients.httpx.AsyncClient",
                            _FakeHttpx(handler))
        return SABnzbdClient({"url": "http://sab", "api_key": "key"})

    @pytest.mark.asyncio
    async def test_sabnzbd_passes_through_fail_message(self, monkeypatch):
        """SABnzbd's fail_message is the only place the real cause appears."""
        client = self._sab(monkeypatch, "Unpacking failed, write error or disk full?")
        res = await client.check("nzo1")
        assert res["status"] == "failed"
        assert res["reason"] == "Unpacking failed, write error or disk full?"

    @pytest.mark.asyncio
    async def test_sabnzbd_blank_fail_message_is_none_not_empty_string(self, monkeypatch):
        """An empty reason must not be stored; 'failed' with reason '' reads as a bug."""
        client = self._sab(monkeypatch, "   ")
        assert (await client.check("nzo1"))["reason"] is None

    def test_qbit_failure_reasons_cover_every_failing_state(self):
        """If _qbit_state learns a new failing state, it needs a reason too."""
        for state, reason in _QBIT_FAILURE_REASONS.items():
            assert _qbit_state(state) == "failed", f"{state} is not a failing state"
            assert reason

        # The other direction: no failing state may be left without a reason.
        known_states = [
            "error", "missingFiles", "uploading", "stalledUP", "forcedUP", "pausedUP",
            "queuedUP", "downloading", "stalledDL", "metaDL", "queuedDL", "pausedDL",
            "checkingDL", "checkingUP", "allocating", "moving",
        ]
        unexplained = [
            s for s in known_states
            if _qbit_state(s) == "failed" and s not in _QBIT_FAILURE_REASONS
        ]
        assert not unexplained, f"failing qBittorrent states with no reason: {unexplained}"

    @pytest.mark.asyncio
    async def test_deluge_requests_the_message_field(self, monkeypatch):
        """Deluge only returns fields you ask for, so 'message' must be requested."""
        from app.services.download_clients import DelugeClient

        asked = {}

        async def fake_login(self, client):
            return None

        async def fake_call(self, client, method, params):
            asked["fields"] = params[1]
            return {"state": "Error", "progress": 0, "save_path": "", "name": "x",
                    "eta": 0, "download_payload_rate": 0, "total_size": 0,
                    "message": "Error: No space left on device"}

        monkeypatch.setattr("app.services.download_clients.httpx.AsyncClient",
                            _FakeHttpx(lambda _p: {}))
        monkeypatch.setattr(DelugeClient, "_login", fake_login)
        monkeypatch.setattr(DelugeClient, "_call", fake_call)

        res = await DelugeClient({"url": "http://deluge", "password": "pw"}).check("abc")
        assert "message" in asked["fields"], "check() must request the message field"
        assert res["status"] == "failed"
        assert res["reason"] == "Error: No space left on device"


class TestPollerPersistsTheReason:
    @pytest.mark.asyncio
    async def test_failure_reason_lands_on_the_download_row(self, db_path, monkeypatch):
        """The column is only useful if the monitor actually writes to it."""
        import app.main as main

        async with aiosqlite.connect(db_path) as db:
            await db.execute(
                "INSERT INTO books (id, title, created_at, updated_at)"
                " VALUES ('b1','Pines','t','t')"
            )
            await db.execute(
                "INSERT INTO requests (id, book_id, type, status, created_at, updated_at)"
                " VALUES ('r1','b1','ebook','snatched','t','t')"
            )
            await db.execute(
                """INSERT INTO downloads
                     (id, kind, request_id, book_id, type, title, guid, protocol,
                      download_client, download_id, status, grabbed_at, updated_at)
                   VALUES ('d1','request','r1','b1','ebook','Pines epub','guid-1',
                           'usenet','sabnzbd','nzo1','downloading','t','t')"""
            )
            await db.commit()

        class FakeClient:
            async def check(self, _id):
                return {"status": "failed", "reason": "RAR files failed to verify"}

        async def fake_settings():
            return {"download_clients": {}}

        monkeypatch.setattr(main, "get_settings", fake_settings)
        monkeypatch.setattr("app.services.download_clients.get_client_for_download",
                            lambda settings, name: (FakeClient(), name))
        await main._download_monitor_tick()

        async with aiosqlite.connect(db_path) as db:
            db.row_factory = aiosqlite.Row
            row = await (await db.execute(
                "SELECT status, failure_reason FROM downloads WHERE id='d1'"
            )).fetchone()
            req = await (await db.execute(
                "SELECT status FROM requests WHERE id='r1'"
            )).fetchone()

        assert row["status"] == "failed"
        assert row["failure_reason"] == "RAR files failed to verify"
        assert req["status"] == "failed", "the request must follow the download down"


# ── Eligibility tells the two failures apart ───────────────────────────────────

ELIGIBLE_SQL = (
    "SELECT r.id FROM requests r WHERE " + SEARCHABLE_REQUEST_SQL
)


async def _seed(db, status, download_status):
    """One book, one request in `status`, optionally one download in `download_status`."""
    await db.execute(
        "INSERT INTO books (id, title, created_at, updated_at) VALUES ('b1','Pines','t','t')"
    )
    await db.execute(
        "INSERT INTO requests (id, book_id, type, status, created_at, updated_at)"
        " VALUES ('r1','b1','ebook',?,'t','t')", (status,)
    )
    if download_status:
        await db.execute(
            """INSERT INTO downloads
                 (id, kind, request_id, book_id, type, title, guid, status,
                  download_path, grabbed_at, updated_at)
               VALUES ('d1','request','r1','b1','ebook','Pines epub','guid-1',?,
                       ?, '2026-01-01T00:00:00','t')""",
            (download_status, "/dl/Pines" if download_status != "failed" else ""),
        )
    await db.commit()


class TestSearchEligibility:
    """The rule the retry-search button and the scheduler both run on."""

    @pytest.mark.asyncio
    async def test_a_waiting_request_is_eligible(self, db_path):
        async with aiosqlite.connect(db_path) as db:
            db.row_factory = aiosqlite.Row
            await _seed(db, "requested", None)
            rows = await (await db.execute(ELIGIBLE_SQL)).fetchall()
        assert [r["id"] for r in rows] == ["r1"]

    @pytest.mark.asyncio
    async def test_failed_download_is_eligible(self, db_path):
        """Nothing on disk, so searching again is the only way forward."""
        async with aiosqlite.connect(db_path) as db:
            db.row_factory = aiosqlite.Row
            await _seed(db, "failed", "failed")
            rows = await (await db.execute(ELIGIBLE_SQL)).fetchall()
        assert [r["id"] for r in rows] == ["r1"]

    @pytest.mark.asyncio
    async def test_failed_organize_is_not_eligible(self, db_path):
        """The file arrived. Searching again would fetch a second copy of it."""
        async with aiosqlite.connect(db_path) as db:
            db.row_factory = aiosqlite.Row
            await _seed(db, "failed", "completed")
            rows = await (await db.execute(ELIGIBLE_SQL)).fetchall()
        assert rows == [], "a request that failed while organizing must not be re-searched"

    @pytest.mark.asyncio
    async def test_only_the_latest_download_decides(self, db_path):
        """An older failure must not make a request whose retry succeeded eligible."""
        async with aiosqlite.connect(db_path) as db:
            db.row_factory = aiosqlite.Row
            await _seed(db, "failed", "failed")
            await db.execute(
                """INSERT INTO downloads
                     (id, kind, request_id, book_id, type, title, guid, status,
                      download_path, grabbed_at, updated_at)
                   VALUES ('d2','request','r1','b1','ebook','Pines epub v2','guid-2',
                           'completed','/dl/Pines','2026-02-01T00:00:00','t')"""
            )
            await db.commit()
            rows = await (await db.execute(ELIGIBLE_SQL)).fetchall()
        assert rows == [], "the newest download completed, so organize is the retry"

    @pytest.mark.asyncio
    async def test_a_completed_request_is_never_eligible(self, db_path):
        async with aiosqlite.connect(db_path) as db:
            db.row_factory = aiosqlite.Row
            await _seed(db, "completed", "completed")
            rows = await (await db.execute(ELIGIBLE_SQL)).fetchall()
        assert rows == []

    @pytest.mark.asyncio
    async def test_failed_with_no_download_at_all_is_not_eligible(self, db_path):
        """A request that failed before anything was ever grabbed has no latest
        download, so the subquery is NULL and the rule says no. The scheduler
        still picks it up through status 'requested' if it is reset."""
        async with aiosqlite.connect(db_path) as db:
            db.row_factory = aiosqlite.Row
            await _seed(db, "failed", None)
            rows = await (await db.execute(ELIGIBLE_SQL)).fetchall()
        assert rows == []
