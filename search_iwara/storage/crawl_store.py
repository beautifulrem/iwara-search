"""Write side of the storage layer: everything the sync pipeline persists."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Self
from zoneinfo import ZoneInfo

from ..models import CrawlerStats, EntityKind, EntityRef, ListUpsertResult, MovieDetail, MovieListItem
from ..utils import ASCII_DIGITS_RE, utc_now
from .connection import TransactionManager, connect
from .migrations import migrate
from .search_index import index_movie, index_movies_batch, merge_indexes, rebuild_all_indexes, verify_indexes
from .sql import (
    ACTIVE_MOVIES_REFRESH,
    BUMP_DATA_REVISION,
    ENTITY_STATS_REFRESH,
    ENTITY_TABLES,
    HOT_SCORE_UPDATE,
    HOT_SCORE_UPDATE_RECENT,
)

SOURCE_TZ = ZoneInfo("Asia/Tokyo")
RETRY_BASE = timedelta(minutes=30)
INLINE_REINDEX_CAP = 500
RUN_COUNTERS = (
    "pages_checked",
    "failed_pages",
    "movies_seen",
    "new_movies",
    "changed_movies",
    "details_fetched",
    "missing_movies",
    "failed_details",
)
RETRY_CAP = timedelta(days=7)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).replace(microsecond=0).isoformat()


class CrawlStore:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.conn = connection
        self._tx = TransactionManager(connection)

    @classmethod
    def open(cls, db_path: Path) -> Self:
        connection = connect(db_path)
        migrate(connection)
        return cls(connection)

    def close(self) -> None:
        if not self.conn.in_transaction:
            with suppress(sqlite3.Error):
                self.conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
        self.conn.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        with self._tx.transaction():
            yield

    # --- entities & relations ----------------------------------------------------------------

    def _upsert_entity(self, kind: EntityKind, entity: EntityRef, *, skip_movie_id: int | None = None) -> int:
        table, join_table, column = ENTITY_TABLES[kind]
        existing = self.conn.execute(
            f"SELECT id, name, oreno3d_url FROM {table} WHERE source_site_id = ?",
            (entity.source_id,),
        ).fetchone()
        now = utc_now()
        if existing is None:
            inserted = self.conn.execute(
                f"""
                INSERT INTO {table} (source_site_id, name, oreno3d_url, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                RETURNING id
                """,
                (entity.source_id, entity.name, entity.url, now, now),
            ).fetchone()
            return int(inserted["id"])

        entity_id = int(existing["id"])
        name_changed = str(existing["name"]) != entity.name
        url_changed = entity.url is not None and existing["oreno3d_url"] != entity.url
        if not name_changed and not url_changed:
            return entity_id

        self.conn.execute(
            f"""
            UPDATE {table}
            SET name = ?, oreno3d_url = COALESCE(?, oreno3d_url), updated_at = ?
            WHERE id = ?
            """,
            (entity.name, entity.url, now, entity_id),
        )
        if name_changed:
            cap = INLINE_REINDEX_CAP + 2
            if kind == "authors":
                linked = self.conn.execute(
                    "SELECT id FROM movies WHERE author_id = ? AND status = 'active' LIMIT ?",
                    (entity_id, cap),
                ).fetchall()
            else:
                linked = self.conn.execute(
                    f"""
                    SELECT m.id
                    FROM {join_table} rel
                    JOIN movies m ON m.id = rel.movie_id
                    WHERE rel.{column} = ? AND m.status = 'active'
                    LIMIT ?
                    """,
                    (entity_id, cap),
                ).fetchall()
            target_ids = [int(row["id"]) for row in linked if int(row["id"]) != skip_movie_id]
            if len(target_ids) <= INLINE_REINDEX_CAP:
                index_movies_batch(self.conn, target_ids)
            else:
                self.conn.execute(
                    "INSERT INTO app_meta(key, value) VALUES ('fts_dirty', '1') "
                    "ON CONFLICT(key) DO UPDATE SET value = '1'"
                )
        return entity_id

    def _replace_relations(self, movie_id: int, kind: EntityKind, entity_ids: list[int]) -> None:
        _, join_table, column = ENTITY_TABLES[kind]
        self.conn.execute(f"DELETE FROM {join_table} WHERE movie_id = ?", (movie_id,))
        self.conn.executemany(
            f"INSERT OR IGNORE INTO {join_table} (movie_id, {column}) VALUES (?, ?)",
            [(movie_id, entity_id) for entity_id in entity_ids],
        )

    def _reindex_search(self, movie_id: int) -> None:
        index_movie(self.conn, movie_id)

    def _bump_revision(self) -> None:
        self.conn.execute(BUMP_DATA_REVISION)

    # --- movies ------------------------------------------------------------------------------

    def upsert_movie_list_item(self, item: MovieListItem) -> ListUpsertResult:
        now = utc_now()
        row = self.conn.execute(
            """
            SELECT id, title, author_display_name, thumbnail_url, view_count, favorite_count,
                   detail_fetched_at, status
            FROM movies WHERE source_site_id = ?
            """,
            (item.source_site_id,),
        ).fetchone()

        if row is None:
            inserted = self.conn.execute(
                """
                INSERT INTO movies (
                    source_site_id, oreno3d_url, title, author_display_name, thumbnail_url,
                    view_count, favorite_count, status, list_seen_at, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)
                RETURNING id
                """,
                (
                    item.source_site_id,
                    item.oreno3d_url,
                    item.title,
                    item.author_name,
                    item.thumbnail_url,
                    item.view_count,
                    item.favorite_count,
                    now,
                    now,
                    now,
                ),
            ).fetchone()
            movie_id = int(inserted["id"])
            self._reindex_search(movie_id)
            self._bump_revision()
            return ListUpsertResult(movie_id=movie_id, is_new=True, list_changed=True, needs_detail=True)

        movie_id = int(row["id"])
        if row["status"] == "suppressed":
            self.conn.execute(
                "UPDATE movies SET list_seen_at = ? WHERE id = ?",
                (now, movie_id),
            )
            return ListUpsertResult(movie_id=movie_id, is_new=False, list_changed=False, needs_detail=False)

        title_changed = row["title"] != item.title or row["author_display_name"] != item.author_name
        list_changed = (
            title_changed
            or row["status"] != "active"
            or row["thumbnail_url"] != item.thumbnail_url
            or row["view_count"] != item.view_count
            or row["favorite_count"] != item.favorite_count
        )
        detail_fetched_at = None if row["status"] == "missing" else row["detail_fetched_at"]
        self.conn.execute(
            """
            UPDATE movies
            SET oreno3d_url = ?, title = ?, author_display_name = ?,
                thumbnail_url = COALESCE(?, thumbnail_url),
                view_count = ?, favorite_count = ?, list_seen_at = ?, detail_fetched_at = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                item.oreno3d_url,
                item.title,
                item.author_name,
                item.thumbnail_url,
                item.view_count,
                item.favorite_count,
                now,
                detail_fetched_at,
                now,
                movie_id,
            ),
        )
        if title_changed:
            self._reindex_search(movie_id)
        if list_changed:
            self._bump_revision()
        return ListUpsertResult(
            movie_id=movie_id,
            is_new=False,
            list_changed=list_changed,
            needs_detail=row["detail_fetched_at"] is None or row["status"] != "active",
        )

    def apply_movie_detail(self, detail: MovieDetail) -> None:
        existing = self.conn.execute(
            "SELECT id, status FROM movies WHERE source_site_id = ?",
            (detail.source_site_id,),
        ).fetchone()
        if existing is not None and existing["status"] == "suppressed":
            return

        pending_id = None if existing is None else int(existing["id"])
        now = utc_now()
        author_id = (
            self._upsert_entity("authors", detail.author, skip_movie_id=pending_id) if detail.author else None
        )
        values = (
            detail.oreno3d_url,
            detail.external_video_url,
            detail.title,
            author_id,
            detail.author.name if detail.author else None,
            detail.thumbnail_url,
            detail.published_at,
            detail.view_count,
            detail.favorite_count,
            detail.author_comment,
            now,
            now,
        )
        row = self.conn.execute(
            """
            INSERT INTO movies (
                oreno3d_url, external_video_url, title, author_id, author_display_name, thumbnail_url,
                published_at, view_count, favorite_count, author_comment, detail_fetched_at, updated_at,
                source_site_id, status, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)
            ON CONFLICT(source_site_id) DO UPDATE SET
                oreno3d_url = excluded.oreno3d_url,
                external_video_url = excluded.external_video_url,
                title = excluded.title,
                author_id = excluded.author_id,
                author_display_name = excluded.author_display_name,
                thumbnail_url = COALESCE(excluded.thumbnail_url, movies.thumbnail_url),
                published_at = excluded.published_at,
                view_count = excluded.view_count,
                favorite_count = excluded.favorite_count,
                author_comment = excluded.author_comment,
                detail_fetched_at = excluded.detail_fetched_at,
                status = 'active',
                updated_at = excluded.updated_at
            RETURNING id
            """,
            (*values, detail.source_site_id, now),
        ).fetchone()
        movie_id = int(row["id"])
        relations: tuple[tuple[EntityKind, list[EntityRef]], ...] = (
            ("tags", detail.tags),
            ("origins", detail.origins),
            ("characters", detail.characters),
        )
        for kind, entities in relations:
            ids = [self._upsert_entity(kind, entity, skip_movie_id=movie_id) for entity in entities]
            self._replace_relations(movie_id, kind, ids)
        self._reindex_search(movie_id)
        self._bump_revision()

    def mark_movie_missing(self, source_site_id: int, oreno3d_url: str) -> None:
        existing = self.conn.execute(
            "SELECT id, status FROM movies WHERE source_site_id = ?", (source_site_id,)
        ).fetchone()
        if existing is not None and existing["status"] == "suppressed":
            return
        now = utc_now()
        row = self.conn.execute(
            """
            INSERT INTO movies (
                source_site_id, oreno3d_url, status, detail_fetched_at, created_at, updated_at
            )
            VALUES (?, ?, 'missing', ?, ?, ?)
            ON CONFLICT(source_site_id) DO UPDATE SET
                oreno3d_url = excluded.oreno3d_url,
                status = 'missing',
                detail_fetched_at = excluded.detail_fetched_at,
                updated_at = excluded.updated_at
            RETURNING id
            """,
            (source_site_id, oreno3d_url, now, now, now),
        ).fetchone()
        self._reindex_search(int(row["id"]))
        self._bump_revision()

    def suppress_movies(
        self,
        source_site_ids: Iterable[int],
        *,
        base_url: str = "https://oreno3d.com",
        reason: str | None = None,
    ) -> int:
        """Permanently suppress local entries (rights-holder/operator takedown) across sync runs."""

        ids = list(dict.fromkeys(source_site_ids))
        if not ids:
            return 0
        now = utc_now()
        root = base_url.rstrip("/")
        clean_reason = (reason or "").strip()
        with self.transaction():
            for sid in ids:
                prior = self.conn.execute(
                    "SELECT status FROM movies WHERE source_site_id = ?", (sid,)
                ).fetchone()
                if prior is not None and prior["status"] == "missing":
                    self.set_state(f"suppressed_prior_missing:{sid}", "1")
                if clean_reason:
                    self.set_state(f"suppressed_reason:{sid}", clean_reason[:500])
                row = self.conn.execute(
                    """
                    INSERT INTO movies (source_site_id, oreno3d_url, status, created_at, updated_at)
                    VALUES (?, ?, 'suppressed', ?, ?)
                    ON CONFLICT(source_site_id) DO UPDATE SET
                        status = 'suppressed',
                        updated_at = excluded.updated_at
                    RETURNING id
                    """,
                    (sid, f"{root}/movies/{sid}", now, now),
                ).fetchone()
                self._reindex_search(int(row["id"]))
                self.conn.execute(
                    "DELETE FROM crawl_errors WHERE entity_type = 'movie' AND entity_id = ?",
                    (str(sid),),
                )
            self._bump_revision()
        self.refresh_derived(full=True)
        return len(ids)

    def unsuppress_movies(self, source_site_ids: Iterable[int]) -> int:
        """Lift local suppression: restore metadata-bearing rows or drop empty stubs."""

        ids = list(dict.fromkeys(source_site_ids))
        if not ids:
            return 0
        now = utc_now()
        restored = 0
        with self.transaction():
            for sid in ids:
                row = self.conn.execute(
                    "SELECT id, title FROM movies WHERE source_site_id = ? AND status = 'suppressed'",
                    (sid,),
                ).fetchone()
                prior_missing = self.get_state(f"suppressed_prior_missing:{sid}") == "1"
                self.conn.execute(
                    "DELETE FROM crawl_state WHERE key IN (?, ?)",
                    (f"suppressed_prior_missing:{sid}", f"suppressed_reason:{sid}"),
                )
                if row is None:
                    continue
                movie_id = int(row["id"])
                if not row["title"]:
                    self.conn.execute("DELETE FROM movies WHERE id = ?", (movie_id,))
                else:
                    target_status = "missing" if prior_missing else "active"
                    self.conn.execute(
                        "UPDATE movies SET status = ?, updated_at = ? WHERE id = ?",
                        (target_status, now, movie_id),
                    )
                self._reindex_search(movie_id)
                restored += 1
            if restored:
                self._bump_revision()
        if restored:
            self.refresh_derived(full=True)
        return restored

    def reindex_all(self, *, verify: bool = False) -> None:
        """Rebuild both FTS5 indexes from active movies and optionally run integrity-check."""

        with self.transaction():
            rebuild_all_indexes(self.conn)
            self.conn.execute("DELETE FROM app_meta WHERE key = 'fts_dirty'")
            self.conn.execute(ACTIVE_MOVIES_REFRESH)
            if verify:
                verify_indexes(self.conn)
            self._bump_revision()
        self.conn.execute("PRAGMA optimize")

    # --- crawl bookkeeping -------------------------------------------------------------------

    def log_error(
        self,
        *,
        entity_type: str,
        entity_id: str,
        operation: str,
        url: str,
        error: BaseException,
        now: datetime | None = None,
    ) -> int:
        """Record a failure and schedule its next retry (exponential, capped). Returns attempts."""

        moment = now or datetime.now(UTC)
        row = self.conn.execute(
            "SELECT attempts FROM crawl_errors WHERE entity_type = ? AND entity_id = ? AND operation = ?",
            (entity_type, entity_id, operation),
        ).fetchone()
        attempts = 1 if row is None else int(row["attempts"]) + 1
        next_retry = moment + min(RETRY_CAP, RETRY_BASE * (2 ** (attempts - 1)))
        self.conn.execute(
            """
            INSERT INTO crawl_errors (
                entity_type, entity_id, operation, url, error_type, error_message, attempts,
                last_failed_at, next_retry_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(entity_type, entity_id, operation) DO UPDATE SET
                url = excluded.url,
                error_type = excluded.error_type,
                error_message = excluded.error_message,
                attempts = excluded.attempts,
                last_failed_at = excluded.last_failed_at,
                next_retry_at = excluded.next_retry_at
            """,
            (
                entity_type,
                entity_id,
                operation,
                url,
                type(error).__name__,
                str(error)[:2000],
                attempts,
                _iso(moment),
                _iso(next_retry),
            ),
        )
        return attempts

    def clear_error(self, *, entity_type: str, entity_id: str, operation: str) -> None:
        self.conn.execute(
            "DELETE FROM crawl_errors WHERE entity_type = ? AND entity_id = ? AND operation = ?",
            (entity_type, entity_id, operation),
        )

    def set_state(self, key: str, value: str | int) -> None:
        self.conn.execute(
            """
            INSERT INTO crawl_state (key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, str(value), utc_now()),
        )

    def get_state(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM crawl_state WHERE key = ?", (key,)).fetchone()
        return None if row is None else str(row["value"])

    def any_listed_since(self, source_ids: list[int], since: str) -> bool:
        """True if any of these movies was seen on a listing page at or after ``since``."""

        if not source_ids:
            return False
        placeholders = ", ".join("?" * len(source_ids))
        row = self.conn.execute(
            f"SELECT 1 FROM movies WHERE source_site_id IN ({placeholders}) AND list_seen_at >= ? LIMIT 1",
            (*source_ids, since),
        ).fetchone()
        return row is not None

    def get_state_int(self, key: str, default: int = 0) -> int:
        row = self.conn.execute("SELECT value FROM crawl_state WHERE key = ?", (key,)).fetchone()
        if row is None:
            return default
        try:
            return int(row["value"])
        except ValueError:
            return default

    def retryable_failed_movie_ids(self, *, max_attempts: int, now: datetime | None = None) -> list[int]:
        """Movies whose detail fetch failed, are due for a retry and haven't hit the cap."""

        rows = self.conn.execute(
            """
            SELECT ce.entity_id
            FROM crawl_errors ce
            LEFT JOIN movies m ON m.source_site_id = CAST(ce.entity_id AS INTEGER)
            WHERE ce.entity_type = 'movie' AND ce.operation = 'detail'
              AND ce.attempts < ? AND (ce.next_retry_at IS NULL OR ce.next_retry_at <= ?)
              AND COALESCE(m.status, 'active') != 'suppressed'
            ORDER BY ce.last_failed_at DESC
            """,
            (max_attempts, _iso(now or datetime.now(UTC))),
        ).fetchall()
        return [int(row["entity_id"]) for row in rows if ASCII_DIGITS_RE.fullmatch(str(row["entity_id"]))]

    def retryable_failed_listing_pages(self, *, max_attempts: int, now: datetime | None = None) -> list[int]:
        """Listing pages whose fetch failed, are due for a retry and haven't hit the cap."""

        rows = self.conn.execute(
            """
            SELECT entity_id
            FROM crawl_errors
            WHERE entity_type = 'listing' AND operation = 'list'
              AND attempts < ? AND (next_retry_at IS NULL OR next_retry_at <= ?)
            ORDER BY CAST(entity_id AS INTEGER) ASC
            """,
            (max_attempts, _iso(now or datetime.now(UTC))),
        ).fetchall()
        return [
            int(row["entity_id"])
            for row in rows
            if ASCII_DIGITS_RE.fullmatch(str(row["entity_id"])) and int(row["entity_id"]) >= 1
        ]

    def failed_listing_pages(self) -> set[int]:
        """All listing pages with an outstanding fetch error (due, backed off, or capped)."""

        rows = self.conn.execute(
            """
            SELECT entity_id
            FROM crawl_errors
            WHERE entity_type = 'listing' AND operation = 'list'
            """
        ).fetchall()
        return {
            int(row["entity_id"])
            for row in rows
            if ASCII_DIGITS_RE.fullmatch(str(row["entity_id"])) and int(row["entity_id"]) >= 1
        }

    def movies_missing_detail(self) -> list[int]:
        rows = self.conn.execute(
            """
            SELECT source_site_id FROM movies
            WHERE status = 'active' AND detail_fetched_at IS NULL
            ORDER BY source_site_id DESC
            """
        ).fetchall()
        return [int(row["source_site_id"]) for row in rows]

    def without_detail_errors(self, source_ids: list[int]) -> list[int]:
        """Keep listing order, deferring recorded failures to the retry queue."""

        if not source_ids:
            return []
        placeholders = ", ".join("?" * len(source_ids))
        rows = self.conn.execute(
            f"""
            SELECT entity_id FROM crawl_errors
            WHERE entity_type = 'movie' AND operation = 'detail'
              AND entity_id IN ({placeholders})
            """,
            [str(source_id) for source_id in source_ids],
        )
        failed = {row["entity_id"] for row in rows}
        return [source_id for source_id in source_ids if str(source_id) not in failed]

    def pending_detail_ids(self, *, limit: int) -> list[int]:
        """Active or re-listed missing movies needing detail fetch with no recorded detail error."""

        if limit <= 0:
            return []
        rows = self.conn.execute(
            """
            SELECT source_site_id
            FROM (
                SELECT m.source_site_id, m.list_seen_at
                FROM movies m
                WHERE m.status = 'active'
                  AND m.detail_fetched_at IS NULL
                  AND NOT EXISTS (
                      SELECT 1
                      FROM crawl_errors ce
                      WHERE ce.entity_type = 'movie'
                        AND ce.operation = 'detail'
                        AND ce.entity_id = CAST(m.source_site_id AS TEXT)
                  )
                UNION ALL
                SELECT m.source_site_id, m.list_seen_at
                FROM movies m
                WHERE m.status = 'missing'
                  AND m.detail_fetched_at IS NULL
                  AND NOT EXISTS (
                      SELECT 1
                      FROM crawl_errors ce
                      WHERE ce.entity_type = 'movie'
                        AND ce.operation = 'detail'
                        AND ce.entity_id = CAST(m.source_site_id AS TEXT)
                  )
            )
            ORDER BY list_seen_at ASC, source_site_id ASC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [int(row["source_site_id"]) for row in rows]

    def stale_detail_ids(
        self, *, window_days: int, refresh_after_hours: int, limit: int, now: datetime | None = None
    ) -> list[int]:
        """Recently published movies whose details (tags, counts…) are older than the TTL."""

        if limit <= 0 or window_days <= 0:
            return []
        moment = now or datetime.now(UTC)
        # ``published_at`` is stored in naive Asia/Tokyo time ('YYYY-MM-DD HH:MM').
        jst_cutoff = (moment.astimezone(SOURCE_TZ) - timedelta(days=window_days)).strftime("%Y-%m-%d %H:%M")
        rows = self.conn.execute(
            """
            SELECT source_site_id FROM movies
            WHERE status = 'active'
              AND detail_fetched_at IS NOT NULL AND detail_fetched_at < ?
              AND published_at >= ?
            ORDER BY detail_fetched_at ASC
            LIMIT ?
            """,
            (
                _iso(moment - timedelta(hours=refresh_after_hours)),
                jst_cutoff,
                limit,
            ),
        ).fetchall()
        return [int(row["source_site_id"]) for row in rows]

    # --- derived data & run history ----------------------------------------------------------

    def refresh_derived(self, *, full: bool = True) -> None:
        """Recompute time-decayed scores and, when ``full``, the ranking read model & FTS segments."""

        with self.transaction():
            dirty = self.conn.execute("SELECT value FROM app_meta WHERE key = 'fts_dirty'").fetchone()
            is_dirty = dirty is not None and dirty[0] == "1"
            if full:
                self.conn.execute(HOT_SCORE_UPDATE)
                for statement in ENTITY_STATS_REFRESH:
                    self.conn.execute(statement)
                self.conn.execute(ACTIVE_MOVIES_REFRESH)
                if is_dirty:
                    rebuild_all_indexes(self.conn)
                    self.conn.execute("DELETE FROM app_meta WHERE key = 'fts_dirty'")
                else:
                    merge_indexes(self.conn)
            else:
                self.conn.execute(HOT_SCORE_UPDATE_RECENT)
                if is_dirty:
                    rebuild_all_indexes(self.conn)
                    self.conn.execute("DELETE FROM app_meta WHERE key = 'fts_dirty'")
            self.conn.execute(
                "INSERT INTO app_meta(key, value) VALUES ('derived_refreshed_at', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (utc_now(),),
            )
            self._bump_revision()
        self.conn.execute("PRAGMA optimize")

    def start_run(self, mode: str) -> int:
        """Open a run record. Called under the sync lock, so any other 'running' row is orphaned."""

        now = utc_now()
        with self.transaction():
            self.conn.execute(
                "UPDATE sync_runs SET status = 'failed', finished_at = ?, "
                "error = COALESCE(error, 'abandoned: the process exited without finishing') "
                "WHERE status = 'running'",
                (now,),
            )
            row = self.conn.execute(
                "INSERT INTO sync_runs (mode, status, started_at) VALUES (?, 'running', ?) RETURNING id",
                (mode, now),
            ).fetchone()
            self._bump_revision()
        return int(row["id"])

    def finish_run(
        self,
        run_id: int,
        *,
        status: str,
        counters: dict[str, int],
        error: str | None = None,
        crawler: CrawlerStats | None = None,
    ) -> None:
        values: dict[str, object] = {name: counters[name] for name in RUN_COUNTERS if name in counters}
        if crawler is not None:
            values |= {
                "requests": crawler.requests,
                "retries": crawler.retries,
                "throttled": crawler.throttled,
                "status_codes": json.dumps(dict(sorted(crawler.status_codes.items()))),
            }
        assignments = "".join(f", {name} = ?" for name in values)
        with self.transaction():
            self.conn.execute(
                f"UPDATE sync_runs SET status = ?, finished_at = ?, error = ?{assignments} WHERE id = ?",
                (status, utc_now(), error, *values.values(), run_id),
            )
            self._bump_revision()
