"""Parity, boundary, and fallback tests for adaptive FTS EXISTS and streaming bounded count."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from search_iwara.models import SORT_MODES, SearchFilters
from search_iwara.storage import CrawlStore, SearchStore, connect, migrate
from search_iwara.storage import search_store as search_store_mod
from search_iwara.storage.sql import SORT_CLAUSES
from search_iwara.utils import page_count
from tests.factories import make_detail


def _baseline_search(
    store: SearchStore,
    filters: SearchFilters,
    *,
    page: int,
    page_size: int,
    max_results: int,
) -> tuple[list[int], int, bool, int, int]:
    """Reference implementation using unmodified ``build_where`` (``IN`` subqueries)."""

    where_sql, params = store.build_where(filters)
    sort_sql = SORT_CLAUSES[filters.sort]
    requested_page = max(page, 1)

    if requested_page == 1 and params:
        page_ids = store._fetch_page_ids(where_sql, params, sort_sql=sort_sql, page=1, page_size=page_size)
        if len(page_ids) < page_size and len(page_ids) <= max_results:
            total, capped, pages, actual_page = len(page_ids), False, 1, 1
        else:
            total, capped = store._bounded_count(where_sql, params, max_results=max_results)
            pages = page_count(total, page_size)
            actual_page = 1
            if len(page_ids) > total:
                page_ids = page_ids[:total]
    else:
        total, capped = store._bounded_count(where_sql, params, max_results=max_results)
        pages = page_count(total, page_size)
        actual_page = min(requested_page, pages)
        page_ids = store._fetch_page_ids(
            where_sql, params, sort_sql=sort_sql, page=actual_page, page_size=page_size
        )

    if not page_ids:
        source_ids: list[int] = []
    else:
        ph = ", ".join("?" * len(page_ids))
        lookup = {
            int(r[0]): int(r[1])
            for r in store.conn.execute(
                f"SELECT id, source_site_id FROM movies WHERE id IN ({ph})", page_ids
            ).fetchall()
        }
        source_ids = [lookup[mid] for mid in page_ids]
    return source_ids, total, capped, actual_page, pages


def _assert_parity(
    store: SearchStore,
    filters: SearchFilters,
    *,
    page: int = 1,
    page_size: int = 10,
    max_results: int = 10_000,
) -> None:
    expected = _baseline_search(store, filters, page=page, page_size=page_size, max_results=max_results)
    result = store.search(filters, page=page, page_size=page_size, max_results=max_results)
    actual = (
        [card.source_site_id for card in result.items],
        result.total,
        result.total_is_capped,
        result.page,
        result.page_count,
    )
    assert actual == expected, f"Mismatch for {filters=} {page=} {page_size=} {max_results=}"


@pytest.fixture(scope="module")
def fts_conn(tmp_path_factory: pytest.TempPathFactory) -> sqlite3.Connection:
    """Deterministic 160-movie dataset exercising mixed CJK/Latin, overlap, rare tokens, and filters."""

    path: Path = tmp_path_factory.mktemp("fts_adaptive") / "adaptive.sqlite3"
    conn = connect(path)
    migrate(conn)
    crawl = CrawlStore(conn)
    details = []
    for i in range(1, 161):
        tokens: list[str] = []
        # 1..60: 初音 (60 movies), 41..110: dance (70 movies) -> overlap 41..60 (20), union 1..110 (110)
        if i <= 60:
            tokens.append("初音")
        if 41 <= i <= 110:
            tokens.append("dance")
        # Secondary terms for CJK 1-char, 2-char, trigram, Latin prefix, and rare counts
        if i % 3 == 0:
            tokens.append("水着")
        if i % 4 == 0:
            tokens.append("キヴォトス")
        if i % 5 == 0:
            tokens.append("夏日")
        if i % 6 == 0:
            tokens.append("MMD")
        if i % 7 == 0:
            tokens.append("yelan")
        if i == 1:
            tokens.append("unicornsolo")
        if 2 <= i <= 6:
            tokens.append("rarefew")
        if 111 <= i <= 125:
            tokens.append("disjointshort")
            tokens.append("雪")
        if 126 <= i <= 145:
            tokens.append("disjointlong")

        day = 1 + (i % 28)
        month = 1 + (i % 6)
        details.append(
            make_detail(
                i,
                title=" ".join(tokens) if tokens else f"plain video {i}",
                author=(1 + (i % 8), f"Author {1 + (i % 8)}"),
                tags=[(1 + (i % 5), f"Tag {1 + (i % 5)}"), (10 + (i % 3), f"Group {10 + (i % 3)}")],
                origins=[(1 + (i % 4), f"Origin {1 + (i % 4)}")],
                characters=[(1 + (i % 6), f"Char {1 + (i % 6)}")],
                published_at=f"2026-{month:02d}-{day:02d} {i % 24:02d}:00",
                views=(i * 37) % 1000,
                favorites=(i * 13) % 200,
            )
        )
    with crawl.transaction():
        for detail in details:
            crawl.apply_movie_detail(detail)
        # Mark a couple of matching movies missing to verify status = 'active' filtering.
        crawl.mark_movie_missing(50, "https://oreno3d.com/movies/50")
        crawl.mark_movie_missing(55, "https://oreno3d.com/movies/55")
    crawl.refresh_derived(full=True)
    yield conn
    conn.close()


@pytest.mark.parametrize(
    ("q", "title_mode"),
    [
        ("初音 dance", "any"),
        ("初音 dance", "all"),
        ("yelan 水着", "all"),
        ("yelan 水着", "any"),
        ("夏", "all"),
        ("水着", "all"),
        ("mm", "all"),
        ("dance", "all"),
        ("キヴォトス", "all"),
        ("yelan dance", "all"),
        ("yelan dance", "any"),
        ("不存在rare999", "all"),
        ("不存在rare999", "any"),
        ("unicornsolo", "all"),
        ("rarefew", "all"),
        ("雪 disjointlong", "all"),
        ("雪 disjointlong", "any"),
        ("不存在rare999 dance", "any"),
        ("初音 不存在rare999", "any"),
        ("初音 不存在rare999", "all"),
    ],
)
def test_parity_across_query_shapes(
    fts_conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    q: str,
    title_mode: str,
) -> None:
    monkeypatch.setattr(search_store_mod, "FTS_HIGH_CARDINALITY_PROBE", 20)
    monkeypatch.setattr(search_store_mod, "FTS_EXISTS_MAX_WINDOW", 30)
    store = SearchStore(fts_conn)
    flt = SearchFilters(q=q, title_mode=title_mode)  # type: ignore[arg-type]
    for page in (1, 2, 4):
        _assert_parity(store, flt, page=page, page_size=10, max_results=10_000)


@pytest.mark.parametrize("sort", SORT_MODES)
@pytest.mark.parametrize(
    ("q", "title_mode"),
    [
        ("初音 dance", "any"),
        ("夏", "all"),
        ("dance", "all"),
        ("初音 dance", "all"),
    ],
)
def test_parity_all_eight_sort_orders(
    fts_conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    sort: str,
    q: str,
    title_mode: str,
) -> None:
    monkeypatch.setattr(search_store_mod, "FTS_HIGH_CARDINALITY_PROBE", 20)
    monkeypatch.setattr(search_store_mod, "FTS_EXISTS_MAX_WINDOW", 30)
    store = SearchStore(fts_conn)
    flt = SearchFilters(q=q, title_mode=title_mode, sort=sort)  # type: ignore[arg-type]
    _assert_parity(store, flt, page=1, page_size=12, max_results=10_000)
    _assert_parity(store, flt, page=2, page_size=12, max_results=10_000)


def test_parity_exact_max_results_boundaries(
    fts_conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify exact total & total_is_capped at max_results - 1, max_results, and max_results + 1."""

    monkeypatch.setattr(search_store_mod, "FTS_HIGH_CARDINALITY_PROBE", 15)
    store = SearchStore(fts_conn)

    # 1. Mixed ANY: short=58 active (1..60 minus 50,55), long=68 active (41..110 minus 50,55), union=108
    mixed_any = SearchFilters(q="初音 dance", title_mode="any")
    for cap in (
        10,  # short branch alone > cap (short-circuits before long branch)
        57,  # short branch alone > cap (boundary)
        58,  # short == cap, long > cap (short-circuits on long branch)
        67,  # short <= cap, long > cap (boundary)
        68,  # both <= cap, union (108) > cap (deduplicated union capped)
        107,  # union == cap + 1 (capped)
        108,  # union == cap (NOT capped!)
        109,  # union < cap (NOT capped)
    ):
        for page in (1, 2):
            _assert_parity(store, mixed_any, page=page, page_size=10, max_results=cap)

    # 2. Mixed ANY where short branch == 0 and long branch > 0
    zero_short_any = SearchFilters(q="無 dance", title_mode="any")
    for cap in (10, 67, 68, 69):
        _assert_parity(store, zero_short_any, page=1, page_size=10, max_results=cap)
        _assert_parity(store, zero_short_any, page=2, page_size=10, max_results=cap)

    # 3. Mixed ANY where long branch == 0 and short branch > 0
    zero_long_any = SearchFilters(q="初音 nonexistentlong", title_mode="any")
    for cap in (10, 57, 58, 59):
        _assert_parity(store, zero_long_any, page=1, page_size=10, max_results=cap)
        _assert_parity(store, zero_long_any, page=2, page_size=10, max_results=cap)

    # 4. Single-branch FTS at exact cap boundaries
    single_short = SearchFilters(q="初音", title_mode="all")
    for cap in (57, 58, 59):
        _assert_parity(store, single_short, page=1, page_size=10, max_results=cap)

    # 5. Mixed ALL at exact cap boundaries (18 active movies in 41..60 minus 50,55)
    mixed_all = SearchFilters(q="初音 dance", title_mode="all")
    for cap in (17, 18, 19):
        _assert_parity(store, mixed_all, page=1, page_size=10, max_results=cap)

    # 6. page_size > max_results truncation on page 1
    _assert_parity(store, mixed_any, page=1, page_size=20, max_results=5)


@pytest.mark.parametrize(
    "extra_filters",
    [
        {"tag_all": [1]},
        {"tag_any": [1, 2]},
        {"tag_not": [1]},
        {"author_any": [1, 2]},
        {"author_not": [1]},
        {"character_any": [1]},
        {"origin_any": [1]},
        {"published_from": "2026-03-01", "published_to": "2026-05-15"},
        {"min_views": 200, "max_views": 800},
        {"min_favorites": 30, "max_favorites": 150},
        {"tag_not": [2], "published_from": "2026-02-01", "min_views": 100},
        {"tag_any": [999_999]},  # impossible entity filter
    ],
)
def test_parity_combined_fts_and_structured_filters(
    fts_conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    extra_filters: dict[str, object],
) -> None:
    monkeypatch.setattr(search_store_mod, "FTS_HIGH_CARDINALITY_PROBE", 20)
    monkeypatch.setattr(search_store_mod, "FTS_EXISTS_MAX_WINDOW", 30)
    store = SearchStore(fts_conn)
    for q, mode in (("初音 dance", "any"), ("初音 dance", "all"), ("夏", "all")):
        flt = SearchFilters(q=q, title_mode=mode, **extra_filters)  # type: ignore[arg-type]
        _assert_parity(store, flt, page=1, page_size=10, max_results=50)
        _assert_parity(store, flt, page=2, page_size=10, max_results=50)


def test_parity_cross_page_boundaries_and_adaptive_cutoff(
    fts_conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Walk every page across the EXISTS->IN cutoff and verify zero gaps, duplicates, or drift."""

    monkeypatch.setattr(search_store_mod, "FTS_HIGH_CARDINALITY_PROBE", 20)
    monkeypatch.setattr(search_store_mod, "FTS_EXISTS_MAX_WINDOW", 24)
    store = SearchStore(fts_conn)
    flt = SearchFilters(q="初音 dance", title_mode="any", sort="published_desc")

    collected: list[int] = []
    # Pages 1..2 use EXISTS (window 12, 24 <= 24); pages 3..9 fall back to IN (window 36..108 > 24).
    for page in range(1, 11):
        _assert_parity(store, flt, page=page, page_size=12, max_results=10_000)
        res = store.search(flt, page=page, page_size=12, max_results=10_000)
        if page <= res.page_count:
            collected.extend(card.source_site_id for card in res.items)
    assert len(collected) == 108
    assert len(set(collected)) == 108

    # Clamped deep page beyond page_count
    _assert_parity(store, flt, page=999, page_size=12, max_results=10_000)


def test_non_trigram_fallback_and_build_where_contract(fts_conn: sqlite3.Connection) -> None:
    """Non-trigram mode stays on IN/LIKE, and build_where() preserves its IN SQL contract."""

    trigram_store = SearchStore(fts_conn, trigram=True)
    flt = SearchFilters(q="初音 dance", title_mode="any")
    where_sql, _ = trigram_store.build_where(flt)
    assert "m.id IN (SELECT rowid FROM movie_search" in where_sql
    assert "m.id IN (SELECT rowid FROM movie_search_short" in where_sql
    assert "EXISTS" not in where_sql

    fallback_store = SearchStore(fts_conn, trigram=False)
    assert fallback_store._fts_spec(flt) is None
    res = fallback_store.search(
        SearchFilters(q="初音", title_mode="any"), page=1, page_size=10, max_results=50
    )
    assert res.total == 50
    assert res.total_is_capped


def test_exists_query_plan_uses_covering_sort_index(fts_conn: sqlite3.Connection) -> None:
    """Correlated EXISTS clause must drive from the covering sort index without a temp B-tree."""

    store = SearchStore(fts_conn)
    flt = SearchFilters(q="初音 dance", title_mode="any", sort="published_desc")
    fts = store._fts_spec(flt)
    assert fts is not None
    exists_clause, exists_params = store._fts_exists_clause(fts)
    eqp = [
        str(r[3])
        for r in fts_conn.execute(
            f"EXPLAIN QUERY PLAN SELECT m.id FROM movies m "
            f"WHERE m.status = 'active' AND {exists_clause} "
            f"ORDER BY {SORT_CLAUSES[flt.sort]} LIMIT 36",
            exists_params,
        ).fetchall()
    ]
    assert any("idx_movies_published" in line for line in eqp), f"Unexpected plan: {eqp}"
    assert not any("TEMP B-TREE" in line for line in eqp), f"Unexpected temp B-tree: {eqp}"
