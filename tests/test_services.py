from __future__ import annotations

import asyncio
import itertools
import sqlite3
from pathlib import Path
from unittest.mock import Mock

import pytest

from search_iwara.crawler import (
    RemoteNotFoundError,
    RemoteUnavailableError,
    RetriesExhaustedError,
    RobotsUnavailableError,
)
from search_iwara.models import CrawlerStats, ListingPage, MovieDetail, MovieListItem, SearchFilters
from search_iwara.parsers import ParserDriftError
from search_iwara.services import (
    SyncAbortedError,
    SyncLockedError,
    SyncOptions,
    SyncService,
    SyncSummary,
    sync_lock,
)
from search_iwara.storage import CrawlStore, SearchStore
from tests.factories import make_detail

PAGE_SIZE = 3


def listing_item(source_id: int, views: int = 1) -> MovieListItem:
    return MovieListItem(
        source_id, f"https://oreno3d.com/movies/{source_id}", f"movie {source_id}", "Creator", None, views, 0
    )


class FakeClient:
    """Serves a newest-first catalogue of ``ids`` split into pages; failures are scriptable."""

    def __init__(
        self,
        ids: list[int],
        *,
        failing_pages: set[int] | None = None,
        failing_details: dict[int, Exception] | None = None,
        views: int = 1,
    ) -> None:
        self.ids = ids
        self.failing_pages = failing_pages or set()
        self.failing_details = failing_details or {}
        self.views = views
        self.page_calls: list[int] = []
        self.detail_calls: list[int] = []
        self.stats = CrawlerStats(requests=7, retries=2, throttled=1)

    @property
    def last_page(self) -> int:
        return max(1, -(-len(self.ids) // PAGE_SIZE))

    def listing_url(self, page: int) -> str:
        return f"https://oreno3d.com/?page={page}"

    def movie_url(self, source_site_id: int) -> str:
        return f"https://oreno3d.com/movies/{source_site_id}"

    async def fetch_listing_page(self, page: int) -> ListingPage:
        self.page_calls.append(page)
        await asyncio.sleep(0)
        if page in self.failing_pages:
            raise RetriesExhaustedError(self.listing_url(page), 3, "HTTP 503")
        chunk = self.ids[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]
        return ListingPage(page, self.last_page, [listing_item(i, self.views) for i in chunk])

    async def fetch_movie_detail(self, source_site_id: int) -> MovieDetail:
        self.detail_calls.append(source_site_id)
        await asyncio.sleep(0)
        if source_site_id in self.failing_details:
            raise self.failing_details[source_site_id]
        return make_detail(source_site_id, title=f"movie {source_site_id}", tags=[(1, "tag")])


OPTIONS = SyncOptions(detail_workers=2, list_prefetch_pages=2, commit_every=2)


def latest(store: CrawlStore, client: FakeClient, **kwargs: int) -> SyncSummary:
    return asyncio.run(SyncService(store, client, OPTIONS).sync_latest(**kwargs))


def full(store: CrawlStore, client: FakeClient, **kwargs: int) -> SyncSummary:
    return asyncio.run(SyncService(store, client, OPTIONS).sync_full(**kwargs))


def total_movies(store: CrawlStore) -> int:
    return SearchStore(store.conn).search(SearchFilters(), page=1, page_size=50, max_results=1000).total


def runs(store: CrawlStore) -> list[tuple[str, str]]:
    return [(row[0], row[1]) for row in store.conn.execute("SELECT mode, status FROM sync_runs ORDER BY id")]


def test_sync_latest_fetches_new_movies_and_stops_when_stable(store: CrawlStore):
    client = FakeClient(list(range(30, 0, -1)))
    summary = latest(store, client, stable_page_limit=2)
    assert summary.pages_checked == client.last_page  # everything was new, so it ran to the end
    assert summary.new_movies == 30
    assert summary.details_fetched == 30
    assert summary.clean
    assert runs(store) == [("latest", "success")]
    assert total_movies(store) == 30

    # Second run: counters changed on every page, but no *new* ids -> stop after 2 stable pages.
    rerun = FakeClient(list(range(30, 0, -1)), views=99)
    summary = latest(store, rerun, stable_page_limit=2)
    assert rerun.page_calls == [1, 2]
    assert summary.new_movies == 0
    assert summary.changed_movies == 6
    assert rerun.detail_calls == []  # details are only fetched for new/incomplete movies


def test_sync_latest_isolates_failures_and_records_them(store: CrawlStore):
    client = FakeClient(
        list(range(9, 0, -1)),
        failing_pages={2},
        failing_details={
            9: RemoteNotFoundError("gone"),
            8: RemoteUnavailableError("private"),
            7: RetriesExhaustedError("u", 3, "HTTP 503"),
        },
    )
    summary = latest(store, client, stable_page_limit=5)
    assert summary.failed_pages == 1
    assert summary.missing_movies == 2
    assert summary.failed_details == 1
    assert summary.details_fetched == 3  # page 3 still processed after page 2 failed
    assert runs(store) == [("latest", "partial")]
    errors = dict(store.conn.execute("SELECT entity_type || ':' || entity_id, error_type FROM crawl_errors"))
    assert errors == {"listing:2": "RetriesExhaustedError", "movie:7": "RetriesExhaustedError"}


def test_consecutive_listing_failures_stop_the_scan(store: CrawlStore):
    client = FakeClient(list(range(30, 0, -1)), failing_pages={1, 2, 3, 4})
    summary = latest(store, client, stable_page_limit=5)
    assert client.page_calls == [1, 2, 3]
    assert summary.failed_pages == 3


def test_empty_listing_page_is_parser_drift(store: CrawlStore):
    class Drifted(FakeClient):
        async def fetch_listing_page(self, page: int) -> ListingPage:
            return ListingPage(page, 50, [])

    with pytest.raises(SyncAbortedError, match="parser drift"):
        latest(store, Drifted([]))
    assert runs(store) == [("latest", "failed")]


def test_repeated_detail_drift_aborts_without_deadlock(store: CrawlStore):
    ids = list(range(60, 0, -1))
    client = FakeClient(ids, failing_details={i: ParserDriftError("layout") for i in ids})
    options = SyncOptions(detail_workers=2, list_prefetch_pages=2, commit_every=2, drift_abort_threshold=3)
    with pytest.raises(SyncAbortedError):
        asyncio.run(
            asyncio.wait_for(SyncService(store, client, options).sync_latest(stable_page_limit=50), 10)
        )
    assert len(client.detail_calls) < len(ids)  # stopped early
    assert runs(store) == [("latest", "failed")]


def test_failed_details_are_retried_later_with_a_cap(store: CrawlStore):
    flaky = FakeClient([3, 2, 1], failing_details={2: RetriesExhaustedError("u", 3, "timeout")})
    latest(store, flaky, stable_page_limit=1)
    store.conn.execute("UPDATE crawl_errors SET next_retry_at = '2000-01-01T00:00:00+00:00'")

    healed = FakeClient([3, 2, 1])
    summary = latest(store, healed, stable_page_limit=1)
    assert healed.detail_calls == [2]
    assert summary.details_fetched == 1
    assert store.conn.execute("SELECT COUNT(*) FROM crawl_errors").fetchone()[0] == 0


def test_sync_latest_refreshes_stale_recent_details(store: CrawlStore):
    latest(store, FakeClient([3, 2, 1]), stable_page_limit=1)
    store.conn.execute(
        "UPDATE movies SET published_at = strftime('%Y-%m-%d %H:%M', 'now'), "
        "detail_fetched_at = '2000-01-01T00:00:00+00:00' WHERE source_site_id = 2"
    )
    again = FakeClient([3, 2, 1])
    latest(store, again, stable_page_limit=1)
    assert again.detail_calls == [2]


def test_sync_full_resumes_with_overlap_and_restarts_when_done(store: CrawlStore):
    ids = list(range(30, 0, -1))  # 10 pages
    first = FakeClient(ids)
    summary = full(store, first, max_pages=4)
    assert summary.pages_checked == 4
    assert store.get_state_int("sync_full_last_completed_page") == 4

    resumed = FakeClient(ids)
    full(store, resumed)
    assert resumed.page_calls[0] == 4  # completed 4, overlap 1 -> restart at page 4
    assert store.get_state_int("sync_full_last_completed_page") == 10
    assert total_movies(store) == 30

    restart = FakeClient(ids)
    full(store, restart, max_pages=1)
    assert restart.page_calls == [1]  # finished catalogue -> next full run starts over


def test_sync_full_failed_page_freezes_checkpoint(store: CrawlStore):
    client = FakeClient(list(range(15, 0, -1)), failing_pages={3})
    summary = full(store, client)
    assert summary.failed_pages == 1
    assert store.get_state_int("sync_full_last_completed_page") == 2  # page 3 must be revisited


def test_sync_full_picks_up_backlog(store: CrawlStore):
    with store.transaction():
        store.upsert_movie_list_item(listing_item(999))  # listed earlier but never detailed
    client = FakeClient([3, 2, 1])
    full(store, client)
    assert 999 in client.detail_calls


def test_sync_lock_is_exclusive(tmp_path: Path):
    db = tmp_path / "x.sqlite3"
    with sync_lock(db), pytest.raises(SyncLockedError), sync_lock(db):
        pass
    with sync_lock(db):  # released
        pass


def test_options_follow_settings(settings):  # type: ignore[no-untyped-def]
    options = SyncOptions.from_settings(settings)
    assert options.detail_workers == settings.request_concurrency
    assert options.list_prefetch_pages == settings.list_prefetch_pages


# --- round-3 regressions ----------------------------------------------------------------------


def test_run_records_crawler_statistics(store: CrawlStore):
    latest(store, FakeClient([3, 2, 1]), stable_page_limit=1)
    row = store.conn.execute("SELECT requests, retries, throttled, status_codes FROM sync_runs").fetchone()
    assert tuple(row) == (7, 2, 1, "{}")


def test_orphaned_running_rows_are_closed(store: CrawlStore):
    orphan = store.start_run("full")  # simulate a process killed with SIGKILL
    latest(store, FakeClient([1]), stable_page_limit=1)
    row = store.conn.execute("SELECT status, error FROM sync_runs WHERE id = ?", (orphan,)).fetchone()
    assert row["status"] == "failed"
    assert "abandoned" in row["error"]


def test_cancellation_flushes_and_closes_the_run(store: CrawlStore):
    """SIGTERM cancels the main task: pending writes are flushed and the run is marked failed."""

    class Slow(FakeClient):
        async def fetch_movie_detail(self, source_site_id: int) -> MovieDetail:
            if len(self.detail_calls) >= 3:
                await asyncio.sleep(3600)
            return await super().fetch_movie_detail(source_site_id)

    async def scenario() -> None:
        service = SyncService(
            store, Slow(list(range(30, 0, -1))), SyncOptions(detail_workers=1, commit_every=50)
        )
        task = asyncio.create_task(service.sync_latest(stable_page_limit=50))
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    row = store.conn.execute("SELECT status, error, details_fetched FROM sync_runs").fetchone()
    assert row["status"] == "failed"
    assert "terminated" in row["error"]
    assert row["details_fetched"] == 3  # buffered below commit_every, flushed on cancel
    assert (
        store.conn.execute("SELECT COUNT(*) FROM movies WHERE detail_fetched_at IS NOT NULL").fetchone()[0]
        == 3
    )


def test_unreachable_robots_aborts_the_run(store: CrawlStore):
    class NoRobots(FakeClient):
        async def fetch_listing_page(self, page: int) -> ListingPage:
            raise RobotsUnavailableError("robots.txt unreachable")

    with pytest.raises(RobotsUnavailableError):
        latest(store, NoRobots([]))
    assert runs(store) == [("latest", "failed")]


def test_quiet_run_only_refreshes_recent_hot_scores(store: CrawlStore):
    latest(store, FakeClient([2, 1]), stable_page_limit=1)
    before = store.conn.execute("SELECT COUNT(*) FROM entity_stats").fetchone()[0]
    store.refresh_derived(full=False)
    assert store.conn.execute("SELECT COUNT(*) FROM entity_stats").fetchone()[0] == before
    assert store.conn.execute("SELECT value FROM app_meta WHERE key = 'derived_refreshed_at'").fetchone()


def publish_ordered(count: int, seed: int = 7) -> list[int]:
    """Ids in listing order like the real site: by publish time, so ids are *not* monotonic
    (tests/fixtures/listing_page.html has 10 increases among 36 ids)."""

    import random

    ids = list(range(1000 + count, 1000, -1))
    rng = random.Random(seed)
    for start in range(0, count, 4):  # local reordering, as with uploads published out of order
        chunk = ids[start : start + 4]
        rng.shuffle(chunk)
        ids[start : start + 4] = chunk
    return ids


def detailed_ids(store: CrawlStore) -> set[int]:
    rows = store.conn.execute("SELECT source_site_id FROM movies WHERE detail_fetched_at IS NOT NULL")
    return {row[0] for row in rows}


def test_fixture_listing_is_not_id_ordered():
    from search_iwara.parsers import parse_listing_page
    from tests.test_parsers import BASE, FIXTURES

    page = parse_listing_page(
        (FIXTURES / "listing_page.html").read_text(encoding="utf-8"), page=1, base_url=BASE
    )
    ids = [item.source_site_id for item in page.items]
    assert any(a < b for a, b in itertools.pairwise(ids))  # why resume cannot compare ids


def test_full_resume_backtracks_when_upstream_deletions_shift_pages(store: CrawlStore):
    ids = publish_ordered(60)  # 20 pages of 3, ids not monotonic
    full(store, FakeClient(ids), max_pages=5)  # listed the first 15
    # Upstream deletes 8 already-listed movies: every later movie moves ~3 pages towards page 1.
    deleted = set(ids[2:10])
    resumed = FakeClient([i for i in ids if i not in deleted])
    full(store, resumed)
    assert resumed.page_calls[0] == 5  # completed 5, overlap 1 ...
    assert min(resumed.page_calls) < 5  # ... then walked back to where it overlaps again
    assert set(ids) - deleted <= detailed_ids(store)  # nothing was skipped


def test_full_resume_does_not_backtrack_after_insertions(store: CrawlStore):
    ids = publish_ordered(60)
    full(store, FakeClient(ids), max_pages=5)
    newer = list(range(5000, 5006))  # six new uploads push everything two pages further
    resumed = FakeClient(newer + ids)
    full(store, resumed)
    assert min(resumed.page_calls) == 5  # no walk back: the resume page holds seen movies
    assert set(ids) <= detailed_ids(store)


# --- failed listing page replay in sync latest ------------------------------------------------


def _open_store(db_path: Path) -> CrawlStore:
    from search_iwara.storage import connect, migrate

    conn = connect(db_path)
    migrate(conn)
    return CrawlStore(conn)


class RichFakeClient(FakeClient):
    """FakeClient with unique titles (trigram + short CJK tokens) and per-movie entities."""

    @staticmethod
    def _title(source_site_id: int) -> str:
        cjk_tokens = ["月", "星", "花", "風", "雪", "桜", "海", "空"]
        short_tok = cjk_tokens[source_site_id % len(cjk_tokens)]
        return f"archive_m{source_site_id:02d} {short_tok}{source_site_id % 10}"

    async def fetch_listing_page(self, page: int) -> ListingPage:
        self.page_calls.append(page)
        await asyncio.sleep(0)
        if page in self.failing_pages:
            raise RetriesExhaustedError(self.listing_url(page), 3, "HTTP 503")
        chunk = self.ids[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]
        items = [
            MovieListItem(
                mid,
                self.movie_url(mid),
                self._title(mid),
                f"Author{mid % 4}",
                None,
                100 + mid * 10,
                10 + mid,
            )
            for mid in chunk
        ]
        return ListingPage(page, self.last_page, items)

    async def fetch_movie_detail(self, source_site_id: int) -> MovieDetail:
        self.detail_calls.append(source_site_id)
        await asyncio.sleep(0)
        if source_site_id in self.failing_details:
            raise self.failing_details[source_site_id]
        return make_detail(
            source_site_id,
            title=self._title(source_site_id),
            author=(100 + (source_site_id % 4), f"Author{source_site_id % 4}"),
            tags=[(10 + (source_site_id % 5), f"tag{source_site_id % 5}")],
            origins=[(20 + (source_site_id % 3), f"Origin{source_site_id % 3}")],
            characters=[(30 + (source_site_id % 3), f"Char{source_site_id % 3}")],
            views=100 + source_site_id * 10,
            favorites=10 + source_site_id,
            published_at=f"2026-06-{1 + (source_site_id % 28):02d} 12:00",
        )


def test_sync_latest_replays_due_failed_listing_page_and_matches_sync_full(tmp_path: Path):
    from search_iwara.cli import LogProgress
    from search_iwara.storage.search_index import verify_indexes

    ids = list(range(24, 0, -1))  # 8 pages of 3; page 4 holds IDs [15, 14, 13]
    baseline = _open_store(tmp_path / "baseline.sqlite3")
    latest_store = _open_store(tmp_path / "latest.sqlite3")
    try:
        full_summary = full(baseline, RichFakeClient(ids))
        assert full_summary.clean
        assert total_movies(baseline) == 24

        # Run 1: page 4 returns HTTP 503 -> 21 of 24 recovered, listing:4 recorded in crawl_errors.
        run1 = latest(latest_store, RichFakeClient(ids, failing_pages={4}), stable_page_limit=3)
        assert run1.failed_pages == 1
        assert runs(latest_store) == [("latest", "partial")]
        assert total_movies(latest_store) == 21
        assert [
            tuple(row)
            for row in latest_store.conn.execute(
                "SELECT entity_id, attempts FROM crawl_errors WHERE entity_type = 'listing' AND operation = 'list'"
            ).fetchall()
        ] == [("4", 1)]

        # Backoff gating: before next_retry_at is due, page 4 is not replayed.
        not_due_client = RichFakeClient(ids)
        run_not_due = latest(latest_store, not_due_client, stable_page_limit=3)
        assert not_due_client.page_calls == [1, 2, 3]
        assert run_not_due.clean
        assert total_movies(latest_store) == 21

        # Expire backoff -> Run 2 replays page 4 (+ forward overlap page 5) and heals the catalog.
        latest_store.conn.execute(
            "UPDATE crawl_errors SET next_retry_at = '2000-01-01T00:00:00+00:00' "
            "WHERE entity_type = 'listing' AND operation = 'list'"
        )
        healed_client = RichFakeClient(ids)
        run2 = asyncio.run(
            SyncService(latest_store, healed_client, OPTIONS).sync_latest(
                stable_page_limit=3, progress=LogProgress()
            )
        )
        assert run2.clean
        assert run2.new_movies == 3
        assert run2.details_fetched == 3
        assert healed_client.page_calls == [1, 2, 3, 4, 5]
        assert (
            latest_store.conn.execute(
                "SELECT COUNT(*) FROM crawl_errors WHERE entity_type = 'listing' AND operation = 'list'"
            ).fetchone()[0]
            == 0
        )

        # Match baseline across active IDs, archival metadata, entity_stats, app_meta, and FTS5.
        def snapshot(s: CrawlStore) -> dict[str, object]:
            movies = [
                tuple(row)
                for row in s.conn.execute(
                    """
                    SELECT m.source_site_id, m.title, m.status, m.published_at, m.view_count,
                           m.favorite_count, a.source_site_id, m.detail_fetched_at IS NOT NULL
                    FROM movies m
                    LEFT JOIN authors a ON a.id = m.author_id
                    ORDER BY m.source_site_id
                    """
                )
            ]
            stats = [
                tuple(row)
                for row in s.conn.execute(
                    """
                    SELECT kind, source_id, name, movie_count, total_views, total_favorites, popularity
                    FROM entity_stats ORDER BY kind, source_id
                    """
                )
            ]
            active_meta = s.conn.execute("SELECT value FROM app_meta WHERE key = 'active_movies'").fetchone()[
                0
            ]
            return {"movies": movies, "entity_stats": stats, "active_movies": active_meta}

        assert snapshot(latest_store) == snapshot(baseline)
        assert snapshot(latest_store)["active_movies"] == "24"

        # FTS5 trigram (>= 3 chars) and short-token (1-2 CJK chars) recall for page-4 items.
        search_latest = SearchStore(latest_store.conn)
        search_base = SearchStore(baseline.conn)
        for mid in (15, 14, 13):
            trigram_q = f"archive_m{mid:02d}"
            got = [
                m.source_site_id
                for m in search_latest.search(
                    SearchFilters(q=trigram_q), page=1, page_size=50, max_results=1000
                ).items
            ]
            exp = [
                m.source_site_id
                for m in search_base.search(
                    SearchFilters(q=trigram_q), page=1, page_size=50, max_results=1000
                ).items
            ]
            assert got == exp == [mid]
        short_got = sorted(
            m.source_site_id
            for m in search_latest.search(
                SearchFilters(q="空5"), page=1, page_size=50, max_results=1000
            ).items
        )
        short_exp = sorted(
            m.source_site_id
            for m in search_base.search(SearchFilters(q="空5"), page=1, page_size=50, max_results=1000).items
        )
        assert 15 in short_got
        assert short_got == short_exp

        # Run 3: idempotent re-run produces zero duplicates and passes verify_indexes.
        idempotent_client = RichFakeClient(ids)
        run3 = latest(latest_store, idempotent_client, stable_page_limit=3)
        assert idempotent_client.page_calls == [1, 2, 3]
        assert run3.new_movies == 0
        assert run3.details_fetched == 0
        assert latest_store.conn.execute("SELECT COUNT(*) FROM movies").fetchone()[0] == 24
        for table, col in (
            ("movie_tags", "tag_id"),
            ("movie_origins", "origin_id"),
            ("movie_characters", "character_id"),
        ):
            total_rows = latest_store.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            distinct_rows = latest_store.conn.execute(
                f"SELECT COUNT(*) FROM (SELECT DISTINCT movie_id, {col} FROM {table})"
            ).fetchone()[0]
            assert total_rows == distinct_rows
        verify_indexes(latest_store.conn)
    finally:
        baseline.conn.close()
        latest_store.conn.close()


def test_sync_latest_replay_forward_overlap_recovers_shifted_movies(store: CrawlStore):
    ids = list(range(24, 0, -1))  # 8 pages; page 4 = [15, 14, 13]
    latest(store, FakeClient(ids, failing_pages={4}), stable_page_limit=3)
    assert {15, 14, 13}.isdisjoint(detailed_ids(store))

    # Two new uploads arrive before listing:4 is due; an intermediate run ingests them on page 1.
    shifted_ids = [101, 100, *ids]  # page 4 = [17, 16, 15], page 5 = [14, 13, 12]
    latest(store, FakeClient(shifted_ids), stable_page_limit=2)
    assert {15, 14, 13}.isdisjoint(detailed_ids(store))

    # Once listing:4 is due, replaying page 4 + symmetric overlap pages 3 and 5 recovers all shifted movies.
    store.conn.execute("UPDATE crawl_errors SET next_retry_at = '2000-01-01T00:00:00+00:00'")
    client = FakeClient(shifted_ids)
    summary = latest(store, client, stable_page_limit=2)
    assert client.page_calls == [1, 2, 4, 3, 5]
    assert summary.clean
    assert {15, 14, 13} <= detailed_ids(store)
    assert total_movies(store) == 26


@pytest.mark.parametrize("cap", [None, 4])
def test_main_scan_repair_at_stability_boundary_keeps_forward_overlap(
    store: CrawlStore, cap: int | None
) -> None:
    initial = list(range(24, 0, -1))
    latest(store, FakeClient(initial, failing_pages={4}), stable_page_limit=3)
    store.conn.execute("UPDATE crawl_errors SET next_retry_at = NULL")
    # Exactly one page of uploads moves every missing movie to page 5. Page 4
    # is now the third stable page, so the normal scan stops after repairing it.
    shifted = [103, 102, 101, *initial]
    client = FakeClient(shifted)
    summary = asyncio.run(SyncService(store, client, OPTIONS).sync_latest(stable_page_limit=3, max_pages=cap))
    assert summary.clean
    if cap is not None:
        assert client.page_calls == [1, 2, 3, 4]
        retry = FakeClient(shifted)
        latest(store, retry, stable_page_limit=3)
        assert retry.page_calls == [1, 2, 3, 5]
    else:
        assert client.page_calls == [1, 2, 3, 4, 5]
    assert detailed_ids(store) == set(shifted)
    settled = FakeClient(shifted)
    latest(store, settled, stable_page_limit=3)
    assert settled.page_calls == [1, 2, 3]


def test_overlap_write_failure_rolls_back_listing_repair(store: CrawlStore):
    ids = list(range(24, 0, -1))
    latest(store, FakeClient(ids, failing_pages={4}), stable_page_limit=2)
    store.conn.execute("UPDATE crawl_errors SET next_retry_at = NULL")
    store.conn.execute(
        """
        CREATE TEMP TRIGGER fail_overlap BEFORE INSERT ON crawl_state
        WHEN NEW.key = 'sync_latest_replay_overlap_pages'
        BEGIN SELECT RAISE(ABORT, 'checkpoint failed'); END
        """
    )
    with pytest.raises(sqlite3.IntegrityError, match="checkpoint failed"):
        latest(store, FakeClient(ids), stable_page_limit=2)
    assert store.failed_listing_pages() == {4}
    assert total_movies(store) == 21

    store.conn.execute("DROP TRIGGER fail_overlap")
    followup = FakeClient(ids)
    latest(store, followup, stable_page_limit=2)
    assert followup.page_calls == [1, 2, 4, 3, 5]
    assert detailed_ids(store) == set(ids)


@pytest.mark.parametrize("stable_limit", [2, 3])
def test_repair_and_overlap_survive_progress_callback_failure(store: CrawlStore, stable_limit: int):
    initial = list(range(24, 0, -1))
    latest(store, FakeClient(initial, failing_pages={4}), stable_page_limit=3)
    store.conn.execute("UPDATE crawl_errors SET next_retry_at = NULL")
    shifted = [103, 102, 101, *initial]
    progress = Mock()

    def interrupt(*, page: int, **kwargs: object) -> None:
        if page == 4:
            raise RuntimeError("interrupted display")

    progress.on_page_done.side_effect = interrupt
    service = SyncService(store, FakeClient(shifted), OPTIONS)
    with pytest.raises(RuntimeError, match="interrupted display"):
        asyncio.run(service.sync_latest(stable_page_limit=stable_limit, progress=progress))
    assert 4 not in store.failed_listing_pages()
    followup = FakeClient(shifted)
    latest(store, followup, stable_page_limit=2)
    assert followup.page_calls == [1, 2, 5]
    assert detailed_ids(store) == set(shifted)


def test_sync_latest_replay_respects_max_attempts_and_avoids_duplicate_visited_fetch(store: CrawlStore):
    ids = list(range(24, 0, -1))
    options = SyncOptions(detail_workers=2, list_prefetch_pages=2, commit_every=2, detail_max_attempts=2)

    # Fail page 4 twice to reach detail_max_attempts=2.
    asyncio.run(
        SyncService(store, FakeClient(ids, failing_pages={4}), options).sync_latest(stable_page_limit=3)
    )
    store.conn.execute("UPDATE crawl_errors SET next_retry_at = '2000-01-01T00:00:00+00:00'")
    asyncio.run(
        SyncService(store, FakeClient(ids, failing_pages={4}), options).sync_latest(stable_page_limit=3)
    )
    assert store.conn.execute("SELECT attempts FROM crawl_errors WHERE entity_id = '4'").fetchone()[0] == 2

    # At attempt cap, page 4 is skipped cleanly even when next_retry_at is in the past.
    store.conn.execute("UPDATE crawl_errors SET next_retry_at = '2000-01-01T00:00:00+00:00'")
    capped_client = FakeClient(ids)
    summary = asyncio.run(SyncService(store, capped_client, options).sync_latest(stable_page_limit=3))
    assert capped_client.page_calls == [1, 2, 3]
    assert summary.clean

    # If a due failed page (page 2) is already visited during the main scan, it is not fetched twice.
    with store.transaction():
        store.log_error(
            entity_type="listing",
            entity_id="2",
            operation="list",
            url="https://oreno3d.com/?page=2",
            error=RetriesExhaustedError("u", 3, "HTTP 503"),
        )
    store.conn.execute("UPDATE crawl_errors SET next_retry_at = '2000-01-01T00:00:00+00:00'")
    dedup_client = FakeClient(ids)
    summary = asyncio.run(SyncService(store, dedup_client, options).sync_latest(stable_page_limit=3))
    assert dedup_client.page_calls == [1, 2, 3]
    assert summary.clean
    assert (
        store.conn.execute(
            "SELECT COUNT(*) FROM crawl_errors WHERE entity_type = 'listing' AND entity_id = '2'"
        ).fetchone()[0]
        == 0
    )


def test_sync_latest_replay_respects_max_pages_and_consecutive_failures(store: CrawlStore):
    ids = list(range(30, 0, -1))  # 10 pages
    latest(store, FakeClient(ids, failing_pages={6}), stable_page_limit=2)
    store.conn.execute("UPDATE crawl_errors SET next_retry_at = '2000-01-01T00:00:00+00:00'")

    # max_pages=3 allows main scan [1, 2] + replay [6], stopping before overlap [7].
    capped = FakeClient(ids)
    summary = latest(store, capped, stable_page_limit=2, max_pages=3)
    assert capped.page_calls == [1, 2, 6]
    assert summary.pages_checked == 3

    # Consecutive failures during replay stop at MAX_CONSECUTIVE_PAGE_FAILURES (3).
    with store.transaction():
        for p in (5, 6, 7, 8):
            store.log_error(
                entity_type="listing",
                entity_id=str(p),
                operation="list",
                url=f"https://oreno3d.com/?page={p}",
                error=RetriesExhaustedError("u", 3, "HTTP 503"),
            )
    store.conn.execute("UPDATE crawl_errors SET next_retry_at = '2000-01-01T00:00:00+00:00'")
    failing = FakeClient(ids, failing_pages={5, 6, 7, 8})
    summary = latest(store, failing, stable_page_limit=2)
    assert failing.page_calls == [1, 2, 5, 6, 7]
    assert summary.failed_pages == 3


@pytest.mark.parametrize("during_fetch", [False, True])
def test_sync_latest_replay_aborts_on_parser_drift_and_robots_unavailable(
    store: CrawlStore, during_fetch: bool
):
    ids = list(range(24, 0, -1))
    latest(store, FakeClient(ids, failing_pages={5}), stable_page_limit=2)

    class ReplayDriftClient(FakeClient):
        async def fetch_listing_page(self, page: int) -> ListingPage:
            if page == 5:
                if during_fetch:
                    raise ParserDriftError("listing layout changed")
                return ListingPage(page, self.last_page, [])  # triggers ParserDriftError in _persist_listing
            return await super().fetch_listing_page(page)

    store.conn.execute("UPDATE crawl_errors SET next_retry_at = '2000-01-01T00:00:00+00:00'")
    with pytest.raises(SyncAbortedError, match="parser drift"):
        latest(store, ReplayDriftClient(ids), stable_page_limit=2)
    assert runs(store)[-1] == ("latest", "failed")

    failure = store.conn.execute(
        "SELECT attempts, error_type FROM crawl_errors WHERE entity_type = 'listing' AND entity_id = '5'"
    ).fetchone()
    assert tuple(failure) == (2, "ParserDriftError")
    # The immediate next run can reach its detail backlog instead of aborting on the same page.
    assert store.retryable_failed_listing_pages(max_attempts=OPTIONS.detail_max_attempts) == []
    assert latest(store, ReplayDriftClient(ids), stable_page_limit=2).clean

    class ReplayRobotsClient(FakeClient):
        async def fetch_listing_page(self, page: int) -> ListingPage:
            if page == 5:
                raise RobotsUnavailableError("robots.txt unreachable")
            return await super().fetch_listing_page(page)

    store.conn.execute("UPDATE crawl_errors SET next_retry_at = '2000-01-01T00:00:00+00:00'")
    with pytest.raises(RobotsUnavailableError):
        latest(store, ReplayRobotsClient(ids), stable_page_limit=2)
    assert runs(store)[-1] == ("latest", "failed")


def test_sync_latest_replay_neighbor_respects_backoff_attempt_cap_and_last_page(store: CrawlStore):
    ids = list(range(24, 0, -1))  # 8 pages of 3
    options = SyncOptions(detail_workers=2, list_prefetch_pages=2, commit_every=2, detail_max_attempts=2)

    # Seed catalog with pages 4 and 5 failing on initial scan.
    asyncio.run(
        SyncService(store, FakeClient(ids, failing_pages={4, 5}), options).sync_latest(stable_page_limit=2)
    )
    assert {15, 14, 13, 12, 11, 10}.isdisjoint(detailed_ids(store))

    # Case 1: Page 4 is due, but adjacent page 5 still has a future next_retry_at -> do NOT fetch page 5.
    store.conn.execute(
        "UPDATE crawl_errors SET next_retry_at = '2000-01-01T00:00:00+00:00' "
        "WHERE entity_type = 'listing' AND entity_id = '4'"
    )
    store.conn.execute(
        "UPDATE crawl_errors SET next_retry_at = '2099-01-01T00:00:00+00:00' "
        "WHERE entity_type = 'listing' AND entity_id = '5'"
    )
    backoff_client = FakeClient(ids)
    summary = asyncio.run(SyncService(store, backoff_client, options).sync_latest(stable_page_limit=2))
    assert summary.clean
    assert backoff_client.page_calls == [1, 2, 4, 3]
    assert {15, 14, 13} <= detailed_ids(store)
    assert {12, 11, 10}.isdisjoint(detailed_ids(store))
    assert (
        store.conn.execute(
            "SELECT attempts FROM crawl_errors WHERE entity_type = 'listing' AND entity_id = '5'"
        ).fetchone()[0]
        == 1
    )

    # Case 2: Page 4 is due again, and adjacent page 5 has exhausted detail_max_attempts -> do NOT fetch page 5.
    with store.transaction():
        store.log_error(
            entity_type="listing",
            entity_id="4",
            operation="list",
            url="https://oreno3d.com/?page=4",
            error=RetriesExhaustedError("u", 3, "HTTP 503"),
        )
        store.log_error(
            entity_type="listing",
            entity_id="5",
            operation="list",
            url="https://oreno3d.com/?page=5",
            error=RetriesExhaustedError("u", 3, "HTTP 503"),
        )
    store.conn.execute(
        "UPDATE crawl_errors SET next_retry_at = '2000-01-01T00:00:00+00:00' WHERE entity_type = 'listing'"
    )
    capped_client = FakeClient(ids)
    summary = asyncio.run(SyncService(store, capped_client, options).sync_latest(stable_page_limit=2))
    assert summary.clean
    assert capped_client.page_calls == [1, 2, 4, 3]
    assert {12, 11, 10}.isdisjoint(detailed_ids(store))

    # Case 3: Healthy neighbor page 5 remains eligible, while due page 10 (> known_last_page=8) clamps to 8.
    with store.transaction():
        store.clear_error(entity_type="listing", entity_id="5", operation="list")
        for page in ("4", "10"):
            store.log_error(
                entity_type="listing",
                entity_id=page,
                operation="list",
                url=f"https://oreno3d.com/?page={page}",
                error=RetriesExhaustedError("u", 3, "HTTP 503"),
            )
    store.conn.execute(
        "UPDATE crawl_errors SET next_retry_at = '2000-01-01T00:00:00+00:00' WHERE entity_type = 'listing'"
    )
    bounded_client = FakeClient(ids)
    summary = asyncio.run(SyncService(store, bounded_client, options).sync_latest(stable_page_limit=2))
    assert summary.clean
    assert bounded_client.page_calls == [1, 2, 4, 3, 5, 8, 7]
    assert store.failed_listing_pages() == set()
    assert {12, 11, 10} <= detailed_ids(store)


def test_sync_latest_interrupted_replay_recovers_pending_details_safely(store: CrawlStore):
    ids = list(range(24, 0, -1))  # 8 pages of 3; page 4 = [15, 14, 13], page 6 = [9, 8, 7]
    options = SyncOptions(detail_workers=1, list_prefetch_pages=2, commit_every=2, detail_max_attempts=2)

    # Initial scan fails page 4 and page 6.
    asyncio.run(
        SyncService(store, FakeClient(ids, failing_pages={4, 6}), options).sync_latest(stable_page_limit=2)
    )
    assert {15, 14, 13, 9, 8, 7}.isdisjoint(detailed_ids(store))

    # 1) Abort during replay: page 4 persists and clears listing:4, then page 5 triggers ParserDriftError
    # while detail workers are blocked so [15, 14, 13] remain with NULL detail_fetched_at and no movie error.
    store.conn.execute(
        "UPDATE crawl_errors SET next_retry_at = '2000-01-01T00:00:00+00:00' "
        "WHERE entity_type = 'listing' AND entity_id = '4'"
    )
    store.conn.execute(
        "UPDATE crawl_errors SET next_retry_at = '2099-01-01T00:00:00+00:00' "
        "WHERE entity_type = 'listing' AND entity_id = '6'"
    )

    class AbortAfterPage4Client(FakeClient):
        async def fetch_listing_page(self, page: int) -> ListingPage:
            if page == 5:
                return ListingPage(page, self.last_page, [])  # triggers ParserDriftError
            return await super().fetch_listing_page(page)

        async def fetch_movie_detail(self, source_site_id: int) -> MovieDetail:
            await asyncio.sleep(3600)
            return await super().fetch_movie_detail(source_site_id)

    with pytest.raises(SyncAbortedError, match="parser drift"):
        asyncio.run(SyncService(store, AbortAfterPage4Client(ids), options).sync_latest(stable_page_limit=2))
    assert runs(store)[-1] == ("latest", "failed")
    assert (
        store.conn.execute(
            "SELECT COUNT(*) FROM crawl_errors WHERE entity_type = 'listing' AND entity_id = '4'"
        ).fetchone()[0]
        == 0
    )
    assert {15, 14, 13}.isdisjoint(detailed_ids(store))
    assert (
        store.conn.execute("SELECT COUNT(*) FROM crawl_errors WHERE entity_type = 'movie'").fetchone()[0] == 0
    )

    # Seed guard movies that must NOT be bypassed by pending detail recovery:
    # 200 = in detail backoff, 201 = exhausted detail_max_attempts, 202 = suppressed.
    with store.transaction():
        for sid in (200, 201, 202):
            store.upsert_movie_list_item(listing_item(sid))
        store.log_error(
            entity_type="movie",
            entity_id="200",
            operation="detail",
            url="https://oreno3d.com/movies/200",
            error=RetriesExhaustedError("u", 3, "HTTP 503"),
        )
        for _ in range(2):
            store.log_error(
                entity_type="movie",
                entity_id="201",
                operation="detail",
                url="https://oreno3d.com/movies/201",
                error=RetriesExhaustedError("u", 3, "HTTP 503"),
            )
    store.conn.execute(
        "UPDATE crawl_errors SET next_retry_at = '2099-01-01T00:00:00+00:00' "
        "WHERE entity_type = 'movie' AND entity_id = '200'"
    )
    store.conn.execute(
        "UPDATE crawl_errors SET next_retry_at = '2000-01-01T00:00:00+00:00' "
        "WHERE entity_type = 'movie' AND entity_id = '201'"
    )
    store.suppress_movies([202])

    # Subsequent clean sync latest stops after [1, 2] without revisiting page 4, yet recovers [13, 14, 15]
    # and respects detail backoff (200), attempt cap (201), and suppression (202).
    recovery_client = FakeClient(ids)
    recovery_summary = asyncio.run(
        SyncService(store, recovery_client, options).sync_latest(stable_page_limit=2)
    )
    assert recovery_summary.clean
    assert recovery_client.page_calls == [1, 2]
    assert sorted(recovery_client.detail_calls) == [13, 14, 15]
    assert {15, 14, 13} <= detailed_ids(store)
    assert {200, 201, 202}.isdisjoint(recovery_client.detail_calls)

    # 2) Cancellation during replay: page 6 persists and clears listing:6, then run is cancelled before
    # detail workers complete; the next clean sync latest durably recovers [7, 8, 9].
    store.conn.execute(
        "UPDATE crawl_errors SET next_retry_at = '2000-01-01T00:00:00+00:00' "
        "WHERE entity_type = 'listing' AND entity_id = '6'"
    )

    async def cancel_during_replay() -> None:
        persisted = asyncio.Event()

        class CancelClient(FakeClient):
            async def fetch_movie_detail(self, source_site_id: int) -> MovieDetail:
                persisted.set()
                await asyncio.sleep(3600)
                return await super().fetch_movie_detail(source_site_id)

        service = SyncService(store, CancelClient(ids), options)
        task = asyncio.create_task(service.sync_latest(stable_page_limit=2))
        await asyncio.wait_for(persisted.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel_during_replay())
    assert runs(store)[-1] == ("latest", "failed")
    assert {9, 8, 7}.isdisjoint(detailed_ids(store))

    post_cancel_client = FakeClient(ids)
    post_cancel_summary = asyncio.run(
        SyncService(store, post_cancel_client, options).sync_latest(stable_page_limit=2)
    )
    assert post_cancel_summary.clean
    assert post_cancel_client.page_calls == [1, 2]
    assert sorted(post_cancel_client.detail_calls) == [7, 8, 9]
    assert {9, 8, 7} <= detailed_ids(store)


def test_replay_defers_failed_details_to_the_retry_queue(store: CrawlStore):
    ids = list(range(24, 0, -1))
    client = FakeClient(
        ids,
        failing_pages={4},
        failing_details={i: RetriesExhaustedError("u", 3, "timeout") for i in (12, 11, 10)},
    )
    latest(store, client, stable_page_limit=2)

    # Page 4 is due. On its overlap page, 12 is backed off, 11 capped and 10 due.
    store.conn.execute("UPDATE crawl_errors SET next_retry_at = '2000-01-01T00:00:00+00:00'")
    store.conn.execute(
        "UPDATE crawl_errors SET next_retry_at = '2099-01-01T00:00:00+00:00' WHERE entity_id = '12'"
    )
    store.conn.execute(
        "UPDATE crawl_errors SET attempts = ? WHERE entity_id = '11'", (OPTIONS.detail_max_attempts,)
    )
    healed = FakeClient(ids)
    summary = latest(store, healed, stable_page_limit=2)
    assert summary.clean
    assert healed.page_calls == [1, 2, 4, 3, 5]
    assert sorted(healed.detail_calls) == [10, 13, 14, 15]
    assert {row[0] for row in store.conn.execute("SELECT entity_id FROM crawl_errors")} == {"11", "12"}


def test_sync_latest_replay_persists_deferred_overlap_when_max_pages_exhausted(store: CrawlStore):
    # 1. Page 4 ([15, 14, 13]) fails during initial sync latest.
    initial_ids = list(range(24, 0, -1))
    latest(store, FakeClient(initial_ids, failing_pages={4}), stable_page_limit=2)
    assert {15, 14, 13}.isdisjoint(detailed_ids(store))

    # 2. Two uploads shift missing IDs 14 and 13 onto page 5; an intermediate run ingests the uploads
    # while page 4 is still in backoff.
    shifted_ids = [101, 100, *initial_ids]
    store.conn.execute(
        "UPDATE crawl_errors SET next_retry_at = '2099-01-01T00:00:00+00:00' WHERE entity_type = 'listing'"
    )
    latest(store, FakeClient(shifted_ids), stable_page_limit=2)
    assert {101, 100} <= detailed_ids(store)
    assert {15, 14, 13}.isdisjoint(detailed_ids(store))

    # 3. With stable_page_limit=2 and max_pages=3, the capped run fetches [1, 2, 4], clears listing:4,
    # and persists deferred overlap page 5 instead of discarding it.
    store.conn.execute(
        "UPDATE crawl_errors SET next_retry_at = '2000-01-01T00:00:00+00:00' WHERE entity_type = 'listing'"
    )
    capped_client = FakeClient(shifted_ids)
    capped_summary = latest(store, capped_client, stable_page_limit=2, max_pages=3)
    assert capped_summary.clean
    assert capped_client.page_calls == [1, 2, 4]
    assert 15 in detailed_ids(store)
    assert {14, 13}.isdisjoint(detailed_ids(store))
    assert (
        store.conn.execute(
            "SELECT COUNT(*) FROM crawl_errors WHERE entity_type = 'listing' AND entity_id = '4'"
        ).fetchone()[0]
        == 0
    )

    # 4. Another capped run that cannot spare a replay page keeps deferred overlap page 5 persisted.
    tight_client = FakeClient(shifted_ids)
    tight_summary = latest(store, tight_client, stable_page_limit=2, max_pages=2)
    assert tight_summary.clean
    assert tight_client.page_calls == [1, 2]
    assert {14, 13}.isdisjoint(detailed_ids(store))

    # Cancelling while the deferred request is still in flight must not mark it complete.
    class InterruptedClient(FakeClient):
        async def fetch_listing_page(self, page: int) -> ListingPage:
            if page == 5:
                raise asyncio.CancelledError
            return await super().fetch_listing_page(page)

    with pytest.raises(asyncio.CancelledError):
        latest(store, InterruptedClient(shifted_ids), stable_page_limit=2)

    # 5. The next uncapped run fetches [1, 2, 5] (no cascade to page 6) and recovers 14 and 13.
    uncapped_client = FakeClient(shifted_ids)
    uncapped_summary = latest(store, uncapped_client, stable_page_limit=2)
    assert uncapped_summary.clean
    assert uncapped_client.page_calls == [1, 2, 5]
    assert {15, 14, 13} <= detailed_ids(store)

    # 6. A subsequent uncapped run is clean and fetches only [1, 2].
    followup_client = FakeClient(shifted_ids)
    followup_summary = latest(store, followup_client, stable_page_limit=2)
    assert followup_summary.clean
    assert followup_client.page_calls == [1, 2]

    # 7. Deferred overlap still respects retry eligibility when a neighbor has a backed-off error.
    with store.transaction():
        store.set_state("sync_latest_replay_overlap_pages", "5")
        store.log_error(
            entity_type="listing",
            entity_id="5",
            operation="list",
            url="https://oreno3d.com/?page=5",
            error=RetriesExhaustedError("u", 3, "HTTP 503"),
        )
    store.conn.execute(
        "UPDATE crawl_errors SET next_retry_at = '2099-01-01T00:00:00+00:00' "
        "WHERE entity_type = 'listing' AND entity_id = '5'"
    )
    gated_client = FakeClient(shifted_ids)
    gated_summary = latest(store, gated_client, stable_page_limit=2)
    assert gated_summary.clean
    assert gated_client.page_calls == [1, 2]


def test_sync_latest_replay_recovers_relisted_missing_movie_after_abort(store: CrawlStore):
    ids = list(range(24, 0, -1))  # 8 pages of 3; page 4 = [15, 14, 13], page 5 = [12, 11, 10]
    options = SyncOptions(detail_workers=1, list_prefetch_pages=2, commit_every=2, detail_max_attempts=2)

    # Seed catalog where movie 14 was previously marked missing (e.g. RemoteUnavailableError).
    asyncio.run(
        SyncService(
            store,
            FakeClient(ids, failing_details={14: RemoteUnavailableError("u", 451)}),
            options,
        ).sync_full()
    )
    assert (
        store.conn.execute("SELECT status FROM movies WHERE source_site_id = 14").fetchone()[0] == "missing"
    )
    assert store.conn.execute("SELECT COUNT(*) FROM crawl_errors").fetchone()[0] == 0

    # Mark page 4 as due for replay. During replay, page 4 re-lists movie 14 and clears listing:4,
    # then overlap page 5 raises ParserDriftError while detail workers are blocked.
    with store.transaction():
        store.log_error(
            entity_type="listing",
            entity_id="4",
            operation="list",
            url="https://oreno3d.com/?page=4",
            error=RetriesExhaustedError("u", 3, "HTTP 503"),
        )
    store.conn.execute(
        "UPDATE crawl_errors SET next_retry_at = '2000-01-01T00:00:00+00:00' "
        "WHERE entity_type = 'listing' AND entity_id = '4'"
    )

    class AbortAfterPage4Client(FakeClient):
        async def fetch_listing_page(self, page: int) -> ListingPage:
            if page == 5:
                return ListingPage(page, self.last_page, [])  # triggers ParserDriftError
            return await super().fetch_listing_page(page)

        async def fetch_movie_detail(self, source_site_id: int) -> MovieDetail:
            await asyncio.sleep(3600)
            return await super().fetch_movie_detail(source_site_id)

    with pytest.raises(SyncAbortedError, match="parser drift"):
        asyncio.run(SyncService(store, AbortAfterPage4Client(ids), options).sync_latest(stable_page_limit=2))
    assert runs(store)[-1] == ("latest", "failed")
    assert (
        store.conn.execute("SELECT status FROM movies WHERE source_site_id = 14").fetchone()[0] == "missing"
    )

    # Next clean sync latest stops after [1, 2], yet pending_detail_ids recovers re-listed movie 14 to active.
    recovery_client = FakeClient(ids)
    recovery_summary = asyncio.run(
        SyncService(store, recovery_client, options).sync_latest(stable_page_limit=2)
    )
    assert recovery_summary.clean
    assert recovery_client.page_calls == [1, 2]
    assert recovery_client.detail_calls == [14]
    assert store.conn.execute("SELECT status FROM movies WHERE source_site_id = 14").fetchone()[0] == "active"
    assert 14 in detailed_ids(store)


def _active_catalog_snapshot(store: CrawlStore) -> dict[str, object]:
    movies = [
        tuple(row)
        for row in store.conn.execute(
            """
            SELECT m.source_site_id, m.title, m.status, m.published_at, m.view_count,
                   m.favorite_count, a.source_site_id, m.detail_fetched_at IS NOT NULL
            FROM movies m
            LEFT JOIN authors a ON a.id = m.author_id
            WHERE m.status = 'active'
            ORDER BY m.source_site_id
            """
        )
    ]
    stats = [
        tuple(row)
        for row in store.conn.execute(
            """
            SELECT kind, source_id, name, movie_count, total_views, total_favorites, popularity
            FROM entity_stats ORDER BY kind, source_id
            """
        )
    ]
    active_meta = store.conn.execute("SELECT value FROM app_meta WHERE key = 'active_movies'").fetchone()[0]
    return {"movies": movies, "entity_stats": stats, "active_movies": active_meta}


def _assert_no_duplicate_relations(store: CrawlStore) -> None:
    for table, col in (
        ("movie_tags", "tag_id"),
        ("movie_origins", "origin_id"),
        ("movie_characters", "character_id"),
    ):
        total_rows = store.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        distinct_rows = store.conn.execute(
            f"SELECT COUNT(*) FROM (SELECT DISTINCT movie_id, {col} FROM {table})"
        ).fetchone()[0]
        assert total_rows == distinct_rows


def test_sync_latest_replay_backward_overlap_recovers_deletion_drift_and_matches_sync_full(tmp_path: Path):
    from search_iwara.storage.search_index import verify_indexes

    ids = list(range(24, 0, -1))  # 8 pages of 3; page 5 holds [12, 11, 10]
    deleted = (24, 23, 22)
    shifted_ids = list(range(21, 0, -1))  # 7 pages of 3; page 4 now holds [12, 11, 10]

    baseline = _open_store(tmp_path / "baseline.sqlite3")
    latest_store = _open_store(tmp_path / "latest.sqlite3")
    try:
        assert full(baseline, RichFakeClient(shifted_ids)).clean
        assert total_movies(baseline) == 21

        # Run 1: page 5 fails and the 3 soon-to-be-deleted head movies already return 404.
        run1 = latest(
            latest_store,
            RichFakeClient(
                ids,
                failing_pages={5},
                failing_details={
                    mid: RemoteNotFoundError(f"https://oreno3d.com/movies/{mid}", 404) for mid in deleted
                },
            ),
            stable_page_limit=3,
        )
        assert run1.failed_pages == 1
        assert latest_store.failed_listing_pages() == {5}
        assert (
            latest_store.conn.execute("SELECT value FROM app_meta WHERE key = 'active_movies'").fetchone()[0]
            == "18"
        )
        assert {12, 11, 10}.isdisjoint(detailed_ids(latest_store))

        # Expire backoff after the 3 upstream deletions shift [12, 11, 10] from page 5 onto page 4.
        latest_store.conn.execute(
            "UPDATE crawl_errors SET next_retry_at = '2000-01-01T00:00:00+00:00' "
            "WHERE entity_type = 'listing' AND operation = 'list'"
        )
        healed_client = RichFakeClient(shifted_ids)
        run2 = latest(latest_store, healed_client, stable_page_limit=3)
        assert run2.clean
        assert healed_client.page_calls == [1, 2, 3, 5, 4, 6]
        assert run2.new_movies == 3
        assert run2.details_fetched == 3
        assert latest_store.failed_listing_pages() == set()

        # Full parity with fresh sync_full baseline across catalog, entity_stats, app_meta, and dual FTS5.
        assert _active_catalog_snapshot(latest_store) == _active_catalog_snapshot(baseline)
        assert _active_catalog_snapshot(latest_store)["active_movies"] == "21"

        search_latest = SearchStore(latest_store.conn)
        search_base = SearchStore(baseline.conn)
        for mid in (12, 11, 10):
            trigram_q = f"archive_m{mid:02d}"
            got = [
                m.source_site_id
                for m in search_latest.search(
                    SearchFilters(q=trigram_q), page=1, page_size=50, max_results=1000
                ).items
            ]
            exp = [
                m.source_site_id
                for m in search_base.search(
                    SearchFilters(q=trigram_q), page=1, page_size=50, max_results=1000
                ).items
            ]
            assert got == exp == [mid]
        short_got = sorted(
            m.source_site_id
            for m in search_latest.search(
                SearchFilters(q="雪2"), page=1, page_size=50, max_results=1000
            ).items
        )
        short_exp = sorted(
            m.source_site_id
            for m in search_base.search(SearchFilters(q="雪2"), page=1, page_size=50, max_results=1000).items
        )
        assert 12 in short_got
        assert short_got == short_exp

        # Repeated run after recovery fetches zero extra replay pages, zero duplicates, and passes verify_indexes.
        idempotent_client = RichFakeClient(shifted_ids)
        run3 = latest(latest_store, idempotent_client, stable_page_limit=3)
        assert run3.clean
        assert idempotent_client.page_calls == [1, 2, 3]
        assert run3.new_movies == 0
        assert run3.details_fetched == 0
        assert (
            latest_store.conn.execute("SELECT COUNT(*) FROM movies WHERE status = 'active'").fetchone()[0]
            == 21
        )
        assert (
            latest_store.conn.execute("SELECT COUNT(DISTINCT source_site_id) FROM movies").fetchone()[0]
            == (latest_store.conn.execute("SELECT COUNT(*) FROM movies").fetchone()[0])
        )
        _assert_no_duplicate_relations(latest_store)
        verify_indexes(latest_store.conn)
    finally:
        baseline.conn.close()
        latest_store.conn.close()


def test_sync_latest_replay_clamps_shrunk_tail_error_and_matches_sync_full(tmp_path: Path):
    from search_iwara.storage.search_index import verify_indexes

    ids = list(range(24, 0, -1))  # 8 pages of 3; page 8 holds [3, 2, 1]
    deleted = (24, 23, 22)
    shifted_ids = list(range(21, 0, -1))  # 7 pages of 3; page 7 now holds [3, 2, 1]

    baseline = _open_store(tmp_path / "baseline.sqlite3")
    latest_store = _open_store(tmp_path / "latest.sqlite3")
    try:
        assert full(baseline, RichFakeClient(shifted_ids)).clean

        # Run 1: page 8 fails and the 3 soon-to-be-deleted head movies return 404.
        run1 = latest(
            latest_store,
            RichFakeClient(
                ids,
                failing_pages={8},
                failing_details={
                    mid: RemoteNotFoundError(f"https://oreno3d.com/movies/{mid}", 404) for mid in deleted
                },
            ),
            stable_page_limit=3,
        )
        assert run1.failed_pages == 1
        assert latest_store.failed_listing_pages() == {8}
        assert {3, 2, 1}.isdisjoint(detailed_ids(latest_store))

        # Expire backoff after last_page shrinks from 8 to 7: due page 8 clamps to 7 and clears listing:8.
        latest_store.conn.execute(
            "UPDATE crawl_errors SET next_retry_at = '2000-01-01T00:00:00+00:00' "
            "WHERE entity_type = 'listing' AND operation = 'list'"
        )
        healed_client = RichFakeClient(shifted_ids)
        run2 = latest(latest_store, healed_client, stable_page_limit=3)
        assert run2.clean
        assert healed_client.page_calls == [1, 2, 3, 7, 6]
        assert run2.new_movies == 3
        assert run2.details_fetched == 3
        assert (
            latest_store.conn.execute(
                "SELECT COUNT(*) FROM crawl_errors WHERE entity_type = 'listing'"
            ).fetchone()[0]
            == 0
        )

        # Exact parity with fresh sync_full baseline across catalog, entity_stats, app_meta, and dual FTS5.
        assert _active_catalog_snapshot(latest_store) == _active_catalog_snapshot(baseline)
        assert _active_catalog_snapshot(latest_store)["active_movies"] == "21"

        search_latest = SearchStore(latest_store.conn)
        search_base = SearchStore(baseline.conn)
        for mid in (3, 2, 1):
            trigram_q = f"archive_m{mid:02d}"
            got = [
                m.source_site_id
                for m in search_latest.search(
                    SearchFilters(q=trigram_q), page=1, page_size=50, max_results=1000
                ).items
            ]
            exp = [
                m.source_site_id
                for m in search_base.search(
                    SearchFilters(q=trigram_q), page=1, page_size=50, max_results=1000
                ).items
            ]
            assert got == exp == [mid]
        short_got = sorted(
            m.source_site_id
            for m in search_latest.search(
                SearchFilters(q="風3"), page=1, page_size=50, max_results=1000
            ).items
        )
        short_exp = sorted(
            m.source_site_id
            for m in search_base.search(SearchFilters(q="風3"), page=1, page_size=50, max_results=1000).items
        )
        assert 3 in short_got
        assert short_got == short_exp

        # Repeated run after recovery fetches zero extra replay pages and passes verify_indexes.
        idempotent_client = RichFakeClient(shifted_ids)
        run3 = latest(latest_store, idempotent_client, stable_page_limit=3)
        assert run3.clean
        assert idempotent_client.page_calls == [1, 2, 3]
        assert run3.new_movies == 0
        assert run3.details_fetched == 0
        _assert_no_duplicate_relations(latest_store)
        verify_indexes(latest_store.conn)
    finally:
        baseline.conn.close()
        latest_store.conn.close()


def test_clamped_shrunk_tail_already_visited_and_backoff_guards(store: CrawlStore):
    ids = list(range(24, 0, -1))  # 8 pages of 3
    shifted_ids = list(range(21, 0, -1))  # 7 pages of 3
    latest(store, FakeClient(ids, failing_pages={8}), stable_page_limit=3)
    assert store.failed_listing_pages() == {8}

    # 1) When clamped fetch of page 7 fails, backoff is recorded for both 7 and 8 without clearing listing:8.
    store.conn.execute("UPDATE crawl_errors SET next_retry_at = '2000-01-01T00:00:00+00:00'")
    failing_clamp = FakeClient(shifted_ids, failing_pages={7})
    summary = latest(store, failing_clamp, stable_page_limit=2)
    assert failing_clamp.page_calls == [1, 2, 7]
    assert summary.failed_pages == 1
    assert store.failed_listing_pages() == {7, 8}
    assert store.retryable_failed_listing_pages(max_attempts=OPTIONS.detail_max_attempts) == []

    # 2) While page 7 is in backoff (ineligible), making listing:8 due alone must not bypass page 7's backoff.
    store.conn.execute(
        "UPDATE crawl_errors SET next_retry_at = '2000-01-01T00:00:00+00:00' "
        "WHERE entity_type = 'listing' AND entity_id = '8'"
    )
    gated_client = FakeClient(shifted_ids)
    assert latest(store, gated_client, stable_page_limit=2).clean
    assert gated_client.page_calls == [1, 2]
    assert store.failed_listing_pages() == {7, 8}

    # 3) If main scan visits page 7 and page 7 fails in this run, listing:8 must NOT be cleared.
    store.conn.execute("DELETE FROM crawl_errors WHERE entity_type = 'listing' AND entity_id = '7'")
    fail_in_scan = FakeClient(shifted_ids, failing_pages={7})
    assert latest(store, fail_in_scan, stable_page_limit=8).failed_pages == 1
    assert fail_in_scan.page_calls == [1, 2, 3, 4, 5, 6, 7]
    assert store.failed_listing_pages() == {7, 8}

    # 4) If main scan visits and succeeds on page 7, due listing:8 resolves atomically without re-fetching page 7.
    store.conn.execute("DELETE FROM crawl_errors WHERE entity_type = 'listing' AND entity_id = '7'")
    store.conn.execute(
        "UPDATE crawl_errors SET next_retry_at = '2000-01-01T00:00:00+00:00' "
        "WHERE entity_type = 'listing' AND entity_id = '8'"
    )
    visited_client = FakeClient(shifted_ids)
    assert latest(store, visited_client, stable_page_limit=8).clean
    assert visited_client.page_calls == [1, 2, 3, 4, 5, 6, 7]
    assert store.failed_listing_pages() == set()
    assert {3, 2, 1} <= detailed_ids(store)


def test_backward_overlap_and_clamped_tail_atomic_rollback_and_max_pages_resumption(store: CrawlStore):
    ids = list(range(24, 0, -1))  # 8 pages of 3; page 5 = [12, 11, 10], page 8 = [3, 2, 1]
    shifted_ids = list(range(21, 0, -1))  # 7 pages of 3; page 4 = [12, 11, 10], page 7 = [3, 2, 1]

    # Seed with page 5 failing.
    latest(store, FakeClient(ids, failing_pages={5}), stable_page_limit=2)
    assert {12, 11, 10}.isdisjoint(detailed_ids(store))

    # 1) Rollback: if saving sync_latest_replay_overlap_pages fails, listing:5 stays in crawl_errors.
    store.conn.execute("UPDATE crawl_errors SET next_retry_at = '2000-01-01T00:00:00+00:00'")
    store.conn.execute(
        """
        CREATE TEMP TRIGGER fail_overlap_insert BEFORE INSERT ON crawl_state
        WHEN NEW.key = 'sync_latest_replay_overlap_pages'
        BEGIN SELECT RAISE(ABORT, 'overlap checkpoint failed'); END
        """
    )
    with pytest.raises(sqlite3.IntegrityError, match="overlap checkpoint failed"):
        latest(store, FakeClient(shifted_ids), stable_page_limit=2)
    assert store.failed_listing_pages() == {5}
    assert {12, 11, 10}.isdisjoint(detailed_ids(store))
    store.conn.execute("DROP TRIGGER fail_overlap_insert")

    # 2) max_pages stops after replaying page 5 -> pending backward overlap page 4 survives for the next run.
    capped = FakeClient(shifted_ids)
    capped_summary = latest(store, capped, stable_page_limit=2, max_pages=3)
    assert capped_summary.clean
    assert capped.page_calls == [1, 2, 5]
    assert store.failed_listing_pages() == set()
    assert store.get_state("sync_latest_replay_overlap_pages") == "4,6"
    assert {12, 11, 10}.isdisjoint(detailed_ids(store))

    # Next uncapped run finishes backward overlap page 4 (recovering [12, 11, 10]) and forward overlap page 6.
    resumed = FakeClient(shifted_ids)
    resumed_summary = latest(store, resumed, stable_page_limit=2)
    assert resumed_summary.clean
    assert resumed.page_calls == [1, 2, 4, 6]
    assert {12, 11, 10} <= detailed_ids(store)
    assert store.get_state("sync_latest_replay_overlap_pages") == ""

    # 3) Deferred overlap beyond a shrunk tail (not in due_set) is skipped and pruned cleanly.
    with store.transaction():
        store.set_state("sync_latest_replay_overlap_pages", "9")
    pruned = FakeClient(shifted_ids)
    assert latest(store, pruned, stable_page_limit=2).clean
    assert pruned.page_calls == [1, 2]
    assert store.get_state("sync_latest_replay_overlap_pages") == ""

    # 3b) Atomic rollback on clamped shrunk-tail resolution keeps stale listing:8 in crawl_errors.
    with store.transaction():
        store.log_error(
            entity_type="listing",
            entity_id="8",
            operation="list",
            url="https://oreno3d.com/?page=8",
            error=RetriesExhaustedError("u", 3, "HTTP 503"),
        )
    store.conn.execute("UPDATE crawl_errors SET next_retry_at = '2000-01-01T00:00:00+00:00'")
    store.conn.execute(
        """
        CREATE TEMP TRIGGER fail_clamped_overlap BEFORE UPDATE ON crawl_state
        WHEN NEW.key = 'sync_latest_replay_overlap_pages'
        BEGIN SELECT RAISE(ABORT, 'clamped overlap failed'); END
        """
    )
    with pytest.raises(sqlite3.IntegrityError, match="clamped overlap failed"):
        latest(store, FakeClient(shifted_ids), stable_page_limit=2)
    assert store.failed_listing_pages() == {8}
    store.conn.execute("DROP TRIGGER fail_clamped_overlap")
    clamped_followup = FakeClient(shifted_ids)
    assert latest(store, clamped_followup, stable_page_limit=2).clean
    assert clamped_followup.page_calls == [1, 2, 7, 6]
    assert store.failed_listing_pages() == set()

    # 4) Zero overlap configuration disables neighbor fetches cleanly.
    with store.transaction():
        store.log_error(
            entity_type="listing",
            entity_id="5",
            operation="list",
            url="https://oreno3d.com/?page=5",
            error=RetriesExhaustedError("u", 3, "HTTP 503"),
        )
    store.conn.execute("UPDATE crawl_errors SET next_retry_at = '2000-01-01T00:00:00+00:00'")
    zero_overlap_opts = SyncOptions(
        detail_workers=2, list_prefetch_pages=2, commit_every=2, listing_replay_overlap_pages=0
    )
    zero_client = FakeClient(shifted_ids)
    assert asyncio.run(
        SyncService(store, zero_client, zero_overlap_opts).sync_latest(stable_page_limit=2)
    ).clean
    assert zero_client.page_calls == [1, 2, 5]
