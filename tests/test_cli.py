from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path
from types import TracebackType

import pytest
from typer.testing import CliRunner

from search_iwara import __version__, cli
from search_iwara.crawler import RetriesExhaustedError
from search_iwara.models import ListingPage
from search_iwara.parsers import ParserDriftError
from search_iwara.services import sync_lock
from search_iwara.storage import SCHEMA_VERSION
from tests.test_services import FakeClient

runner = CliRunner()


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("SEARCH_IWARA_DB", "SEARCH_IWARA_PROXY", "SEARCH_IWARA_REQUEST_CONCURRENCY"):
        monkeypatch.delenv(name, raising=False)


def install_client(monkeypatch: pytest.MonkeyPatch, client: FakeClient) -> None:
    class Wrapper:
        def __init__(self, settings: object) -> None:
            self.client = client

        async def __aenter__(self) -> FakeClient:
            return self.client

        async def __aexit__(
            self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
        ) -> None:
            return None

    monkeypatch.setattr(cli, "Oreno3dClient", Wrapper)


def invoke(*args: str) -> tuple[int, str]:
    result = runner.invoke(cli.app, list(args))
    return result.exit_code, result.output


def test_version() -> None:
    code, output = invoke("--version")
    assert code == 0
    assert __version__ in output


def test_db_migrate_and_refresh(tmp_path: Path) -> None:
    db = tmp_path / "db.sqlite3"
    code, output = invoke("db", "migrate", "--db-path", str(db))
    assert code == 0
    assert f"schema v{SCHEMA_VERSION}" in output
    code, output = invoke("db", "migrate", "--db-path", str(db))
    assert "0 migration(s)" in output
    code, _ = invoke("db", "refresh", "--db-path", str(db))
    assert code == 0


def test_db_migrate_schema_mismatch_exits_cleanly_without_modifying_db(tmp_path: Path) -> None:
    db = tmp_path / "db.sqlite3"
    code, _ = invoke("db", "migrate", "--db-path", str(db))
    assert code == 0

    future = SCHEMA_VERSION + 1
    conn = sqlite3.connect(db)
    try:
        conn.execute(f"PRAGMA user_version = {future}")
        conn.commit()
    finally:
        conn.close()

    before_sha256 = hashlib.sha256(db.read_bytes()).hexdigest()
    result = runner.invoke(cli.app, ["db", "migrate", "--db-path", str(db)])

    assert result.exit_code == cli.EXIT_FAILURES
    assert result.stdout == ""
    assert "Traceback" not in result.stderr
    assert "SchemaVersionError" not in result.stderr
    assert f"v{future}" in result.stderr
    assert f"v{SCHEMA_VERSION}" in result.stderr
    assert "upgrade search-iwara" in result.stderr
    assert result.stderr.count("restore a backup") == 1
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before_sha256


def test_db_migrate_schema_mismatch_caught_after_lock_acquisition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "db.sqlite3"
    code, _ = invoke("db", "migrate", "--db-path", str(db))
    assert code == 0

    future = SCHEMA_VERSION + 1
    conn = sqlite3.connect(db)
    try:
        conn.execute(f"PRAGMA user_version = {future}")
        conn.commit()
    finally:
        conn.close()

    # Simulate DB appearing below target schema during the read-only peek, then newer under the lock
    monkeypatch.setattr(cli, "_peek_schema_version", lambda _path: SCHEMA_VERSION - 1)
    result = runner.invoke(cli.app, ["db", "migrate", "--db-path", str(db)])
    assert result.exit_code == cli.EXIT_FAILURES
    assert "Traceback" not in result.stderr
    assert f"v{future}" in result.stderr
    assert "restore a backup" in result.stderr


def test_db_migrate_busy_db_at_and_below_target_schema(tmp_path: Path) -> None:
    # 1. Busy DB already at target schema succeeds without contending on sync_lock (web ExecStartPre)
    current_db = tmp_path / "current.sqlite3"
    code, _ = invoke("db", "migrate", "--db-path", str(current_db))
    assert code == 0
    with sync_lock(current_db):
        code, output = invoke("db", "migrate", "--db-path", str(current_db))
    assert code == 0
    assert "0 migration(s)" in output

    # 2. Busy DB below target schema exits with EXIT_LOCKED (75) and migrates once released
    older_db = tmp_path / "older.sqlite3"
    code, _ = invoke("db", "migrate", "--db-path", str(older_db))
    assert code == 0
    conn = sqlite3.connect(older_db)
    try:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION - 1}")
        conn.commit()
    finally:
        conn.close()

    with sync_lock(older_db):
        locked_code, locked_out = invoke("db", "migrate", "--db-path", str(older_db))
    assert locked_code == cli.EXIT_LOCKED
    assert "another sync is running" in locked_out

    code, output = invoke("db", "migrate", "--db-path", str(older_db))
    assert code == 0
    assert "1 migration(s)" in output

    # 3. Missing (brand-new) DB also requires the write lock before creating and migrating
    fresh_db = tmp_path / "fresh.sqlite3"
    with sync_lock(fresh_db):
        fresh_locked_code, fresh_locked_out = invoke("db", "migrate", "--db-path", str(fresh_db))
    assert fresh_locked_code == cli.EXIT_LOCKED
    assert "another sync is running" in fresh_locked_out
    assert not fresh_db.exists()


def test_db_backup_rotates(tmp_path: Path) -> None:
    db = tmp_path / "db.sqlite3"
    invoke("db", "migrate", "--db-path", str(db))
    backups = tmp_path / "backups"
    backups.mkdir()
    for stamp in ("20200101T000000Z", "20200102T000000Z"):
        (backups / f"db-{stamp}.sqlite3").write_bytes(b"old")
    code, output = invoke("db", "backup", "--db-path", str(db), "--dest", str(backups), "--keep", "2")
    assert code == 0, output
    remaining = sorted(path.name for path in backups.iterdir())
    assert remaining[0] == "db-20200102T000000Z.sqlite3"
    assert len(remaining) == 2
    copy = sqlite3.connect(backups / remaining[1])
    assert copy.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    copy.close()


def test_db_backup_without_database(tmp_path: Path) -> None:
    code, output = invoke("db", "backup", "--db-path", str(tmp_path / "missing.sqlite3"))
    assert code == 1
    assert "no database" in output


def test_db_backup_compressed_rotates_legacy_and_guards_disk_space(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import gzip
    import shutil

    db = tmp_path / "db.sqlite3"
    invoke("db", "migrate", "--db-path", str(db))
    backups = tmp_path / "backups"
    backups.mkdir()
    (backups / "db-20200101T000000Z.sqlite3").write_bytes(b"legacy1")
    (backups / "db-20200102T000000Z.sqlite3").write_bytes(b"legacy2")
    (backups / "db-stale.sqlite3.partial").write_bytes(b"partial")

    code, output = invoke(
        "db", "backup", "--compress", "--db-path", str(db), "--dest", str(backups), "--keep", "2"
    )
    assert code == 0, output
    remaining = sorted(path.name for path in backups.iterdir())
    assert len(remaining) == 2
    assert remaining[0] == "db-20200102T000000Z.sqlite3"
    assert remaining[1].endswith(".sqlite3.gz")

    restored = tmp_path / "restored.sqlite3"
    restored.write_bytes(gzip.decompress((backups / remaining[1]).read_bytes()))
    copy = sqlite3.connect(restored)
    assert copy.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    copy.close()

    # Simulate critically full disk: both backup and sync fail fast before writing
    from typing import NamedTuple

    class _Usage(NamedTuple):
        total: int
        used: int
        free: int

    monkeypatch.setattr(shutil, "disk_usage", lambda _p: _Usage(10 * 1024**3, 10 * 1024**3 - 1024, 1024))
    low_code, low_out = invoke("db", "backup", "--db-path", str(db), "--dest", str(backups), "--keep", "2")
    assert low_code == 1
    assert "insufficient free disk space" in low_out
    sync_code, sync_out = invoke("sync", "latest", "--db-path", str(db))
    assert sync_code == 1
    assert "insufficient free disk space" in sync_out


def test_sync_latest_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_client(monkeypatch, FakeClient([3, 2, 1]))
    code, output = invoke("sync", "latest", "--db-path", str(tmp_path / "db.sqlite3"), "--stable-pages", "1")
    assert code == 0, output
    assert "new=3" in output


@pytest.mark.parametrize("mode", ["latest", "full"])
def test_no_migrate_never_runs_migrations_on_the_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    db_path = tmp_path / "catalogue #1?.sqlite3"
    assert invoke("db", "migrate", "--db-path", str(db_path))[0] == 0
    install_client(monkeypatch, FakeClient([2, 1]))

    def unexpected_migration(_connection: sqlite3.Connection) -> None:
        pytest.fail("a scheduled sync must never run migrations")

    monkeypatch.setattr("search_iwara.storage.crawl_store.migrate", unexpected_migration)
    code, output = invoke("sync", mode, "--no-migrate", "--db-path", str(db_path), "--max-pages", "1")
    assert code == 0, output
    assert "new=2" in output


def test_no_migrate_cannot_recreate_a_database_removed_during_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "existing.sqlite3"
    assert invoke("db", "migrate", "--db-path", str(db_path))[0] == 0
    original_connect = sqlite3.connect

    def remove_before_open(*args: object, **kwargs: object) -> sqlite3.Connection:
        db_path.unlink()
        return original_connect(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(sqlite3, "connect", remove_before_open)
    code, _ = invoke("sync", "latest", "--no-migrate", "--db-path", str(db_path))
    assert code == cli.EXIT_FAILURES
    assert not db_path.exists()


def test_no_migrate_does_not_enable_wal_on_rejected_schema(tmp_path: Path) -> None:
    db_path = tmp_path / "old.sqlite3"
    connection = sqlite3.connect(db_path)
    try:
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("PRAGMA user_version=1")
    finally:
        connection.close()
    original = db_path.read_bytes()
    code, _ = invoke("sync", "latest", "--no-migrate", "--db-path", str(db_path))
    assert code == cli.EXIT_FAILURES
    assert db_path.read_bytes() == original


def test_sync_latest_no_migrate_protects_old_missing_and_newer_schemas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class NeverCalledClient(FakeClient):
        async def fetch_listing_page(self, page: int) -> ListingPage:
            raise AssertionError("network must not be called when schema check fails")

    # 1. Old-schema DB: --no-migrate fails without touching the DB file
    old_db = tmp_path / "old.sqlite3"
    code, _ = invoke("db", "migrate", "--db-path", str(old_db))
    assert code == 0
    conn = sqlite3.connect(old_db)
    try:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION - 1}")
        conn.commit()
    finally:
        conn.close()
    old_sha = hashlib.sha256(old_db.read_bytes()).hexdigest()

    install_client(monkeypatch, NeverCalledClient([]))
    result = runner.invoke(cli.app, ["sync", "latest", "--no-migrate", "--db-path", str(old_db)])
    assert result.exit_code == cli.EXIT_FAILURES
    assert "--no-migrate" in result.stderr
    assert "db migrate" in result.stderr
    assert hashlib.sha256(old_db.read_bytes()).hexdigest() == old_sha
    check_conn = sqlite3.connect(old_db)
    try:
        assert check_conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION - 1
    finally:
        check_conn.close()

    # 2. Schema check runs under sync_lock: locked old DB exits EXIT_LOCKED (75)
    with sync_lock(old_db):
        locked_code, _ = invoke("sync", "latest", "--no-migrate", "--db-path", str(old_db))
    assert locked_code == cli.EXIT_LOCKED

    # 3. Missing DB: --no-migrate fails without creating the file
    missing_db = tmp_path / "missing.sqlite3"
    missing_res = runner.invoke(cli.app, ["sync", "latest", "--no-migrate", "--db-path", str(missing_db)])
    assert missing_res.exit_code == cli.EXIT_FAILURES
    assert not missing_db.exists()

    # 4. Corrupt/unreadable DB: --no-migrate fails cleanly
    corrupt_db = tmp_path / "corrupt.sqlite3"
    corrupt_db.write_bytes(b"not a sqlite database")
    corrupt_res = runner.invoke(cli.app, ["sync", "latest", "--no-migrate", "--db-path", str(corrupt_db)])
    assert corrupt_res.exit_code == cli.EXIT_FAILURES
    assert "cannot inspect database schema" in corrupt_res.stderr
    assert "Traceback" not in corrupt_res.stderr

    # 5. Newer-schema DB: --no-migrate and normal sync both exit cleanly with rollback guidance
    future_db = tmp_path / "future.sqlite3"
    code, _ = invoke("db", "migrate", "--db-path", str(future_db))
    assert code == 0
    conn = sqlite3.connect(future_db)
    try:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        conn.commit()
    finally:
        conn.close()
    future_sha = hashlib.sha256(future_db.read_bytes()).hexdigest()
    for extra_args in (["--no-migrate"], []):
        future_res = runner.invoke(cli.app, ["sync", "latest", *extra_args, "--db-path", str(future_db)])
        assert future_res.exit_code == cli.EXIT_FAILURES
        assert "restore a backup" in future_res.stderr
        assert "Traceback" not in future_res.stderr
        assert hashlib.sha256(future_db.read_bytes()).hexdigest() == future_sha

    # 6. Current-schema DB: --no-migrate succeeds normally
    current_db = tmp_path / "current.sqlite3"
    code, _ = invoke("db", "migrate", "--db-path", str(current_db))
    assert code == 0
    install_client(monkeypatch, FakeClient([2, 1]))
    code, output = invoke(
        "sync", "latest", "--no-migrate", "--db-path", str(current_db), "--stable-pages", "1"
    )
    assert code == 0, output
    assert "new=2" in output

    # 7. Normal manual sync (without --no-migrate) still migrates an old-schema DB
    install_client(monkeypatch, FakeClient([1]))
    code, output = invoke("sync", "latest", "--db-path", str(old_db), "--stable-pages", "1")
    assert code == 0, output
    check_conn = sqlite3.connect(old_db)
    try:
        assert check_conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    finally:
        check_conn.close()


def test_sync_full_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_client(monkeypatch, FakeClient([6, 5, 4, 3, 2, 1]))
    code, output = invoke("sync", "full", "--db-path", str(tmp_path / "db.sqlite3"), "--max-pages", "1")
    assert code == 0, output
    assert "pages=1" in output


def test_sync_exit_code_on_failures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_client(monkeypatch, FakeClient([3, 2, 1], failing_pages={1}))
    code, _ = invoke("sync", "latest", "--db-path", str(tmp_path / "db.sqlite3"), "--max-pages", "1")
    assert code == cli.EXIT_FAILURES


def test_sync_detail_failures_within_tolerance_succeed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_client(
        monkeypatch, FakeClient([3, 2, 1], failing_details={2: RetriesExhaustedError("u", 1, "x")})
    )
    code, _ = invoke("sync", "latest", "--db-path", str(tmp_path / "db.sqlite3"), "--stable-pages", "1")
    assert code == 0


def test_sync_exit_code_on_drift(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class Drifted(FakeClient):
        async def fetch_listing_page(self, page: int) -> ListingPage:
            raise ParserDriftError("grid missing")

    install_client(monkeypatch, Drifted([]))
    code, _ = invoke("sync", "latest", "--db-path", str(tmp_path / "db.sqlite3"))
    assert code == cli.EXIT_DRIFT


def test_sync_exit_code_when_locked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "db.sqlite3"
    install_client(monkeypatch, FakeClient([1]))
    with sync_lock(db):
        code, _ = invoke("sync", "latest", "--db-path", str(db))
    assert code == cli.EXIT_LOCKED


def test_invalid_configuration_exit_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEARCH_IWARA_REQUEST_CONCURRENCY", "0")
    code, output = invoke("db", "migrate", "--db-path", str(tmp_path / "db.sqlite3"))
    assert code == cli.EXIT_CONFIG
    assert "request_concurrency" in output


def test_serve_passes_hardened_options(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import uvicorn

    captured: dict[str, object] = {}

    def fake_run(app: object, **kwargs: object) -> None:
        captured["app"] = app
        captured.update(kwargs)

    monkeypatch.setattr(uvicorn, "run", fake_run)
    code, output = invoke("serve", "--db-path", str(tmp_path / "db.sqlite3"), "--port", "8123")
    assert code == 0, output
    assert captured["port"] == 8123
    assert captured["server_header"] is False
    assert captured["proxy_headers"] is True
    assert captured["forwarded_allow_ips"] == "127.0.0.1"

    captured.clear()
    code, _ = invoke("serve", "--db-path", str(tmp_path / "db.sqlite3"), "--reload")
    assert code == 0
    assert captured["app"] == "search_iwara.web:create_app"
    assert captured["factory"] is True


def test_sync_exit_code_when_robots_unreachable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from search_iwara.crawler import RobotsUnavailableError

    class NoRobots(FakeClient):
        async def fetch_listing_page(self, page: int) -> ListingPage:
            raise RobotsUnavailableError("https://oreno3d.com/robots.txt is unreachable")

    install_client(monkeypatch, NoRobots([]))
    code, _ = invoke("sync", "latest", "--db-path", str(tmp_path / "db.sqlite3"))
    assert code == cli.EXIT_FAILURES


def test_sync_exit_code_when_terminated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    class Terminated(FakeClient):
        async def fetch_listing_page(self, page: int) -> ListingPage:
            raise asyncio.CancelledError  # what SIGTERM's handler triggers on the main task

    install_client(monkeypatch, Terminated([]))
    code, _ = invoke("sync", "latest", "--db-path", str(tmp_path / "db.sqlite3"))
    assert code == cli.EXIT_TERMINATED


def test_db_suppress_unsuppress_and_reindex(tmp_path: Path) -> None:
    db_file = tmp_path / "db.sqlite3"
    code, out = invoke("db", "migrate", "--db-path", str(db_file))
    assert code == 0, out

    code, _ = invoke("db", "suppress", "0", "--db-path", str(db_file))
    assert code == cli.EXIT_CONFIG
    code, _ = invoke("db", "unsuppress", "0", "--db-path", str(db_file))
    assert code == cli.EXIT_CONFIG

    code, out = invoke(
        "db", "suppress", "101", "102", "--reason", "rights request", "--db-path", str(db_file)
    )
    assert code == 0
    assert "suppressed 2" in out
    code, out = invoke("db", "unsuppress", "101", "--db-path", str(db_file))
    assert code == 0
    assert "unsuppressed 1" in out
    code, out = invoke("db", "reindex", "--verify", "--db-path", str(db_file))
    assert code == 0
    assert "search indexes verified" in out
    code, out = invoke("db", "reindex", "--db-path", str(db_file))
    assert code == 0
    assert "verified=True" in out

    # All write-mutating db commands exit cleanly with EXIT_LOCKED (75) when sync_lock is held
    with sync_lock(db_file):
        for subcmd in (
            ["db", "refresh", "--db-path", str(db_file)],
            ["db", "reindex", "--db-path", str(db_file)],
            ["db", "suppress", "105", "--db-path", str(db_file)],
            ["db", "unsuppress", "102", "--db-path", str(db_file)],
        ):
            locked_code, locked_out = invoke(*subcmd)
            assert locked_code == cli.EXIT_LOCKED, subcmd
            assert "another sync is running" in locked_out, subcmd
        # Read-only parity verification does not contend on sync_lock
        verify_code, verify_out = invoke("db", "reindex", "--verify", "--db-path", str(db_file))
        assert verify_code == 0, verify_out
        assert "search indexes verified" in verify_out


def test_db_reindex_verify_parity_and_repair(tmp_path: Path) -> None:
    from search_iwara.storage import CrawlStore
    from tests.factories import make_detail, seed

    db_file = tmp_path / "parity.sqlite3"
    store = CrawlStore.open(db_file)
    try:
        seed(store, (make_detail(201, title="solar flare"), make_detail(202, title="lunar tide")))
        row_202 = store.conn.execute("SELECT id FROM movies WHERE source_site_id = 202").fetchone()
        assert row_202 is not None
        movie_202_id = int(row_202["id"])
    finally:
        store.close()

    # Clean DB passes --verify
    code, out = invoke("db", "reindex", "--verify", "--db-path", str(db_file))
    assert code == 0, out
    assert "active=2" in out

    # 1) Missing FTS5 row -> exit 1 without mutating the database
    conn = sqlite3.connect(db_file)
    try:
        conn.execute("DELETE FROM movie_search WHERE rowid = ?", (movie_202_id,))
        conn.commit()
    finally:
        conn.close()

    code, out = invoke("db", "reindex", "--verify", "--db-path", str(db_file))
    assert code == cli.EXIT_FAILURES
    assert "movie_search drift" in out
    assert "missing=1" in out

    # Confirm --verify did NOT rebuild or restore the missing row
    conn = sqlite3.connect(db_file)
    try:
        assert conn.execute("SELECT COUNT(*) FROM movie_search").fetchone()[0] == 1
        # 2) Add extra FTS5 row and pending fts_dirty marker
        conn.execute("INSERT INTO movie_search_short(rowid, terms) VALUES (9999, 'orphan')")
        conn.execute(
            "INSERT INTO app_meta(key, value) VALUES ('fts_dirty', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = '1'"
        )
        conn.commit()
    finally:
        conn.close()

    code, out = invoke("db", "reindex", "--verify", "--db-path", str(db_file))
    assert code == cli.EXIT_FAILURES
    assert "fts_dirty" in out
    assert "movie_search_short drift" in out
    assert "extra=1" in out

    # Confirm fts_dirty and extra row remain intact after --verify
    conn = sqlite3.connect(db_file)
    try:
        assert conn.execute("SELECT value FROM app_meta WHERE key = 'fts_dirty'").fetchone()[0] == "1"
        assert conn.execute("SELECT COUNT(*) FROM movie_search_short").fetchone()[0] == 3
    finally:
        conn.close()

    # Plain `db reindex` repairs the drift and clears fts_dirty
    code, out = invoke("db", "reindex", "--db-path", str(db_file))
    assert code == 0, out
    assert "search indexes rebuilt (verified=True)" in out

    # Subsequent --verify passes
    code, out = invoke("db", "reindex", "--verify", "--db-path", str(db_file))
    assert code == 0, out
    assert "search indexes verified" in out


def test_db_reindex_verify_edge_cases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from search_iwara.storage import SCHEMA_VERSION

    # Missing database file -> exit 1 and do NOT create an empty file
    missing_db = tmp_path / "does-not-exist.sqlite3"
    code, out = invoke("db", "reindex", "--verify", "--db-path", str(missing_db))
    assert code == cli.EXIT_FAILURES
    assert "does not exist" in out
    assert not missing_db.exists()

    # Older schema version -> exit 1 without migrating
    old_db = tmp_path / "old.sqlite3"
    conn = sqlite3.connect(old_db)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION - 1}")
    conn.close()
    code, out = invoke("db", "reindex", "--verify", "--db-path", str(old_db))
    assert code == cli.EXIT_FAILURES
    assert f"schema v{SCHEMA_VERSION - 1}" in out
    conn = sqlite3.connect(old_db)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION - 1
    conn.close()

    # Newer schema version -> exit 1
    future_db = tmp_path / "future.sqlite3"
    conn = sqlite3.connect(future_db)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    conn.close()
    code, out = invoke("db", "reindex", "--verify", "--db-path", str(future_db))
    assert code == cli.EXIT_FAILURES
    assert f"v{SCHEMA_VERSION + 1}" in out

    # Corrupt file (cannot open) -> exit 1
    bad_db = tmp_path / "corrupt.sqlite3"
    bad_db.write_bytes(b"not a sqlite database")
    code, out = invoke("db", "reindex", "--verify", "--db-path", str(bad_db))
    assert code == cli.EXIT_FAILURES
    assert "cannot open database" in out

    # Unexpected sqlite3.Error during parity check -> exit 1
    valid_db = tmp_path / "valid.sqlite3"
    code, _ = invoke("db", "migrate", "--db-path", str(valid_db))
    assert code == 0

    def fail_parity(_self: object) -> object:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(cli.CrawlStore, "verify_index_parity", fail_parity)
    code, out = invoke("db", "reindex", "--verify", "--db-path", str(valid_db))
    assert code == cli.EXIT_FAILURES
    assert "search index verification failed" in out
