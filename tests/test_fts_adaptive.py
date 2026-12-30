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


def test_search_compiles_text_query_once(
    fts_conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SearchStore.search tokenizes and compiles a text query once per call."""

    calls = 0
    orig_split = search_store_mod.split_query_tokens

    def _counting_split(text: str) -> list[str]:
        nonlocal calls
        calls += 1
        return orig_split(text)

    monkeypatch.setattr(search_store_mod, "split_query_tokens", _counting_split)

    trigram_store = SearchStore(fts_conn, trigram=True)
    for flt in (
        SearchFilters(q="初音 dance", title_mode="any"),
        SearchFilters(q="初音 dance", title_mode="all"),
        SearchFilters(q=""),
    ):
        calls = 0
        trigram_store.search(flt, page=1, page_size=10, max_results=100)
        assert calls == 1, f"Expected single compilation for {flt=}, got {calls}"

    # Verify _fts_spec branch ordering (movie_search_short before movie_search) and empty-query None.
    mixed_spec = trigram_store._fts_spec(SearchFilters(q="初音 dance", title_mode="any"))
    assert mixed_spec is not None
    assert [table for table, _ in mixed_spec.branches] == ["movie_search_short", "movie_search"]
    assert trigram_store._fts_spec(SearchFilters(q="   ")) is None

    fallback_store = SearchStore(fts_conn, trigram=False)
    calls = 0
    fallback_store.search(
        SearchFilters(q="初音 dance", title_mode="any"), page=1, page_size=10, max_results=100
    )
    assert calls == 1


@pytest.fixture(scope="module")
def non_trigram_fts_conn(
    fts_conn: sqlite3.Connection,
    tmp_path_factory: pytest.TempPathFactory,
) -> sqlite3.Connection:
    """Copy of ``fts_conn`` rebuilt with a stored-content ``unicode61`` index (non-trigram mode)."""

    from search_iwara.storage.search_index import rebuild_all_indexes

    path: Path = tmp_path_factory.mktemp("fts_non_trigram") / "non_trigram.sqlite3"
    conn = connect(path)
    fts_conn.backup(conn)
    with conn:
        rebuild_all_indexes(conn, tokenizer="unicode61")
        conn.execute("UPDATE app_meta SET value = 'unicode61' WHERE key = 'fts_tokenizer'")
    yield conn
    conn.close()


@pytest.mark.parametrize(
    ("q", "title_mode"),
    [
        ("初音 dance", "any"),
        ("初音 dance", "all"),
        ("mm dance", "any"),
        ("mm dance", "all"),
        ("yelan 水着", "any"),
        ("yelan 水着", "all"),
    ],
)
def test_non_trigram_mixed_short_and_long_query_equivalence(
    fts_conn: sqlite3.Connection,
    non_trigram_fts_conn: sqlite3.Connection,
    q: str,
    title_mode: str,
) -> None:
    """Non-trigram mode pairs LIKE long clauses with movie_search_short MATCH and matches trigram results."""

    trigram_store = SearchStore(fts_conn, trigram=True)
    fallback_store = SearchStore(non_trigram_fts_conn)
    assert fallback_store.trigram is False
    flt = SearchFilters(q=q, title_mode=title_mode)  # type: ignore[arg-type]

    assert fallback_store._fts_spec(flt) is None
    where_sql, _ = fallback_store.build_where(flt)
    assert "LIKE ? ESCAPE '\\'" in where_sql
    assert "movie_search_short MATCH ?" in where_sql
    assert "movie_search MATCH ?" not in where_sql

    _assert_parity(fallback_store, flt, page=1, page_size=10, max_results=10_000)

    trigram_page = trigram_store.search(flt, page=1, page_size=10, max_results=10_000)
    fallback_page = fallback_store.search(flt, page=1, page_size=10, max_results=10_000)
    assert [c.source_site_id for c in fallback_page.items] == [c.source_site_id for c in trigram_page.items]
    assert fallback_page.total == trigram_page.total
    assert fallback_page.total_is_capped == trigram_page.total_is_capped
    assert fallback_page.page == trigram_page.page
    assert fallback_page.page_count == trigram_page.page_count


def test_exists_query_plan_uses_covering_sort_index(fts_conn: sqlite3.Connection) -> None:
    """Verify the actual page query reads one ordered index window without a temp B-tree."""

    store = SearchStore(fts_conn)
    flt = SearchFilters(q="初音 dance", title_mode="any", sort="published_desc")
    fts = store._fts_spec(flt)
    assert fts is not None
    statements: list[str] = []
    fts_conn.set_trace_callback(statements.append)
    try:
        store._fetch_page_ids_fts_bounded(
            fts, "m.status = 'active'", [], sort_sql=SORT_CLAUSES[flt.sort], page=2, page_size=36
        )
    finally:
        fts_conn.set_trace_callback(None)
    [statement] = [sql for sql in statements if "FROM movies m" in sql and "EXISTS" in sql]
    eqp = [str(r[3]) for r in fts_conn.execute("EXPLAIN QUERY PLAN " + statement)]
    assert not any("MATERIALIZE" in line for line in eqp), f"Unexpected buffering: {eqp}"
    assert any("idx_movies_published" in line for line in eqp), f"Unexpected plan: {eqp}"
    assert not any("TEMP B-TREE" in line for line in eqp), f"Unexpected temp B-tree: {eqp}"


@pytest.fixture(scope="module")
def skewed_2k_conn(tmp_path_factory: pytest.TempPathFactory) -> sqlite3.Connection:
    """Production-threshold (6,000-row) fixture exercising FTS_HIGH_CARDINALITY_PROBE = 2,000.

    * Rows 1..2000 (oldest): title ``"aa dance"`` (hits the real 2,000-hit threshold).
    * Rows 2001..6000 (newer): title ``"other"`` (creates a 4,000-row sparse leading window
      under ``published_desc`` that exceeds ``FTS_EXISTS_MAX_SCAN``).
    * Rows 1..50 also have ``view_count >= 1_000_000`` for selective range-filter tests.
    """

    from search_iwara.storage.search_index import rebuild_all_indexes

    path: Path = tmp_path_factory.mktemp("fts_skewed") / "skewed.sqlite3"
    conn = connect(path)
    migrate(conn)
    conn.execute("BEGIN")
    conn.executemany(
        """
        INSERT INTO movies (
            id, source_site_id, oreno3d_url, title, published_at, view_count, favorite_count, status
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, 'active')
        """,
        (
            (
                i,
                i,
                f"https://oreno3d.com/movies/{i}",
                "aa dance" if i <= 2_000 else "other",
                f"2020-01-01 00:00:{i:06d}",
                1_000_000 + i if i <= 50 else i,
                0,
            )
            for i in range(1, 6_001)
        ),
    )
    conn.execute("COMMIT")
    rebuild_all_indexes(conn)
    ro = connect(path, readonly=True)
    yield ro
    ro.close()
    conn.close()


def test_sparse_sort_window_production_threshold_falls_back_bounded(
    skewed_2k_conn: sqlite3.Connection,
) -> None:
    """Production 2,000-hit threshold: sparse leading window must abort after pilot and fall back to IN."""

    store = SearchStore(skewed_2k_conn)

    # 1. dance, newest first: 2,000 hits at oldest tail, 4,000 non-matches at newest head.
    flt_desc = SearchFilters(q="dance", sort="published_desc")
    fts_desc = store._fts_spec(flt_desc)
    assert fts_desc is not None
    assert store._fts_is_high_cardinality(fts_desc) is True
    assert (
        store._fetch_page_ids_fts_bounded(
            fts_desc,
            "m.status = 'active'",
            [],
            sort_sql=SORT_CLAUSES["published_desc"],
            page=1,
            page_size=36,
        )
        is None
    )
    _assert_parity(store, flt_desc, page=1, page_size=36, max_results=10_000)

    # 2. aa dance, ANY, oldest first: hits are at the head -> bounded EXISTS succeeds + UNION count exact.
    flt_any_asc = SearchFilters(q="aa dance", title_mode="any", sort="published_asc")
    fts_any = store._fts_spec(flt_any_asc)
    assert fts_any is not None
    bounded_ids = store._fetch_page_ids_fts_bounded(
        fts_any,
        "m.status = 'active'",
        [],
        sort_sql=SORT_CLAUSES["published_asc"],
        page=1,
        page_size=36,
    )
    assert bounded_ids is not None
    assert len(bounded_ids) == 36
    _assert_parity(store, flt_any_asc, page=1, page_size=36, max_results=10_000)

    # 3. aa dance, ANY, newest first: sparse head -> falls back cleanly with exact count.
    flt_any_desc = SearchFilters(q="aa dance", title_mode="any", sort="published_desc")
    _assert_parity(store, flt_any_desc, page=1, page_size=36, max_results=10_000)

    # 4. Exact max_results + 1 cap boundaries on the 2,000-row overlapping mixed ANY set.
    for cap in (1_999, 2_000, 2_001):
        _assert_parity(store, flt_any_asc, page=1, page_size=36, max_results=cap)


def test_bounded_exists_stage2_success_and_fallback(tmp_path: Path) -> None:
    """Exercise Stage-2 continuation succeeding on medium density and falling back when density drops."""

    from search_iwara.storage.search_index import rebuild_all_indexes

    db_path = tmp_path / "stage2.sqlite3"
    conn = connect(db_path)
    migrate(conn)
    conn.execute("BEGIN")
    rows = []
    for i in range(1, 3_001):
        tokens = []
        # "mediumterm": 1 in 6 rows -> ~10 hits in first 64 (passes pilot >= 4), 36 hits within ~216 rows.
        if i % 6 == 0:
            tokens.append("mediumterm")
        # "frontsparse": 5 hits in newest 64 rows (passes pilot >= 4), then gap of 2,000 rows, then 2,000 hits.
        if i >= 2_996 or i <= 2_000:
            tokens.append("frontsparse")
        rows.append(
            (
                i,
                i,
                f"https://oreno3d.com/movies/{i}",
                " ".join(tokens) if tokens else "plain",
                f"2020-01-01 00:00:{i:06d}",
                i,
                0,
            )
        )
    conn.executemany(
        """
        INSERT INTO movies (
            id, source_site_id, oreno3d_url, title, published_at, view_count, favorite_count, status
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, 'active')
        """,
        rows,
    )
    conn.execute("COMMIT")
    rebuild_all_indexes(conn)
    store = SearchStore(conn)

    # Stage-2 continuation succeeds (pilot < 36, pilot >= 4, stage 2 reaches 36 within budget).
    flt_med = SearchFilters(q="mediumterm", sort="published_desc")
    fts_med = store._fts_spec(flt_med)
    assert fts_med is not None
    med_ids = store._fetch_page_ids_fts_bounded(
        fts_med,
        "m.status = 'active'",
        [],
        sort_sql=SORT_CLAUSES["published_desc"],
        page=1,
        page_size=36,
    )
    assert med_ids is not None
    where_sql, params = store.build_where(flt_med)
    assert med_ids == store._fetch_page_ids(
        where_sql, params, sort_sql=SORT_CLAUSES[flt_med.sort], page=1, page_size=36
    )
    _assert_parity(store, flt_med, page=1, page_size=36, max_results=10_000)

    # Stage-2 continuation runs out of budget and falls back to IN.
    flt_sparse = SearchFilters(q="frontsparse", sort="published_desc")
    fts_sparse = store._fts_spec(flt_sparse)
    assert fts_sparse is not None
    assert store._fts_is_high_cardinality(fts_sparse) is True
    assert (
        store._fetch_page_ids_fts_bounded(
            fts_sparse,
            "m.status = 'active'",
            [],
            sort_sql=SORT_CLAUSES["published_desc"],
            page=1,
            page_size=36,
        )
        is None
    )
    _assert_parity(store, flt_sparse, page=1, page_size=36, max_results=10_000)
    conn.close()


def test_selective_structured_range_filter_bypasses_fts_driver(
    skewed_2k_conn: sqlite3.Connection,
) -> None:
    """Highly selective indexed range filters (e.g. min_views=1M) must fall back to the baseline plan."""

    store = SearchStore(skewed_2k_conn)

    # Selective: only 50 rows out of 6,000 have view_count >= 1_000_000.
    flt_sel_single = SearchFilters(q="dance", min_views=1_000_000, sort="published_desc")
    flt_sel_any = SearchFilters(q="aa dance", title_mode="any", min_views=1_000_000, sort="published_desc")
    narrow = store._build_non_text_where(flt_sel_any)
    assert store._has_selective_range_filter(narrow.range_clauses, narrow.range_params) is True
    for flt in (flt_sel_single, flt_sel_any):
        _assert_parity(store, flt, page=1, page_size=36, max_results=10_000)
        _assert_parity(store, flt, page=2, page_size=36, max_results=10_000)
        _assert_parity(store, flt, page=1, page_size=36, max_results=50)
        _assert_parity(store, flt, page=1, page_size=36, max_results=49)

    # Non-selective: all 6,000 rows have published_at >= '2020-01-01'.
    flt_broad = SearchFilters(
        q="aa dance", title_mode="any", published_from="2020-01-01", sort="published_asc"
    )
    broad = store._build_non_text_where(flt_broad)
    assert store._has_selective_range_filter(broad.range_clauses, broad.range_params) is False
    _assert_parity(store, flt_broad, page=1, page_size=36, max_results=10_000)


@pytest.mark.parametrize("q", ["rare_no_hit", "dance"])
def test_combined_ranges_skip_the_intersection_probe(skewed_2k_conn: sqlite3.Connection, q: str) -> None:
    store = SearchStore(skewed_2k_conn)
    filters = SearchFilters(q=q, published_from="2020-01-01", min_views=4000)
    statements: list[str] = []
    skewed_2k_conn.set_trace_callback(statements.append)
    try:
        _assert_parity(store, filters, page=1, page_size=36)
    finally:
        skewed_2k_conn.set_trace_callback(None)
    # Two individually broad indexes may intersect only at the end of a long scan.
    assert not any("FROM movies m" in sql and "LIMIT 2000)" in sql for sql in statements)


def test_mixed_any_count_consistent_during_concurrent_index_refresh(tmp_path: Path) -> None:
    """Mixed-ANY count must read under one SQLite snapshot even if a writer refreshes FTS mid-count."""

    from search_iwara.storage.search_index import rebuild_all_indexes

    db_path = tmp_path / "concurrent_refresh.sqlite3"
    writer = connect(db_path)
    migrate(writer)
    writer.execute("BEGIN")
    writer.executemany(
        """
        INSERT INTO movies (
            id, source_site_id, oreno3d_url, title, published_at, view_count, favorite_count, status
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, 'active')
        """,
        (
            (i, i, f"https://oreno3d.com/movies/{i}", "aa", f"2026-01-01 00:00:{i:02d}", i, 0)
            for i in range(1, 11)
        ),
    )
    writer.execute("COMMIT")
    rebuild_all_indexes(writer)

    reader = connect(db_path, readonly=True)
    store = SearchStore(reader)
    flt = SearchFilters(q="aa dance", title_mode="any")
    fts = store._fts_spec(flt)
    assert fts is not None

    refreshed = False
    orig_stream_count = store._fts_stream_count

    def _stream_count_with_concurrent_refresh(
        table: str,
        match_expr: str,
        non_text_where: str,
        non_text_params: list[object],
        *,
        limit: int,
    ) -> int:
        nonlocal refreshed
        result = orig_stream_count(table, match_expr, non_text_where, non_text_params, limit=limit)
        if not refreshed:
            refreshed = True
            # Atomically move all 10 movies from short branch ("aa") to long branch ("dance").
            # True union size remains 10 both before and after this commit.
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE movies SET title = 'dance'")
            writer.execute("DELETE FROM movie_search_short")
            writer.execute("DELETE FROM movie_search")
            writer.executemany(
                "INSERT INTO movie_search (rowid, title, keywords) VALUES (?, 'dance', '')",
                ((i,) for i in range(1, 11)),
            )
            writer.execute("COMMIT")
        return result

    store._fts_stream_count = _stream_count_with_concurrent_refresh  # type: ignore[method-assign]

    # Must see consistent snapshot 1 (total=10, capped=False), never double-counted 20 -> (15, True).
    total_during, capped_during = store._bounded_count_fts(fts, "m.status = 'active'", [], max_results=15)
    assert refreshed is True
    assert (total_during, capped_during) == (10, False)
    assert not reader.in_transaction

    # Subsequent count sees snapshot 2 (0 in short, 10 in long) and still returns (10, False).
    total_after, capped_after = store._bounded_count_fts(fts, "m.status = 'active'", [], max_results=15)
    assert (total_after, capped_after) == (10, False)

    # Also verify _read_snapshot respects an already-open caller transaction.
    reader.execute("BEGIN")
    try:
        total_in_tx, capped_in_tx = store._bounded_count_fts(fts, "m.status = 'active'", [], max_results=15)
        assert (total_in_tx, capped_in_tx) == (10, False)
        assert reader.in_transaction
    finally:
        reader.execute("ROLLBACK")

    reader.close()
    writer.close()


def test_popular_required_tags_stream_count_in_relation_order(
    fts_conn: sqlite3.Connection,
) -> None:
    """Exercise the large-tag plan on a small fixture without changing its actual matches."""
    store = SearchStore(fts_conn)
    fts_conn.execute("SAVEPOINT large_tags")
    try:
        fts_conn.execute("UPDATE entity_stats SET movie_count = 30000 WHERE kind = 'tags'")
        filters = SearchFilters(tag_all=[1, 10, 1], tag_not=[3])
        statements: list[str] = []
        fts_conn.set_trace_callback(statements.append)
        try:
            for cap in (3, 10, 100):
                for page in (1, 2, 20):
                    _assert_parity(store, filters, page=page, page_size=3, max_results=cap)
        finally:
            fts_conn.set_trace_callback(None)
        [count, *_] = [sql for sql in statements if "FROM movie_tags driver CROSS JOIN movies m" in sql]
        plan = [r[3] for r in fts_conn.execute("EXPLAIN QUERY PLAN " + count)]
        assert any("idx_movie_tags_reverse" in step for step in plan), plan
        assert not any("TEMP B-TREE" in step for step in plan), plan
        for other in (
            SearchFilters(q="dance", tag_all=[1, 10], tag_not=[3]),
            SearchFilters(tag_all=[1, 10], min_views=100),
            SearchFilters(tag_all=[1, 10], tag_any=[1, 4], origin_not=[3]),
            SearchFilters(tag_all=[1, 999]),
            SearchFilters(tag_all=[1, 10], author_any=[1]),
        ):
            _assert_parity(store, other, page=2, page_size=3)
    finally:
        fts_conn.execute("ROLLBACK TO large_tags")
        fts_conn.execute("RELEASE large_tags")


def test_tag_count_falls_back_when_old_relations_outnumber_active_movies(
    fts_conn: sqlite3.Connection,
) -> None:
    store = SearchStore(fts_conn)
    fts_conn.execute("SAVEPOINT inactive_tags")
    try:
        # Qualify for the large-tag plan, but leave only the last 20 movies active.
        # Both tags retain more than 20 links, including older missing movies.
        fts_conn.execute("UPDATE entity_stats SET movie_count = 30000 WHERE kind = 'tags'")
        fts_conn.execute("UPDATE movies SET status = 'missing' WHERE source_site_id <= 140")
        statements: list[str] = []
        fts_conn.set_trace_callback(statements.append)
        try:
            _assert_parity(store, SearchFilters(tag_all=[1, 10]), page=2, page_size=1, max_results=3)
        finally:
            fts_conn.set_trace_callback(None)
        assert not any("FROM movie_tags driver CROSS JOIN movies m" in sql for sql in statements)
        probe = next(sql for sql in statements if "FROM movie_tags WHERE tag_id =" in sql and "OFFSET" in sql)
        plan = [row[3] for row in fts_conn.execute("EXPLAIN QUERY PLAN " + probe)]
        assert any("idx_movie_tags_reverse" in step for step in plan), plan
    finally:
        fts_conn.execute("ROLLBACK TO inactive_tags")
        fts_conn.execute("RELEASE inactive_tags")
