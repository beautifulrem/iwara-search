from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from search_iwara.models import MovieListItem, SearchFilters
from search_iwara.storage import (
    SCHEMA_VERSION,
    CrawlStore,
    RankingStore,
    SchemaVersionError,
    SearchStore,
    connect,
    migrate,
)
from tests.factories import make_detail, seed

BOOLEAN_FIXTURE = (
    make_detail(
        101,
        title="amber night dance",
        author=(10, "Author A"),
        tags=[(1, "Tag One"), (2, "Tag Two")],
        origins=[(11, "Origin A")],
        characters=[(21, "Character A")],
    ),
    make_detail(
        102,
        title="amber dawn",
        author=(20, "Author B"),
        tags=[(2, "Tag Two"), (3, "Tag Three")],
        origins=[(12, "Origin B")],
        characters=[(22, "Character B")],
        published_at="2026-04-10 05:12",
    ),
    make_detail(
        103,
        title="moonlight parade",
        author=(10, "Author A"),
        tags=[(3, "Tag Three")],
        origins=[(11, "Origin A")],
        characters=[(23, "Character C")],
        published_at="2026-04-09 05:12",
    ),
)


@pytest.fixture
def search(store: CrawlStore) -> SearchStore:
    seed(store, BOOLEAN_FIXTURE)
    return SearchStore(store.conn)


def ids(search: SearchStore, **kwargs: object) -> list[int]:
    result = search.search(SearchFilters(**kwargs), page=1, page_size=20, max_results=10_000)  # type: ignore[arg-type]
    return [card.source_site_id for card in result.items]


@pytest.mark.parametrize(
    ("filters", "expected"),
    [
        ({"q": "amber night", "title_mode": "all"}, [101]),
        ({"q": "amber night", "title_mode": "any"}, [101, 102]),
        ({"author_any": [10]}, [101, 103]),
        ({"author_not": [10]}, [102]),
        ({"tag_all": [2, 3]}, [102]),
        ({"tag_any": [1, 3]}, [101, 102, 103]),
        ({"tag_not": [1]}, [102, 103]),
        ({"q": "amber", "author_any": [20], "tag_not": [1]}, [102]),
        ({"origin_any": [11]}, [101, 103]),
        ({"origin_not": [11]}, [102]),
        ({"character_any": [22]}, [102]),
        ({"character_not": [21]}, [102, 103]),
        ({"published_from": "2026-04-10", "published_to": "2026-04-11"}, [101, 102]),
        ({"published_to": "2026-04-09"}, [103]),
        ({"min_views": 1020, "max_views": 1030, "min_favorites": 102, "max_favorites": 103}, [102, 103]),
        ({"sort": "published_asc"}, [103, 102, 101]),
        ({"sort": "views_desc"}, [103, 102, 101]),
        ({"sort": "favorites_asc"}, [101, 102, 103]),
        ({"sort": "popularity_desc"}, [103, 102, 101]),
    ],
)
def test_boolean_search(search: SearchStore, filters: dict[str, object], expected: list[int]):
    assert ids(search, **filters) == expected


def test_search_matches_names_not_just_titles(search: SearchStore):
    assert ids(search, q="Three") == [102, 103]  # tag name only
    assert ids(search, q="moonlight Three") == [103]  # title AND tag
    assert ids(search, q="parade Character") == [103]  # title AND character name
    assert ids(search, q="Origin", title_mode="any") == [101, 102, 103]


def test_cjk_substring_search(store: CrawlStore):
    title = "【MMD】潜入!射精我慢賭博!~キヴォトスのピンク色の闇を暴け!~"
    seed(store, (make_detail(201, title=title, author=(30, "Author C"), tags=[(4, "Tag Four")]),))
    search = SearchStore(store.conn)
    assert search.trigram
    assert ids(search, q="キヴォトス") == [201]  # trigram FTS
    assert ids(search, q="我慢") == [201]  # 2 chars -> LIKE fallback
    assert ids(search, q="【MMD】潜入！射精我慢賭博！～キヴォトスのピンク色の闇を暴け！～") == [201]  # NFKC
    assert ids(search, q="MMD キヴォトス") == [201]
    assert ids(search, q='"quoted" 100%') == []  # FTS/LIKE metacharacters are escaped


def test_result_window_is_capped(store: CrawlStore):
    seed(store, tuple(make_detail(i, title=f"movie {i}") for i in range(1, 31)))
    result = SearchStore(store.conn).search(SearchFilters(), page=99, page_size=10, max_results=25)
    assert result.total == 25
    assert result.total_is_capped
    assert result.page == 3  # clamped to the last page
    assert result.page_count == 3


def test_detail_replaces_relations_without_duplicates(store: CrawlStore):
    seed(store, (make_detail(101, title="alpha", tags=[(1, "Tag One"), (2, "Tag Two")]),))
    seed(store, (make_detail(101, title="alpha updated", tags=[(2, "Tag Two")]),))
    movie = SearchStore(store.conn).get_movie(101)
    assert movie is not None
    assert movie.card.title == "alpha updated"
    assert [tag.id for tag in movie.tags] == [2]
    assert ids(SearchStore(store.conn), q="alpha updated") == [101]
    assert SearchStore(store.conn).get_movie(999) is None


def test_related_movies_are_weighted(store: CrawlStore):
    seed(
        store,
        (
            make_detail(
                101,
                title="A",
                author=(10, "Author A"),
                tags=[(1, "dance"), (2, "voice")],
                origins=[(11, "Genshin")],
                characters=[(21, "Amber")],
            ),
            make_detail(
                102,
                title="B",
                author=(10, "Author A"),
                tags=[(1, "dance"), (3, "mmd")],
                origins=[(12, "Vocaloid")],
                characters=[(21, "Amber"), (22, "Lumine")],
            ),  # 10+5+1
            make_detail(
                103,
                title="C",
                author=(20, "Author B"),
                tags=[(2, "voice"), (4, "r18")],
                origins=[(11, "Genshin")],
                characters=[(23, "Lisa")],
            ),  # 5+1
            make_detail(
                104,
                title="D",
                author=(30, "Author C"),
                tags=[(5, "solo")],
                origins=[(13, "Honkai")],
                characters=[(24, "Bronya")],
            ),  # 0
        ),
    )
    related = SearchStore(store.conn).related_movies(101)
    assert [card.source_site_id for card in related] == [102, 103]
    assert related[0].author_name == "Author A"


def test_list_upsert_tracks_new_and_changed(store: CrawlStore):
    item = MovieListItem(500, "https://oreno3d.com/movies/500", "fresh", "Someone", None, 1, 0)
    with store.transaction():
        first = store.upsert_movie_list_item(item)
        same = store.upsert_movie_list_item(item)
        changed = store.upsert_movie_list_item(
            MovieListItem(500, "https://oreno3d.com/movies/500", "fresh", "Someone", None, 5, 0)
        )
    assert (first.is_new, first.needs_detail) == (True, True)
    assert (same.is_new, same.list_changed, same.needs_detail) == (False, False, True)
    assert changed.list_changed
    assert ids(SearchStore(store.conn), q="Someone") == [500]  # list-only rows are searchable too


def test_missing_movies_are_hidden(store: CrawlStore):
    seed(store, (make_detail(101, title="gone soon"),))
    with store.transaction():
        store.mark_movie_missing(101, "https://oreno3d.com/movies/101")
    assert ids(SearchStore(store.conn)) == []
    movie = SearchStore(store.conn).get_movie(101)
    assert movie is not None
    assert movie.status == "missing"


def test_error_backoff_and_cap(store: CrawlStore):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    error = RuntimeError("boom")
    with store.transaction():
        for _ in range(3):
            store.log_error(
                entity_type="movie", entity_id="7", operation="detail", url="u", error=error, now=now
            )
    row = store.conn.execute("SELECT attempts, next_retry_at, error_type FROM crawl_errors").fetchone()
    assert row["attempts"] == 3
    assert row["error_type"] == "RuntimeError"
    assert row["next_retry_at"] == (now + timedelta(hours=2)).isoformat()  # 30min * 2^2
    assert store.retryable_failed_movie_ids(max_attempts=6, now=now) == []  # not due yet
    assert store.retryable_failed_movie_ids(max_attempts=6, now=now + timedelta(hours=3)) == [7]
    assert store.retryable_failed_movie_ids(max_attempts=3, now=now + timedelta(days=30)) == []  # capped
    with store.transaction():
        store.clear_error(entity_type="movie", entity_id="7", operation="detail")
    assert store.conn.execute("SELECT COUNT(*) FROM crawl_errors").fetchone()[0] == 0


def test_retryable_failed_listing_pages_filters_and_uses_index(store: CrawlStore):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    error = RuntimeError("HTTP 503")
    with store.transaction():
        for page in ("6", "4", "0", "bad"):
            store.log_error(
                entity_type="listing", entity_id=page, operation="list", url=f"u/{page}", error=error, now=now
            )
        store.log_error(
            entity_type="movie", entity_id="5", operation="detail", url="u/m5", error=error, now=now
        )
        # Page 2 with NULL next_retry_at is immediately due.
        store.log_error(
            entity_type="listing", entity_id="2", operation="list", url="u/2", error=error, now=now
        )
        store.conn.execute(
            "UPDATE crawl_errors SET next_retry_at = NULL WHERE entity_type = 'listing' AND entity_id = '2'"
        )
        # Page 4 hits 3 attempts.
        for _ in range(2):
            store.log_error(
                entity_type="listing", entity_id="4", operation="list", url="u/4", error=error, now=now
            )

    assert store.failed_listing_pages() == {2, 4, 6}
    assert store.retryable_failed_listing_pages(max_attempts=6, now=now) == [2]
    assert store.retryable_failed_listing_pages(max_attempts=6, now=now + timedelta(hours=3)) == [2, 4, 6]
    assert store.retryable_failed_listing_pages(max_attempts=3, now=now + timedelta(days=30)) == [2, 6]

    plan = " ".join(
        row["detail"]
        for row in store.conn.execute(
            """
            EXPLAIN QUERY PLAN
            SELECT entity_id FROM crawl_errors
            WHERE entity_type = 'listing' AND operation = 'list'
              AND attempts < ? AND (next_retry_at IS NULL OR next_retry_at <= ?)
            """,
            (6, (now + timedelta(hours=3)).isoformat()),
        ).fetchall()
    )
    assert "idx_crawl_errors_retry" in plan


def test_pending_detail_ids_respects_errors_suppression_and_limit(store: CrawlStore):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    error = RuntimeError("HTTP 503")
    with store.transaction():
        for sid in (10, 11, 12, 13, 14, 15):
            store.upsert_movie_list_item(
                MovieListItem(sid, f"https://oreno3d.com/movies/{sid}", f"t{sid}", None, None, None, None)
            )
        store.conn.execute(
            "UPDATE movies SET list_seen_at = '2026-01-01T00:00:00+00:00' WHERE source_site_id = 10"
        )
        store.conn.execute(
            "UPDATE movies SET list_seen_at = '2026-01-01T00:05:00+00:00' WHERE source_site_id = 11"
        )
        # 12 is in detail backoff; 13 has exhausted attempts; 15 is missing; 16 is already detailed.
        store.log_error(
            entity_type="movie", entity_id="12", operation="detail", url="u/12", error=error, now=now
        )
        for _ in range(3):
            store.log_error(
                entity_type="movie", entity_id="13", operation="detail", url="u/13", error=error, now=now
            )
        store.mark_movie_missing(15, "https://oreno3d.com/movies/15")
        store.apply_movie_detail(make_detail(16, title="detailed"))
    store.suppress_movies([14])

    assert store.pending_detail_ids(limit=10) == [10, 11]
    assert store.pending_detail_ids(limit=1) == [10]
    assert store.pending_detail_ids(limit=0) == []

    # Re-listing a previously missing movie resets detail_fetched_at (keeping status='missing')
    # so pending_detail_ids picks it up if detail processing is interrupted, until marked missing again.
    with store.transaction():
        store.upsert_movie_list_item(
            MovieListItem(15, "https://oreno3d.com/movies/15", "t15", None, None, None, None)
        )
        store.conn.execute(
            "UPDATE movies SET list_seen_at = '2026-01-01T00:10:00+00:00' WHERE source_site_id = 15"
        )
    assert store.conn.execute(
        "SELECT status, detail_fetched_at FROM movies WHERE source_site_id = 15"
    ).fetchone()[:2] == ("missing", None)
    assert store.pending_detail_ids(limit=10) == [10, 11, 15]
    with store.transaction():
        store.mark_movie_missing(15, "https://oreno3d.com/movies/15")
    assert store.pending_detail_ids(limit=10) == [10, 11]

    plan = " ".join(
        row["detail"]
        for row in store.conn.execute(
            """
            EXPLAIN QUERY PLAN
            SELECT source_site_id
            FROM (
                SELECT m.source_site_id, m.list_seen_at
                FROM movies m
                WHERE m.status = 'active'
                  AND m.detail_fetched_at IS NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM crawl_errors ce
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
                      SELECT 1 FROM crawl_errors ce
                      WHERE ce.entity_type = 'movie'
                        AND ce.operation = 'detail'
                        AND ce.entity_id = CAST(m.source_site_id AS TEXT)
                  )
            )
            ORDER BY list_seen_at ASC, source_site_id ASC
            LIMIT 10
            """
        ).fetchall()
    )
    assert "idx_movies_detail_fetched" in plan
    assert "SCAN m" not in plan


def test_stale_detail_selection(store: CrawlStore):
    seed(
        store,
        (
            make_detail(1, title="recent", published_at="2026-09-25 10:00"),
            make_detail(2, title="old", published_at="2020-01-01 10:00"),
        ),
    )
    store.conn.execute("UPDATE movies SET detail_fetched_at = '2026-09-01T00:00:00+00:00'")
    now = datetime(2026, 10, 1, tzinfo=UTC)
    assert store.stale_detail_ids(window_days=30, refresh_after_hours=72, limit=10, now=now) == [1]
    assert store.stale_detail_ids(window_days=30, refresh_after_hours=72, limit=0, now=now) == []


def test_state_and_missing_detail_queue(store: CrawlStore):
    with store.transaction():
        store.set_state("k", 5)
        store.set_state("bad", "x")
        store.upsert_movie_list_item(
            MovieListItem(9, "https://oreno3d.com/movies/9", "t", None, None, None, None)
        )
    assert store.get_state_int("k") == 5
    assert store.get_state_int("bad", 3) == 3
    assert store.get_state_int("missing", 7) == 7
    assert store.movies_missing_detail() == [9]


def test_transactions_roll_back_and_nest(store: CrawlStore):
    def failing_unit_of_work() -> None:
        with store.transaction():
            store.set_state("k", 1)
            with store.transaction():
                store.set_state("j", 2)
            raise RuntimeError

    with pytest.raises(RuntimeError):
        failing_unit_of_work()
    assert store.get_state_int("k") == 0
    assert store.get_state_int("j") == 0


def test_rankings_and_autocomplete(seeded: CrawlStore):
    rankings = RankingStore(seeded.conn)
    authors = rankings.top("authors", limit=10)
    assert [row.name for row in authors] == ["Author Eleven", "Author Twelve"]
    assert authors[0].movie_count == 2
    assert rankings.count("categories") == 4
    categories = rankings.top("categories", limit=2, offset=1)
    assert len(categories) == 2
    assert {row.kind for row in rankings.top("categories", limit=10)} == {"tags", "origins"}
    assert rankings.count("tags", q="alpha") == 1
    assert [row.name for row in rankings.top("tags", limit=5, q="ALPHA", sort="movies")] == ["Tag Alpha"]
    assert [row.name for row in rankings.top("authors", limit=5, sort="views")] == [
        "Author Eleven",
        "Author Twelve",
    ]
    top = rankings.top_movies_by_author([11, 12], per_author=1)
    assert [card.source_site_id for card in top[11]] == [200]
    workbench = rankings.facet_workbench(limit=2)
    assert set(workbench) == {"characters", "tags", "authors", "origins"}

    search = SearchStore(seeded.conn)
    assert [item.name for item in search.autocomplete("authors", "eleven")] == ["Author Eleven"]
    assert [item.name for item in search.autocomplete("tags", "")][:1] == ["Tag Alpha"]  # most popular first
    assert search.autocomplete("tags", "%") == []  # LIKE wildcards are literal
    assert [item.id for item in search.resolve_entities("tags", [32, 999, 31])] == [32, 31]
    assert search.resolve_entities("tags", []) == []


def test_dataset_status_and_runs(store: CrawlStore):
    rankings = RankingStore(store.conn)
    assert rankings.dataset_status().last_success_at is None
    run = store.start_run("latest")
    store.finish_run(run, status="success", counters={"pages_checked": 2, "bogus": 1})
    status = rankings.dataset_status()
    assert status.last_run_status == "success"
    assert status.last_success_at is not None
    row = store.conn.execute("SELECT pages_checked FROM sync_runs").fetchone()
    assert row[0] == 2


def test_migrate_is_idempotent(db_path: Path):
    connection = connect(db_path)
    assert migrate(connection) == SCHEMA_VERSION
    assert migrate(connection) == 0
    connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    with pytest.raises(RuntimeError, match="newer"):
        migrate(connection)
    connection.close()


def test_migrate_rejects_newer_schema_with_rollback_guidance(db_path: Path) -> None:
    connection = connect(db_path)
    try:
        assert migrate(connection) == SCHEMA_VERSION
        future = SCHEMA_VERSION + 1
        connection.execute(f"PRAGMA user_version = {future}")
        with pytest.raises(SchemaVersionError) as exc_info:
            migrate(connection)
        assert isinstance(exc_info.value, RuntimeError)
        message = str(exc_info.value)
        assert f"v{future}" in message
        assert f"v{SCHEMA_VERSION}" in message
        assert "upgrade search-iwara" in message
        assert "restore a backup" in message
        assert connection.execute("PRAGMA user_version").fetchone()[0] == future
    finally:
        connection.close()


def test_migrate_rechecks_user_version_inside_transaction(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from search_iwara.storage import migrations as migrations_mod

    conn1 = connect(db_path)
    conn2 = connect(db_path)
    try:
        real_current_version = migrations_mod.current_version
        calls = 0

        def race_on_first_read(conn: sqlite3.Connection) -> int:
            nonlocal calls
            version = real_current_version(conn)
            calls += 1
            if calls == 1 and conn is conn1:
                # Simulate another process migrating the database to SCHEMA_VERSION before BEGIN IMMEDIATE
                assert migrate(conn2) == SCHEMA_VERSION
            return version

        monkeypatch.setattr(migrations_mod, "current_version", race_on_first_read)
        assert migrate(conn1) == 0
        assert real_current_version(conn1) == SCHEMA_VERSION

        # Also cover racing against a newer schema version written before BEGIN IMMEDIATE
        future = SCHEMA_VERSION + 1
        conn2.execute(f"PRAGMA user_version = {SCHEMA_VERSION - 1}")
        future_calls = 0

        def race_to_future(conn: sqlite3.Connection) -> int:
            nonlocal future_calls
            version = real_current_version(conn)
            future_calls += 1
            if future_calls == 1 and conn is conn1:
                conn2.execute(f"PRAGMA user_version = {future}")
            return version

        monkeypatch.setattr(migrations_mod, "current_version", race_to_future)
        with pytest.raises(SchemaVersionError):
            migrate(conn1)
        assert real_current_version(conn1) == future
    finally:
        conn1.close()
        conn2.close()


def test_migrates_legacy_database_and_sanitises_urls(tmp_path: Path):
    """A 0.1.x database (no user_version, title-only FTS, unsafe URL) upgrades in place."""

    path = tmp_path / "legacy.sqlite3"
    legacy = sqlite3.connect(path)
    legacy.executescript(
        """
        CREATE TABLE authors (id INTEGER PRIMARY KEY AUTOINCREMENT, source_site_id INTEGER NOT NULL UNIQUE,
            name TEXT NOT NULL, oreno3d_url TEXT, created_at TEXT, updated_at TEXT);
        CREATE TABLE movies (id INTEGER PRIMARY KEY AUTOINCREMENT, source_site_id INTEGER NOT NULL UNIQUE,
            oreno3d_url TEXT NOT NULL, external_video_url TEXT, title TEXT NOT NULL DEFAULT '',
            author_id INTEGER, author_display_name TEXT, thumbnail_url TEXT, published_at TEXT,
            view_count INTEGER, favorite_count INTEGER, author_comment TEXT, status TEXT NOT NULL DEFAULT 'active',
            list_seen_at TEXT, detail_fetched_at TEXT, created_at TEXT, updated_at TEXT);
        CREATE TABLE crawl_errors (id INTEGER PRIMARY KEY AUTOINCREMENT, entity_type TEXT NOT NULL,
            entity_id TEXT NOT NULL, operation TEXT NOT NULL, url TEXT NOT NULL, error_message TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 1, last_failed_at TEXT NOT NULL,
            UNIQUE(entity_type, entity_id, operation));
        CREATE INDEX idx_movies_status ON movies(status);
        CREATE VIRTUAL TABLE movie_fts USING fts5(title, content='movies', content_rowid='id');
        CREATE TRIGGER movies_ai AFTER INSERT ON movies BEGIN
            INSERT INTO movie_fts(rowid, title) VALUES (new.id, new.title);
        END;
        INSERT INTO authors (source_site_id, name) VALUES (5, 'Legacy Author');
        INSERT INTO movies (source_site_id, oreno3d_url, external_video_url, title, author_id, view_count,
                            author_comment)
        VALUES (1, 'https://oreno3d.com/movies/1', 'javascript:alert(1)//iwara', 'ダンス練習動画', 1, 10,
                'first\\nsecond it\\''s');
        """
    )
    legacy.close()

    store = CrawlStore.open(path)
    assert store.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert store.conn.execute("SELECT external_video_url FROM movies").fetchone()[0] is None
    assert store.conn.execute("SELECT author_comment FROM movies").fetchone()[0] == "first\nsecond it's"
    search = SearchStore(store.conn)
    assert ids(search, q="練習動画") == [1]
    assert ids(search, q="練習") == [1]  # 2-char CJK token served by the n-gram index
    assert ids(search, q="Legacy Author") == [1]
    assert [row.name for row in RankingStore(store.conn).top("authors", limit=5)] == ["Legacy Author"]
    store.close()


def test_readonly_connection_rejects_writes_and_missing_db(seeded: CrawlStore, db_path: Path, tmp_path: Path):
    readonly = connect(db_path, readonly=True)
    with pytest.raises(sqlite3.OperationalError):
        readonly.execute("DELETE FROM movies")
    readonly.close()
    from search_iwara.storage import StorageError

    with pytest.raises(StorageError):
        connect(tmp_path / "nope.sqlite3", readonly=True)


def test_short_tokens_are_served_by_the_short_index(store: CrawlStore):
    seed(
        store,
        (
            make_detail(1, title="MMD summer 夏祭り", tags=[(1, "3D")]),
            make_detail(2, title="plain summer walk", tags=[(2, "misc")]),
        ),
    )
    search = SearchStore(store.conn)
    assert ids(search, q="mm") == [1]  # word prefix ("MMD"), not the substring in "summer"
    assert ids(search, q="3d") == [1]  # tag names are indexed too
    assert ids(search, q="夏") == [1]  # CJK unigram
    assert ids(search, q="祭り") == [1]  # CJK bigram
    assert ids(search, q="mm walk", title_mode="any") == [2, 1]
    plan = " ".join(
        str(row[3])
        for row in store.conn.execute(
            "EXPLAIN QUERY PLAN SELECT rowid FROM movie_search_short WHERE movie_search_short MATCH ?",
            ('"mm"*',),
        )
    )
    assert "VIRTUAL TABLE INDEX" in plan


def test_fts_consistency_on_missing_and_entity_rename(store: CrawlStore) -> None:
    seed(
        store,
        (
            make_detail(
                10,
                title="First Stage",
                author=(7, "OldCreator"),
                tags=[(50, "OldTagName"), (51, "水着")],
                characters=[(60, "OldChar")],
                origins=[(70, "OldOrigin")],
            ),
            make_detail(
                11,
                title="Second Stage",
                author=(7, "OldCreator"),
                tags=[(50, "OldTagName")],
                characters=[(60, "OldChar")],
                origins=[(70, "OldOrigin")],
            ),
        ),
    )
    search = SearchStore(store.conn)
    assert sorted(ids(search, q="OldCreator")) == [10, 11]

    # Marking movie 11 missing removes its FTS rows immediately, and restoring re-adds them.
    store.mark_movie_missing(11, "https://oreno3d.com/movies/11")
    fts_rows = [
        r[0]
        for r in store.conn.execute(
            "SELECT rowid FROM movie_search WHERE movie_search MATCH '\"Second Stage\"'"
        )
    ]
    short_rows = [
        r[0]
        for r in store.conn.execute(
            "SELECT rowid FROM movie_search_short WHERE movie_search_short MATCH '\"Second\"*'"
        )
    ]
    assert fts_rows == []
    assert short_rows == []
    assert RankingStore(store.conn).dataset_status().movie_count == 1

    # Upstream renames entities on a third movie -> movie 10's FTS keywords update immediately!
    store.apply_movie_detail(
        make_detail(
            12,
            title="Third Stage",
            author=(7, "RenamedCreator"),
            tags=[(50, "RenamedTag")],
            characters=[(60, "RenamedChar")],
            origins=[(70, "RenamedOrigin")],
        )
    )
    assert ids(search, q="OldCreator") == []
    assert sorted(ids(search, q="RenamedCreator")) == [10, 12]
    assert sorted(ids(search, q="RenamedTag")) == [10, 12]
    assert sorted(ids(search, q="RenamedChar")) == [10, 12]
    assert sorted(ids(search, q="RenamedOrigin")) == [10, 12]


def test_jst_hot_score_and_stale_cutoff(store: CrawlStore) -> None:
    from datetime import UTC, datetime, timedelta
    from zoneinfo import ZoneInfo

    jst = ZoneInfo("Asia/Tokyo")
    now_utc = datetime.now(UTC)
    now_jst = now_utc.astimezone(jst)
    one_hour_ago_jst = (now_jst - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M")
    eight_hours_ago_jst = (now_jst - timedelta(hours=8)).strftime("%Y-%m-%d %H:%M")

    seed(
        store,
        (
            make_detail(1, title="Fresh 1h", published_at=one_hour_ago_jst, views=1000, favorites=0),
            make_detail(2, title="Older 8h", published_at=eight_hours_ago_jst, views=1000, favorites=0),
        ),
    )
    scores = dict(store.conn.execute("SELECT source_site_id, hot_score FROM movies").fetchall())
    # 1h old in JST (~1000 / 7) must strictly outrank 8h old in JST (~1000 / 14)
    assert scores[1] > scores[2] * 1.5

    # Stale detail cutoff uses JST wall clock to compare against naive JST published_at
    store.conn.execute("UPDATE movies SET detail_fetched_at = '2020-01-01T00:00:00+00:00'")
    stale = store.stale_detail_ids(window_days=1, refresh_after_hours=1, limit=10, now=now_utc)
    assert sorted(stale) == [1, 2]


def test_nfkc_entity_autocomplete_and_resolution(store: CrawlStore) -> None:
    seed(store, (make_detail(1, title="Test", tags=[(1, "4K"), (2, "MMD"), (3, "ダンス")]),))
    search = SearchStore(store.conn)
    assert [e.name for e in search.autocomplete("tags", "４Ｋ")] == ["4K"]
    assert [e.name for e in search.autocomplete("tags", "ｍｍｄ")] == ["MMD"]
    assert [e.name for e in search.autocomplete("tags", "ﾀﾞﾝｽ")] == ["ダンス"]
    matched, unmatched = search.resolve_entity_names("tags", "４Ｋ，ＭＭＤ、ﾀﾞﾝｽ,UnknownTag")
    assert matched == [1, 2, 3]
    assert unmatched == ["UnknownTag"]


def test_missing_movie_keeps_related_movies_and_tags(store: CrawlStore) -> None:
    seed(
        store,
        (
            make_detail(1, title="Archived Original", author=(9, "StudioX"), tags=[(1, "4K"), (2, "MMD")]),
            make_detail(2, title="Active Sibling", author=(9, "StudioX"), tags=[(1, "4K"), (3, "60fps")]),
        ),
    )
    store.mark_movie_missing(1, "https://oreno3d.com/movies/1")
    store.refresh_derived()
    search = SearchStore(store.conn)
    detail = search.get_movie(1)
    assert detail is not None
    assert detail.status == "missing"
    related = search.related_movies(1)
    assert [card.source_site_id for card in related] == [2]
    assert {tag.name for tag in related[0].tags} == {"4K", "60fps"}


def test_suppress_and_unsuppress_survive_crawl_ops(store: CrawlStore) -> None:
    from search_iwara.models import MovieListItem

    seed(
        store,
        (
            make_detail(100, title="Disputed Work", author=(1, "Creator"), tags=[(1, "MMD")]),
            make_detail(101, title="Normal Work", author=(1, "Creator"), tags=[(1, "MMD")]),
        ),
    )
    search = SearchStore(store.conn)
    rankings = RankingStore(store.conn)

    assert store.suppress_movies([100, 999]) == 2  # 100 existing + 999 pre-emptive stub
    assert search.get_movie(100) is None
    assert ids(search, q="Disputed") == []
    assert rankings.dataset_status().movie_count == 1

    # Subsequent crawl list/detail/missing calls must NOT resurrect suppressed items
    res = store.upsert_movie_list_item(
        MovieListItem(
            source_site_id=100,
            oreno3d_url="https://oreno3d.com/movies/100",
            title="Disputed Work Updated",
            author_name="Creator",
            thumbnail_url=None,
            view_count=999,
            favorite_count=99,
        )
    )
    assert res.needs_detail is False
    assert res.list_changed is False
    store.apply_movie_detail(make_detail(100, title="Disputed Work Resurrected"))
    store.mark_movie_missing(100, "https://oreno3d.com/movies/100")
    assert search.get_movie(100) is None
    assert ids(search, q="Disputed") == []

    # Unsuppress restores metadata-bearing 100 and drops empty stub 999
    assert store.unsuppress_movies([100, 999]) == 2
    assert search.get_movie(100) is not None
    assert ids(search, q="Disputed") == [100]
    assert store.conn.execute("SELECT 1 FROM movies WHERE source_site_id = 999").fetchone() is None
    store.reindex_all(verify=True)


def test_dynamic_facet_counts_and_v4_to_v5_upgrade(tmp_path: Path) -> None:
    from search_iwara.storage.migrations import MIGRATIONS

    path = tmp_path / "v4.sqlite3"
    conn = connect(path)
    # Build v1..v4 manually with legacy uncompacted FTS DDL and a 'missing' ghost row in FTS
    for idx, fn in enumerate(MIGRATIONS[:4], start=1):
        conn.execute("BEGIN IMMEDIATE")
        fn(conn)
        conn.execute(f"PRAGMA user_version = {idx}")
        conn.execute("COMMIT")
    conn.execute("DROP TABLE movie_search")
    conn.execute("CREATE VIRTUAL TABLE movie_search USING fts5(title, keywords, tokenize='trigram')")
    conn.execute(
        "INSERT INTO movies (id, source_site_id, oreno3d_url, title, status) "
        "VALUES (1, 1, 'https://oreno3d.com/movies/1', 'Active Gem', 'active'), "
        "       (2, 2, 'https://oreno3d.com/movies/2', 'Missing Ghost', 'missing')"
    )
    conn.execute(
        "INSERT INTO movie_search(rowid, title, keywords) VALUES (1, 'Active Gem', ''), (2, 'Missing Ghost', '')"
    )

    # Migrate v4 -> v5
    assert migrate(conn) == 1
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert int(conn.execute("SELECT value FROM app_meta WHERE key = 'active_movies'").fetchone()[0]) == 1
    ghost = conn.execute("SELECT rowid FROM movie_search WHERE movie_search MATCH '\"Missing\"'").fetchall()
    assert ghost == []

    store = CrawlStore(conn)
    store.apply_movie_detail(
        make_detail(3, title="Active Gem Encore", author=(5, "Kuro"), tags=[(10, "4K"), (11, "60fps")])
    )
    store.refresh_derived()
    search = SearchStore(conn)
    facets, sampled = search.facet_counts(SearchFilters(q="Encore"), limit=5, pinned={"tags": [11]})
    assert sampled is False
    assert [row.name for row in facets["tags"]][:2] == ["60fps", "4K"]
    assert facets["authors"][0].name == "Kuro"
    conn.close()


def test_mega_entity_rename_defers_fts_rebuild_to_refresh_derived(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import search_iwara.storage.crawl_store as cs_mod

    monkeypatch.setattr(cs_mod, "INLINE_REINDEX_CAP", 1)
    store = CrawlStore.open(tmp_path / "mega.sqlite3")
    with store.transaction():
        for sid in (10, 11, 12):
            store.apply_movie_detail(make_detail(sid, title=f"Work {sid}", tags=[(99, "OldMegaTag")]))
    with store.transaction():
        store.apply_movie_detail(make_detail(13, title="Work 13", tags=[(99, "NewMegaTag")]))
    dirty = store.conn.execute("SELECT value FROM app_meta WHERE key = 'fts_dirty'").fetchone()
    assert dirty is not None
    assert dirty[0] == "1"
    store.refresh_derived(full=False)
    assert store.conn.execute("SELECT value FROM app_meta WHERE key = 'fts_dirty'").fetchone() is None
    assert (
        SearchStore(store.conn)
        .search(SearchFilters(q="NewMegaTag"), page=1, page_size=36, max_results=10_000)
        .total
        == 4
    )
    store.close()


def test_mixed_cjk_ascii_2char_queries_disjunctive_facets_and_inode_pool(tmp_path: Path) -> None:
    from search_iwara.storage.connection import ReadOnlyPool, StorageError

    db_file = tmp_path / "mixed.sqlite3"
    store = CrawlStore.open(db_file)
    seed(
        store,
        (
            make_detail(10, title="M字開脚 第1話 ドMな彼女", author=(1, "Alpha"), tags=[(1, "I字バランス")]),
            make_detail(11, title="Pure Dance Stage", author=(2, "Beta"), tags=[(2, "60fps")]),
        ),
    )
    # Mark unknown 404 stub 888 and metadata-bearing 11 as missing, then suppress & unsuppress
    store.mark_movie_missing(888, "https://oreno3d.com/movies/888")
    store.mark_movie_missing(11, "https://oreno3d.com/movies/11")
    store.suppress_movies([888, 11], reason="audit")
    assert store.unsuppress_movies([888, 11]) == 2
    assert store.conn.execute("SELECT 1 FROM movies WHERE source_site_id = 888").fetchone() is None
    assert (
        store.conn.execute("SELECT status FROM movies WHERE source_site_id = 11").fetchone()[0] == "missing"
    )

    # Restore 11 as active so both authors exist
    store.apply_movie_detail(
        make_detail(11, title="Pure Dance Stage", author=(2, "Beta"), tags=[(2, "60fps")])
    )
    store.refresh_derived(full=True)

    search = SearchStore(store.conn)
    for token in ("M字", "I字", "ドM", "Mな", "第1", "1話"):
        assert ids(search, q=token) == [10], token

    # Disjunctive ANY facet on author_any=[1] keeps sibling Author 2 ("Beta") selectable
    facets, _ = search.facet_counts(SearchFilters(author_any=[1]), limit=5, pinned={"authors": [1]})
    assert {r.name for r in facets["authors"]} == {"Alpha", "Beta"}
    store.close()

    # ReadOnlyPool detects atomic file replacement and unlink
    pool = ReadOnlyPool(db_file)
    try:
        assert pool.get().execute("SELECT COUNT(*) FROM movies").fetchone()[0] == 2
        replacement = tmp_path / "replacement.sqlite3"
        other = CrawlStore.open(replacement)
        seed(other, (make_detail(99, title="Replaced DB"),))
        other.close()
        for suffix in ("-wal", "-shm"):
            wal = db_file.with_name(db_file.name + suffix)
            wal.unlink(missing_ok=True)
        replacement.replace(db_file)
        assert pool.get().execute("SELECT source_site_id FROM movies").fetchone()[0] == 99
        db_file.unlink()
        with pytest.raises(StorageError):
            pool.get()
    finally:
        pool.close()


def test_row_to_ranking_maps_entity_stats_and_facet_overrides() -> None:
    from search_iwara.models import RankingRow
    from search_iwara.storage.mappers import row_to_ranking

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        stats_row = conn.execute(
            """
            SELECT 'tags' AS kind, '42' AS source_id, 123 AS name, '7' AS movie_count,
                   '1000' AS total_views, '25' AS total_favorites, '2250' AS popularity, 12 AS hot
            """
        ).fetchone()
        mapped_stats = row_to_ranking(stats_row)
        assert mapped_stats == RankingRow(
            kind="tags",
            source_id=42,
            name="123",
            movie_count=7,
            total_views=1000,
            total_favorites=25,
            popularity=2250,
            hot=12.0,
        )
        assert isinstance(mapped_stats.source_id, int)
        assert isinstance(mapped_stats.name, str)
        assert isinstance(mapped_stats.movie_count, int)
        assert isinstance(mapped_stats.hot, float)

        facet_row = conn.execute(
            """
            SELECT 99 AS source_id, 'Kuro' AS name,
                   0 AS total_views, 0 AS total_favorites, 0 AS popularity, 0.0 AS hot
            """
        ).fetchone()
        mapped_facet = row_to_ranking(facet_row, kind="authors", movie_count=3)
        assert mapped_facet == RankingRow(
            kind="authors",
            source_id=99,
            name="Kuro",
            movie_count=3,
            total_views=0,
            total_favorites=0,
            popularity=0,
            hot=0.0,
        )
        assert isinstance(mapped_facet.hot, float)
    finally:
        conn.close()


def test_facets_and_rankings_shared_mapper_defaults_and_pagination(store: CrawlStore) -> None:
    seed(
        store,
        (
            make_detail(
                201,
                title="Starlight Stage",
                author=(10, "Author Alpha"),
                tags=[(1, "4K"), (2, "Dance")],
                origins=[(30, "Origin One")],
                characters=[(40, "Char One")],
                views=500,
                favorites=10,
            ),
            make_detail(
                202,
                title="Starlight Encore",
                author=(10, "Author Alpha"),
                tags=[(1, "4K"), (3, "60fps")],
                origins=[(30, "Origin One")],
                characters=[(41, "Char Two")],
                views=200,
                favorites=4,
            ),
            make_detail(
                203,
                title="Starlight Solo",
                author=(20, "Author Beta"),
                tags=[(2, "Dance")],
                origins=[(31, "Origin Two")],
                characters=[(40, "Char One")],
                views=1000,
                favorites=20,
            ),
            make_detail(
                204,
                title="Quiet Waltz",
                author=(30, "Author Gamma"),
                tags=[(4, "Ambient")],
                origins=[(32, "Origin Three")],
                characters=[(42, "Char Three")],
                views=50,
                favorites=1,
            ),
        ),
    )

    search = SearchStore(store.conn)
    rankings = RankingStore(store.conn)

    # Pinned facets (deduplicated from top candidates + zero-count pinned item) & author/non-author facets
    facets, sampled = search.facet_counts(
        SearchFilters(q="Starlight"),
        limit=5,
        pinned={"authors": [20, 30], "tags": [3, 4]},
    )
    assert sampled is False
    assert [(r.source_id, r.name, r.movie_count) for r in facets["authors"]] == [
        (20, "Author Beta", 1),
        (30, "Author Gamma", 0),
        (10, "Author Alpha", 2),
    ]
    assert [(r.source_id, r.name, r.movie_count) for r in facets["tags"]] == [
        (3, "60fps", 1),
        (4, "Ambient", 0),
        (2, "Dance", 2),
        (1, "4K", 2),
    ]
    assert facets["tags"][3].total_views == 700
    assert facets["tags"][3].total_favorites == 14
    assert facets["tags"][3].popularity == 700 + 14 * 50

    # Missing entity_stats rows fall back to COALESCE defaults (0 ints and 0.0 float) across all facet paths
    store.conn.execute("DELETE FROM entity_stats")
    facets_missing, _ = search.facet_counts(
        SearchFilters(q="Starlight"),
        limit=5,
        pinned={"authors": [30], "tags": [4]},
    )
    for kind in ("authors", "tags", "origins", "characters"):
        assert facets_missing[kind]
        for row in facets_missing[kind]:
            assert row.kind == kind
            assert row.total_views == 0
            assert row.total_favorites == 0
            assert row.popularity == 0
            assert row.hot == 0.0
            assert isinstance(row.hot, float)

    # RankingStore.top pagination & sorting via shared mapper
    store.refresh_derived(full=True)
    all_authors = rankings.top("authors", limit=10, sort="popularity")
    assert [r.source_id for r in all_authors] == [20, 10, 30]
    page1 = rankings.top("authors", limit=2, offset=0, sort="popularity")
    page2 = rankings.top("authors", limit=2, offset=2, sort="popularity")
    assert page1 == all_authors[:2]
    assert page2 == all_authors[2:]
    assert rankings.top("authors", limit=10, sort="movies")[0].source_id == 10


@pytest.mark.parametrize("readonly", [True, False])
def test_connect_closes_handle_on_pragma_failure(tmp_path: Path, readonly: bool) -> None:
    from unittest.mock import patch

    db = tmp_path / "invalid.sqlite3"
    db.write_bytes(b"not a sqlite database")
    opened = sqlite3.connect(db)
    try:
        with patch("sqlite3.connect", return_value=opened), pytest.raises(sqlite3.DatabaseError):
            connect(db, readonly=readonly)
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            opened.execute("SELECT 1")
    finally:
        opened.close()


def test_range_index_facet_sampling_equivalence_fallback_and_tiebreak(
    store: CrawlStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    import search_iwara.storage.search_store as search_store_mod

    details = []
    # 12 active movies with varying favorites/views and ties in author counts across the sampled window.
    for idx in range(1, 13):
        author_id = ((idx - 1) % 4) + 1  # authors 1..4 each have 3 movies
        details.append(
            make_detail(
                idx,
                title=f"Range Movie {idx}",
                author=(author_id, f"Author {author_id}"),
                tags=[(1, "Common"), (10 + (idx % 3), f"Tag {idx % 3}")],
                origins=[(20 + (idx % 2), f"Origin {idx % 2}")],
                characters=[(30 + (idx % 3), f"Char {idx % 3}")],
                published_at=f"2026-01-{idx:02d} 12:00",
                views=idx * 100,
                favorites=idx * 25,
            )
        )
    # Include a movie with no author and high counts, plus a missing movie that must be excluded.
    details.append(
        make_detail(
            13,
            title="No Author Movie",
            author=None,
            tags=[(1, "Common")],
            published_at="2026-01-13 12:00",
            views=5000,
            favorites=500,
        )
    )
    details.append(
        make_detail(
            14,
            title="Missing High Movie",
            author=(9, "Ghost Author"),
            tags=[(99, "Ghost Tag")],
            published_at="2026-01-14 12:00",
            views=9000,
            favorites=900,
        )
    )
    seed(store, tuple(details))
    store.mark_movie_missing(14, "https://oreno3d.com/movies/14")
    store.refresh_derived(full=True)

    search = SearchStore(store.conn)

    # Non-eligible filter shapes stay on the baseline path.
    for ineligible in (
        SearchFilters(min_favorites=100, sort="hot_desc"),
        SearchFilters(min_favorites=100, q="Range"),
        SearchFilters(min_favorites=100, published_from="2026-01-01"),
        SearchFilters(min_favorites=100, max_favorites=500),
        SearchFilters(min_favorites=100, tag_all=[1]),
        SearchFilters(min_favorites=0),
        SearchFilters(min_favorites=100, min_views=500),
    ):
        assert search._single_numeric_range_index(ineligible) is None

    # Compare range-index path against baseline full scan across sorts, thresholds, and sample caps.
    cases = [
        SearchFilters(min_favorites=100, sort="published_desc"),
        SearchFilters(min_favorites=100, sort="published_asc"),
        SearchFilters(min_views=500, sort="published_desc"),
        SearchFilters(min_views=500, sort="published_asc"),
        SearchFilters(min_favorites=999_999, sort="published_desc"),  # zero matches short-circuit
    ]
    for flt in cases:
        assert search._single_numeric_range_index(flt) is not None
        for cap in (4, 20):
            fast_sample = search._sample_facet_matches(flt, sample_cap=cap)
            fast_facets = search.facet_counts(flt, limit=5, sample_cap=cap)

            with monkeypatch.context() as mp:
                mp.setattr(SearchStore, "_single_numeric_range_index", staticmethod(lambda _f: None))
                base_sample = search._sample_facet_matches(flt, sample_cap=cap)
                base_facets = search.facet_counts(flt, limit=5, sample_cap=cap)

            assert fast_sample[0] == base_sample[0]
            # Exact Counter key insertion order preserves tie-breaking in most_common().
            assert list(fast_sample[1].items()) == list(base_sample[1].items())
            assert fast_sample[2] == base_sample[2]
            assert fast_facets == base_facets

    # Fallback when probe count reaches RANGE_INDEX_SAMPLE_CAP.
    flt = SearchFilters(min_favorites=100, sort="published_desc")
    with monkeypatch.context() as mp:
        mp.setattr(search_store_mod, "RANGE_INDEX_SAMPLE_CAP", 5)
        range_spec = search._single_numeric_range_index(flt)
        assert range_spec is not None
        index_name, column, threshold = range_spec
        assert (
            search._sample_facet_matches_range_index(
                flt, sample_cap=4, index_name=index_name, column=column, threshold=threshold
            )
            is None
        )
        fallback_facets = search.facet_counts(flt, limit=5, sample_cap=4)
    assert fallback_facets == search.facet_counts(flt, limit=5, sample_cap=4)
