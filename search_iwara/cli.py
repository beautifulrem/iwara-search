"""Command-line interface: ``search-iwara sync …``, ``search-iwara db …`` and ``search-iwara serve``.

Exit codes (stable, used by the systemd units):
    0   success
    1   the run finished but with more failures than ``SEARCH_IWARA_SYNC_FAILURE_TOLERANCE``
    2   parser drift — the site structure changed and the run was aborted
    75  another sync holds the lock (EX_TEMPFAIL); nothing was done
    78  invalid configuration (EX_CONFIG)
    143 terminated by SIGTERM/SIGINT; committed progress kept, run recorded as failed
"""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import logging
import shutil
import signal
import sqlite3
import sys
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Annotated, Any, Self

import typer
from pydantic import ValidationError
from rich.console import Console
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TaskID,
    TextColumn,
    TimeElapsedColumn,
)

from . import __version__
from .config import Settings, get_settings
from .crawler import CrawlerConfigError, Oreno3dClient, RobotsUnavailableError
from .logging_setup import configure_logging, uvicorn_log_config
from .services import (
    SyncAbortedError,
    SyncLockedError,
    SyncMode,
    SyncOptions,
    SyncProgress,
    SyncService,
    SyncSummary,
    sync_lock,
)
from .storage import SCHEMA_VERSION, CrawlStore, SchemaVersionError, StorageError, connect, migrate
from .storage.migrations import current_version, schema_version_error

EXIT_FAILURES = 1
EXIT_DRIFT = 2
EXIT_LOCKED = 75
EXIT_CONFIG = 78
EXIT_TERMINATED = 143  # 128 + SIGTERM

_MIB = 1024 * 1024
SYNC_MIN_FREE_BYTES = 128 * _MIB
BACKUP_MIN_FREE_BYTES = 128 * _MIB


def _disk_reserve_bytes(total_bytes: int, target_bytes: int) -> int:
    return min(target_bytes, max(4 * _MIB, total_bytes // 20))


def _ensure_disk_headroom(
    directory: Path, *, extra_bytes: int = 0, target_reserve: int, context: str
) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    usage = shutil.disk_usage(directory)
    required = extra_bytes + _disk_reserve_bytes(usage.total, target_reserve)
    if usage.free < required:
        msg = (
            f"insufficient free disk space for {context} at {directory}: "
            f"{usage.free // _MIB} MiB free, need >= {required // _MIB} MiB"
        )
        logger.error("%s", msg)
        typer.echo(msg, err=True)
        raise typer.Exit(EXIT_FAILURES)


app = typer.Typer(help="Local Oreno3D metadata mirror.", no_args_is_help=True, add_completion=False)
sync_app = typer.Typer(help="Crawl oreno3d.com into the local database.", no_args_is_help=True)
db_app = typer.Typer(help="Database maintenance.", no_args_is_help=True)
app.add_typer(sync_app, name="sync")
app.add_typer(db_app, name="db")
logger = logging.getLogger("search_iwara.cli")
console = Console(stderr=True)

DbPathOption = Annotated[
    Path | None, typer.Option("--db-path", help="SQLite database path.", show_default=False)
]
ConcurrencyOption = Annotated[
    int | None, typer.Option(min=1, max=64, help="Concurrent HTTP requests (default 4).", show_default=False)
]
RateOption = Annotated[
    float | None,
    typer.Option(
        min=0.05, max=50.0, help="Request rate ceiling in requests/second (default 2).", show_default=False
    ),
]
MaxPagesOption = Annotated[int | None, typer.Option(min=1, help="Stop after this many listing pages.")]
NoMigrateOption = Annotated[
    bool,
    typer.Option(
        "--no-migrate",
        help="Refuse to create or migrate the database; require the current schema version.",
    ),
]


def _settings(**overrides: Any) -> Settings:
    try:
        settings = get_settings(**overrides)
    except ValidationError as exc:
        console.print(f"[red]invalid configuration:[/red]\n{exc}")
        raise typer.Exit(EXIT_CONFIG) from exc
    configure_logging(settings.log_format, settings.log_level)
    return settings


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"search-iwara {__version__}")
        raise typer.Exit


@app.callback()
def _root(
    version: Annotated[
        bool,
        typer.Option(
            "--version", help="Show the version and exit.", callback=_version_callback, is_eager=True
        ),
    ] = False,
) -> None:
    """Local Oreno3D metadata mirror."""


# --- progress reporting ------------------------------------------------------------------------


class RichProgress:
    """Live progress bars for interactive terminals."""

    def __init__(self) -> None:
        self.progress = Progress(
            SpinnerColumn(),
            TextColumn("{task.description}"),
            BarColumn(bar_width=None),
            MofNCompleteColumn(),
            TimeElapsedColumn(),
            console=console,
        )
        self.pages: TaskID | None = None
        self.details: TaskID | None = None

    def __enter__(self) -> Self:
        self.progress.start()
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.progress.stop()

    def on_pages_planned(self, *, mode: SyncMode, first_page: int, last_page: int | None) -> None:
        total = None if last_page is None else last_page - first_page + 1
        self.pages = self.progress.add_task(f"[cyan]{mode}[/cyan] pages", total=total)
        self.details = self.progress.add_task("[magenta]details[/magenta]", total=0)

    def on_page_done(
        self,
        *,
        mode: SyncMode,
        page: int,
        pages_checked: int,
        stable_pages: int | None,
        stable_limit: int | None,
    ) -> None:
        if self.pages is None:
            return
        label = f"[cyan]{mode}[/cyan] page {page}"
        if stable_pages is not None:
            label += f" · stable {stable_pages}/{stable_limit}"
        self.progress.update(self.pages, completed=pages_checked, description=label)

    def on_details_queued(self, *, total: int) -> None:
        if self.details is not None:
            self.progress.update(self.details, total=total)

    def on_detail_done(self, *, done: int) -> None:
        if self.details is not None:
            self.progress.update(self.details, completed=done)


class LogProgress:
    """Periodic log lines for non-interactive runs (systemd/journald, CI, containers)."""

    def __init__(self) -> None:
        self.queued = 0

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def on_pages_planned(self, *, mode: SyncMode, first_page: int, last_page: int | None) -> None:
        logger.info("sync %s started", mode, extra={"first_page": first_page, "last_page": last_page})

    def on_page_done(
        self,
        *,
        mode: SyncMode,
        page: int,
        pages_checked: int,
        stable_pages: int | None,
        stable_limit: int | None,
    ) -> None:
        if pages_checked % 10 == 0 or stable_pages == stable_limit:
            logger.info("listing progress", extra={"page": page, "pages_checked": pages_checked})

    def on_details_queued(self, *, total: int) -> None:
        self.queued = total

    def on_detail_done(self, *, done: int) -> None:
        if done % 100 == 0:
            logger.info("detail progress", extra={"done": done, "queued": self.queued})


# --- sync ---------------------------------------------------------------------------------------


SyncAction = Callable[[SyncService, SyncProgress], Awaitable[SyncSummary]]


def _open_sync_store(db_path: Path, *, allow_migrate: bool) -> CrawlStore:
    if allow_migrate:
        return CrawlStore.open(db_path)

    if not db_path.exists():
        logger.error(
            "database %s does not exist and --no-migrate is set; run 'search-iwara db migrate' first",
            db_path,
        )
        raise typer.Exit(EXIT_FAILURES)
    try:
        # Validate the writer itself under sync_lock. Never reopen the path or
        # invoke migrate after checking a potentially different file.
        connection = connect(db_path, check_existing=lambda conn: _require_current_schema(db_path, conn))
    except sqlite3.Error as exc:
        logger.error("cannot inspect database schema at %s: %s", db_path, exc)
        raise typer.Exit(EXIT_FAILURES) from exc
    return CrawlStore(connection)


def _require_current_schema(
    db_path: Path,
    connection: sqlite3.Connection,
    *,
    reason: str = "and --no-migrate is set",
    echo_stderr: bool = False,
) -> None:
    version = current_version(connection)
    if version > SCHEMA_VERSION:
        err = schema_version_error(version)
        logger.error("%s", err)
        if echo_stderr:
            typer.echo(str(err), err=True)
        raise typer.Exit(EXIT_FAILURES) from err
    if version < SCHEMA_VERSION:
        suffix = f" {reason}" if reason else ""
        msg = (
            f"database {db_path} is at schema v{version} (expected v{SCHEMA_VERSION}){suffix}; "
            "run 'search-iwara db migrate' after taking a backup"
        )
        logger.error("%s", msg)
        if echo_stderr:
            typer.echo(msg, err=True)
        raise typer.Exit(EXIT_FAILURES)


def _run_sync(mode: SyncMode, settings: Settings, action: SyncAction, *, allow_migrate: bool = True) -> None:
    _ensure_disk_headroom(
        settings.db_path.parent,
        target_reserve=SYNC_MIN_FREE_BYTES,
        context=f"sync {mode}",
    )
    interactive = sys.stderr.isatty()

    async def runner() -> SyncSummary:
        # SIGTERM (systemd stop, docker stop, TimeoutStartSec) and SIGINT cancel the run
        # instead of killing the process, so pending writes are flushed and the run record
        # is closed as "failed" by SyncService's finally block.
        main_task = asyncio.current_task()
        loop = asyncio.get_running_loop()
        if main_task is not None:
            for sig in (signal.SIGTERM, signal.SIGINT):
                with contextlib.suppress(NotImplementedError, RuntimeError):  # Windows / non-main thread
                    loop.add_signal_handler(sig, main_task.cancel)
        store = _open_sync_store(settings.db_path, allow_migrate=allow_migrate)
        try:
            async with Oreno3dClient(settings) as client:
                service = SyncService(store, client, SyncOptions.from_settings(settings))
                with RichProgress() if interactive else LogProgress() as progress:
                    return await action(service, progress)
        finally:
            store.close()

    try:
        with sync_lock(settings.db_path):
            summary = asyncio.run(runner())
    except SyncLockedError as exc:
        logger.warning("%s", exc)
        raise typer.Exit(EXIT_LOCKED) from exc
    except CrawlerConfigError as exc:
        logger.error("%s", exc)
        raise typer.Exit(EXIT_CONFIG) from exc
    except SchemaVersionError as exc:
        logger.error("%s", exc)
        raise typer.Exit(EXIT_FAILURES) from exc
    except SyncAbortedError as exc:
        logger.error("sync aborted: %s — the parser probably needs updating", exc)
        raise typer.Exit(EXIT_DRIFT) from exc
    except RobotsUnavailableError as exc:
        logger.error("sync aborted: %s", exc)
        raise typer.Exit(EXIT_FAILURES) from exc
    except asyncio.CancelledError as exc:
        logger.warning("sync %s terminated by signal; committed progress was kept", mode)
        raise typer.Exit(EXIT_TERMINATED) from exc

    logger.info("sync %s finished", mode, extra=summary.counters())
    typer.echo(
        f"sync {mode}: pages={summary.pages_checked} (failed {summary.failed_pages}), "
        f"seen={summary.movies_seen}, new={summary.new_movies}, changed={summary.changed_movies}, "
        f"details={summary.details_fetched}, missing={summary.missing_movies}, "
        f"failed={summary.failed_details}"
    )
    if summary.failed_pages or summary.failed_details > settings.sync_failure_tolerance:
        raise typer.Exit(EXIT_FAILURES)


@sync_app.command("latest")
def sync_latest(
    db_path: DbPathOption = None,
    stable_pages: Annotated[
        int, typer.Option(min=1, help="Stop after N consecutive pages without new movies.")
    ] = 3,
    max_pages: MaxPagesOption = None,
    request_concurrency: ConcurrencyOption = None,
    request_rate: RateOption = None,
    no_migrate: NoMigrateOption = False,
) -> None:
    """Fetch the newest pages until no new movies appear, then refresh stale details."""

    settings = _settings(db_path=db_path, request_concurrency=request_concurrency, request_rate=request_rate)
    _run_sync(
        "latest",
        settings,
        lambda service, progress: service.sync_latest(
            stable_page_limit=stable_pages, max_pages=max_pages, progress=progress
        ),
        allow_migrate=not no_migrate,
    )


@sync_app.command("full")
def sync_full(
    db_path: DbPathOption = None,
    start_page: Annotated[int | None, typer.Option(min=1, help="Override the resume page.")] = None,
    max_pages: MaxPagesOption = None,
    request_concurrency: ConcurrencyOption = None,
    request_rate: RateOption = None,
    list_prefetch_pages: Annotated[
        int | None, typer.Option(min=1, max=64, help="Listing pages fetched per batch (default 4).")
    ] = None,
    no_migrate: NoMigrateOption = False,
) -> None:
    """Resumable crawl of the whole catalogue."""

    settings = _settings(
        db_path=db_path,
        request_concurrency=request_concurrency,
        request_rate=request_rate,
        list_prefetch_pages=list_prefetch_pages,
    )
    _run_sync(
        "full",
        settings,
        lambda service, progress: service.sync_full(
            start_page=start_page, max_pages=max_pages, progress=progress
        ),
        allow_migrate=not no_migrate,
    )


# --- database maintenance ----------------------------------------------------------------------


@contextlib.contextmanager
def _cli_write_lock(db_path: Path) -> Iterator[None]:
    try:
        with sync_lock(db_path):
            yield
    except SyncLockedError as exc:
        logger.warning("%s", exc)
        typer.echo(str(exc), err=True)
        raise typer.Exit(EXIT_LOCKED) from exc


def _peek_schema_version(db_path: Path) -> int | None:
    """Read ``PRAGMA user_version`` without acquiring the write lock or modifying the file."""

    if not db_path.exists():
        return None
    try:
        connection = connect(db_path, readonly=True)
    except StorageError:
        return None
    try:
        return current_version(connection)
    finally:
        connection.close()


@db_app.command("migrate")
def db_migrate(db_path: DbPathOption = None) -> None:
    """Create the database or upgrade its schema (idempotent)."""

    settings = _settings(db_path=db_path)
    existing_version = _peek_schema_version(settings.db_path)
    if existing_version is not None:
        if existing_version > SCHEMA_VERSION:
            exc = schema_version_error(existing_version)
            logger.error("%s", exc)
            raise typer.Exit(EXIT_FAILURES) from exc
        if existing_version == SCHEMA_VERSION:
            typer.echo(f"schema v{SCHEMA_VERSION} (0 migration(s) applied) at {settings.db_path}")
            return
    with _cli_write_lock(settings.db_path):
        pre_size = settings.db_path.stat().st_size if settings.db_path.exists() else 0
        connection = connect(settings.db_path)
        try:
            pre_version = current_version(connection)
            applied = migrate(connection)
            if applied:
                if pre_version < 5 <= SCHEMA_VERSION and pre_size >= 16 * _MIB:
                    free = shutil.disk_usage(settings.db_path.parent).free
                    if free >= pre_size + 64 * _MIB:
                        logger.info(
                            "compacting upgraded database via VACUUM", extra={"db": str(settings.db_path)}
                        )
                        connection.execute("VACUUM")
                with contextlib.suppress(sqlite3.Error):
                    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except SchemaVersionError as exc:
            logger.error("%s", exc)
            raise typer.Exit(EXIT_FAILURES) from exc
        finally:
            connection.close()
    typer.echo(f"schema v{SCHEMA_VERSION} ({applied} migration(s) applied) at {settings.db_path}")


@db_app.command("refresh")
def db_refresh(db_path: DbPathOption = None) -> None:
    """Recompute hot scores and ranking statistics without crawling."""

    settings = _settings(db_path=db_path)
    with _cli_write_lock(settings.db_path):
        store = CrawlStore.open(settings.db_path)
        try:
            store.refresh_derived()
        finally:
            store.close()
    typer.echo("derived data refreshed")


def _open_verify_store(db_path: Path) -> CrawlStore:
    if not db_path.exists():
        msg = f"database {db_path} does not exist; run 'search-iwara db migrate' first"
        logger.error("%s", msg)
        typer.echo(msg, err=True)
        raise typer.Exit(EXIT_FAILURES)
    try:
        connection = connect(
            db_path,
            check_existing=lambda conn: _require_current_schema(db_path, conn, reason="", echo_stderr=True),
        )
    except sqlite3.Error as exc:
        msg = f"cannot open database at {db_path}: {exc}"
        logger.error("%s", msg)
        typer.echo(msg, err=True)
        raise typer.Exit(EXIT_FAILURES) from exc
    return CrawlStore(connection)


@db_app.command("reindex")
def db_reindex(
    db_path: DbPathOption = None,
    verify: Annotated[
        bool,
        typer.Option(
            "--verify",
            help="Verify active-movie index parity, fts_dirty state, and FTS5 integrity without rebuilding.",
        ),
    ] = False,
) -> None:
    """Rebuild and optimize full-text search indexes, or --verify active-movie index parity."""

    settings = _settings(db_path=db_path)
    if verify:
        store = _open_verify_store(settings.db_path)
        try:
            report = store.verify_index_parity()
        except sqlite3.Error as exc:
            msg = f"search index verification failed: {exc}"
            logger.error("%s", msg)
            typer.echo(msg, err=True)
            raise typer.Exit(EXIT_FAILURES) from exc
        finally:
            store.close()
        if report.ok:
            typer.echo(
                f"search indexes verified (active={report.active_movies}, "
                f"movie_search={report.movie_search_rows}, "
                f"movie_search_short={report.movie_search_short_rows}, fts_dirty=False)"
            )
            return
        details = "; ".join(report.issues())
        msg = f"search index parity mismatch (active={report.active_movies}): {details}"
        logger.error("%s", msg)
        typer.echo(msg, err=True)
        raise typer.Exit(EXIT_FAILURES)

    with _cli_write_lock(settings.db_path):
        store = CrawlStore.open(settings.db_path)
        try:
            store.reindex_all(verify=True)
        finally:
            store.close()
    typer.echo("search indexes rebuilt (verified=True)")


@db_app.command("suppress")
def db_suppress(
    source_ids: Annotated[list[int], typer.Argument(help="Oreno3D source movie ID(s) to suppress locally.")],
    db_path: DbPathOption = None,
    reason: Annotated[
        str | None,
        typer.Option("--reason", "-r", help="Optional takedown/compliance note recorded locally."),
    ] = None,
) -> None:
    """Permanently suppress movie IDs locally (takedown/opt-out); survives future syncs."""

    if any(sid < 1 for sid in source_ids):
        typer.echo("source IDs must be positive integers", err=True)
        raise typer.Exit(EXIT_CONFIG)
    settings = _settings(db_path=db_path)
    with _cli_write_lock(settings.db_path):
        store = CrawlStore.open(settings.db_path)
        try:
            count = store.suppress_movies(source_ids, base_url=settings.base_url, reason=reason)
        finally:
            store.close()
    typer.echo(f"suppressed {count} movie(s)")


@db_app.command("unsuppress")
def db_unsuppress(
    source_ids: Annotated[list[int], typer.Argument(help="Suppressed Oreno3D movie ID(s) to restore.")],
    db_path: DbPathOption = None,
) -> None:
    """Lift local suppression on movie IDs."""

    if any(sid < 1 for sid in source_ids):
        typer.echo("source IDs must be positive integers", err=True)
        raise typer.Exit(EXIT_CONFIG)
    settings = _settings(db_path=db_path)
    with _cli_write_lock(settings.db_path):
        store = CrawlStore.open(settings.db_path)
        try:
            count = store.unsuppress_movies(source_ids)
        finally:
            store.close()
    typer.echo(f"unsuppressed {count} movie(s)")


def _list_backups(target_dir: Path, stem: str) -> list[Path]:
    prefix = f"{stem}-"
    return sorted(
        path
        for path in target_dir.iterdir()
        if path.is_file()
        and path.name.startswith(prefix)
        and (path.name.endswith(".sqlite3") or path.name.endswith(".sqlite3.gz"))
    )


def _prepare_backup_space(target_dir: Path, stem: str, db_size: int, settings: Settings) -> None:
    for stale in target_dir.glob(f"{stem}-*.partial"):
        stale.unlink(missing_ok=True)
    extra_needed = int(db_size * 1.4) if settings.backup_compress else db_size
    existing = _list_backups(target_dir, stem)
    if len(existing) > settings.backup_keep:
        for old in existing[: len(existing) - settings.backup_keep]:
            old.unlink(missing_ok=True)
        existing = _list_backups(target_dir, stem)
    # When free space is tight and keep >= 2, rotate the oldest slot before writing so we do
    # not temporarily hold (keep + 1) full copies on small disks while still keeping >= 1 copy.
    usage = shutil.disk_usage(target_dir)
    reserve = _disk_reserve_bytes(usage.total, BACKUP_MIN_FREE_BYTES)
    if (
        usage.free < extra_needed + reserve
        and settings.backup_keep >= 2
        and len(existing) >= settings.backup_keep
    ):
        for old in existing[: len(existing) - (settings.backup_keep - 1)]:
            old.unlink(missing_ok=True)
    _ensure_disk_headroom(
        target_dir,
        extra_bytes=extra_needed,
        target_reserve=BACKUP_MIN_FREE_BYTES,
        context="db backup",
    )


@db_app.command("backup")
def db_backup(
    db_path: DbPathOption = None,
    dest: Annotated[Path | None, typer.Option(help="Backup directory (default: <db dir>/backups).")] = None,
    keep: Annotated[int | None, typer.Option(min=1, help="How many backups to keep (default 7).")] = None,
    compress: Annotated[
        bool | None,
        typer.Option("--compress/--no-compress", help="Gzip-compress the backup (.sqlite3.gz)."),
    ] = None,
) -> None:
    """Consistent online backup via the SQLite backup API, with rotation and disk-space guards."""

    settings = _settings(db_path=db_path, backup_dir=dest, backup_keep=keep, backup_compress=compress)
    if not settings.db_path.exists():
        typer.echo(f"no database at {settings.db_path}", err=True)
        raise typer.Exit(1)
    target_dir = settings.resolved_backup_dir
    target_dir.mkdir(parents=True, exist_ok=True)
    stem = settings.db_path.stem
    _prepare_backup_space(target_dir, stem, settings.db_path.stat().st_size, settings)

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    raw_target = target_dir / f"{stem}-{stamp}.sqlite3"
    raw_partial = target_dir / f"{stem}-{stamp}.sqlite3.partial"

    source = connect(settings.db_path, readonly=True)
    destination = sqlite3.connect(raw_partial)
    try:
        source.backup(destination, pages=4096)
        check = destination.execute("PRAGMA quick_check").fetchone()[0]
    finally:
        destination.close()
        source.close()
    if check != "ok":
        raw_partial.unlink(missing_ok=True)
        typer.echo(f"backup failed integrity check: {check}", err=True)
        raise typer.Exit(1)

    if settings.backup_compress:
        target = target_dir / f"{stem}-{stamp}.sqlite3.gz"
        gz_partial = target_dir / f"{stem}-{stamp}.sqlite3.gz.partial"
        try:
            with raw_partial.open("rb") as src_fh, gzip.open(gz_partial, "wb", compresslevel=6) as gz_fh:
                shutil.copyfileobj(src_fh, gz_fh, length=_MIB)
        except BaseException:
            gz_partial.unlink(missing_ok=True)
            raw_partial.unlink(missing_ok=True)
            raise
        raw_partial.unlink(missing_ok=True)
        gz_partial.rename(target)
    else:
        target = raw_target
        raw_partial.rename(target)

    backups = _list_backups(target_dir, stem)
    for old in backups[: -settings.backup_keep]:
        old.unlink(missing_ok=True)
    logger.info(
        "backup written",
        extra={
            "path": str(target),
            "compressed": settings.backup_compress,
            "kept": min(len(backups), settings.backup_keep),
        },
    )
    typer.echo(str(target))


# --- web ----------------------------------------------------------------------------------------


@app.command("serve")
def serve(
    db_path: DbPathOption = None,
    host: Annotated[
        str | None, typer.Option(help="Bind address (default 127.0.0.1).", show_default=False)
    ] = None,
    port: Annotated[
        int | None, typer.Option(min=1, max=65535, help="Port (default 8000).", show_default=False)
    ] = None,
    proxy_headers: Annotated[
        bool, typer.Option(help="Trust X-Forwarded-* from --forwarded-allow-ips (behind nginx).")
    ] = True,
    forwarded_allow_ips: Annotated[
        str, typer.Option(help="Comma-separated trusted proxy IPs.")
    ] = "127.0.0.1",
    reload: Annotated[bool, typer.Option(help="Auto-reload on code changes (development).")] = False,
) -> None:
    """Start the search UI."""

    import uvicorn  # noqa: PLC0415 - keep CLI start-up fast for sync commands

    settings = _settings(db_path=db_path, host=host, port=port)
    log_format = configure_logging(settings.log_format, settings.log_level)
    config = uvicorn_log_config(log_format, settings.log_level)
    if reload:
        # The reloader imports the app by path in a subprocess; hand the settings over via env.
        import os  # noqa: PLC0415

        os.environ["SEARCH_IWARA_DB"] = str(settings.db_path)
        uvicorn.run(
            "search_iwara.web:create_app",
            factory=True,
            host=settings.host,
            port=settings.port,
            reload=True,
            log_config=config,
            access_log=False,  # ObservabilityMiddleware logs structured access lines
        )
        return

    from .web import create_app  # noqa: PLC0415

    uvicorn.run(
        create_app(settings),
        host=settings.host,
        port=settings.port,
        proxy_headers=proxy_headers,
        forwarded_allow_ips=forwarded_allow_ips,
        server_header=False,
        date_header=True,
        log_config=config,
        access_log=False,  # ObservabilityMiddleware logs structured access lines
    )


def main() -> None:
    app()


if __name__ == "__main__":
    main()
