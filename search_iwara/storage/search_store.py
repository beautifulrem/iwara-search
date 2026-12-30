"""Read side: search, dynamic facets, detail, related movies and autocomplete."""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from typing import Any, Final

from ..models import (
    EntityKind,
    EntityLink,
    MovieCard,
    MovieDetailView,
    RankingRow,
    SearchFilters,
    SearchPage,
    TitleMode,
)
from ..utils import clean_text, escape_like, page_count, split_query_tokens
from .mappers import (
    CARD_COLUMNS,
    ENTITY_STATS_COLUMNS,
    ENTITY_STATS_JOIN,
    load_cards,
    load_relations,
    row_to_ranking,
)
from .search_index import is_cjk
from .sql import ENTITY_TABLES, SORT_CLAUSES, active_movie_count

MAX_QUERY_TOKENS: Final = 8
TRIGRAM_MIN_LENGTH: Final = 3
FACET_SAMPLE_CAP: Final = 2_000
RANGE_INDEX_SAMPLE_CAP: Final = 20_000
FACET_ORDER_KINDS: Final[tuple[EntityKind, ...]] = ("characters", "tags", "authors", "origins")
TAG_COUNT_MAX_CANDIDATES: Final = 100_000
FTS_HIGH_CARDINALITY_PROBE: Final = 2_000
FTS_EXISTS_MAX_WINDOW: Final = 720
FTS_EXISTS_PILOT_SCAN: Final = 64
FTS_EXISTS_PILOT_MIN_HITS: Final = 4
FTS_EXISTS_MIN_SCAN: Final = 448
FTS_EXISTS_MAX_SCAN: Final = 1_536
FTS_EXISTS_SCAN_MULTIPLIER: Final = 12


@dataclass(slots=True, frozen=True)
class _FtsSpec:
    """Parsed FTS5 query branches, ordered with ``movie_search_short`` first when present."""

    mode: TitleMode
    branches: tuple[tuple[str, str], ...]
    token_count: int


@dataclass(slots=True, frozen=True)
class _StructuredWhere:
    clauses: list[str]
    params: list[Any]
    has_selective_driver: bool
    range_clauses: list[str]
    range_params: list[Any]
    required_tag: tuple[int, int] | None  # clause index and internal tag ID


def _without_disjunctive_any(filters: SearchFilters, kind: EntityKind) -> SearchFilters | None:
    if kind == "characters" and filters.character_any:
        return replace(filters, character_any=[])
    if kind == "authors" and filters.author_any:
        return replace(filters, author_any=[])
    if kind == "origins" and filters.origin_any:
        return replace(filters, origin_any=[])
    return None


# filter field -> (entity kind, mode)
ENTITY_FILTERS: Final[tuple[tuple[str, EntityKind, str], ...]] = (
    ("author_any", "authors", "any"),
    ("author_not", "authors", "not"),
    ("origin_any", "origins", "any"),
    ("origin_not", "origins", "not"),
    ("character_any", "characters", "any"),
    ("character_not", "characters", "not"),
    ("tag_all", "tags", "all"),
    ("tag_any", "tags", "any"),
    ("tag_not", "tags", "not"),
)


def _movies_with_authors_sql(count: int) -> str:
    placeholders = ", ".join("?" * count)
    return (
        "SELECT m2.id FROM movies m2 JOIN authors e ON e.id = m2.author_id "
        f"WHERE e.source_site_id IN ({placeholders})"
    )


def uses_trigram(connection: sqlite3.Connection) -> bool:
    row = connection.execute("SELECT value FROM app_meta WHERE key = 'fts_tokenizer'").fetchone()
    return row is not None and row["value"] == "trigram"


def _fts_phrase(token: str) -> str:
    return '"' + token.replace('"', '""') + '"'


class SearchStore:
    def __init__(self, connection: sqlite3.Connection, *, trigram: bool | None = None) -> None:
        self.conn = connection
        self.trigram = uses_trigram(connection) if trigram is None else trigram

    # --- search ------------------------------------------------------------------------------

    def _text_clause(self, filters: SearchFilters) -> tuple[str | None, list[Any]]:
        """Route each token to an index; no query shape falls back to a table scan.

        * >= 3 characters: trigram FTS (substring match, any script);
        * 1-2 CJK characters: exact n-gram token in ``movie_search_short``;
        * 1-2 other characters: indexed word-prefix match in ``movie_search_short``.
        """

        tokens = split_query_tokens(filters.q)[:MAX_QUERY_TOKENS]
        if not tokens:
            return None, []
        joiner = " OR " if filters.title_mode == "any" else " AND "
        long_tokens = [t for t in tokens if len(t) >= TRIGRAM_MIN_LENGTH]
        short_tokens = [t for t in tokens if len(t) < TRIGRAM_MIN_LENGTH]
        parts: list[str] = []
        params: list[Any] = []
        if long_tokens and self.trigram:
            parts.append("m.id IN (SELECT rowid FROM movie_search WHERE movie_search MATCH ?)")
            params.append(joiner.join(_fts_phrase(token) for token in long_tokens))
        elif long_tokens:  # SQLite < 3.34: no trigram tokenizer, substring LIKE instead
            for token in long_tokens:
                parts.append(
                    "m.id IN (SELECT rowid FROM movie_search "
                    "WHERE title LIKE ? ESCAPE '\\' OR keywords LIKE ? ESCAPE '\\')"
                )
                like = f"%{escape_like(token)}%"
                params.extend((like, like))
        if short_tokens:
            parts.append("m.id IN (SELECT rowid FROM movie_search_short WHERE movie_search_short MATCH ?)")
            params.append(
                joiner.join(
                    _fts_phrase(token) if is_cjk(token) else _fts_phrase(token) + "*"
                    for token in short_tokens
                )
            )
        return "(" + joiner.join(parts) + ")", params

    def _entity_clause(self, kind: EntityKind, mode: str, ids: list[int]) -> tuple[list[str], list[Any]]:
        unique_ids = list(dict.fromkeys(ids))
        if kind == "authors":
            if mode == "all":
                if len(unique_ids) > 1:
                    return ["0"], []  # a movie has at most one author
                return [f"m.id IN ({_movies_with_authors_sql(1)})"], list(unique_ids)
            operator = "NOT IN" if mode == "not" else "IN"
            return [f"m.id {operator} ({_movies_with_authors_sql(len(unique_ids))})"], unique_ids

        table, join_table, column = ENTITY_TABLES[kind]
        ph = ", ".join("?" * len(unique_ids))
        entity_rows = self.conn.execute(
            f"SELECT e.id, COALESCE(s.movie_count, 0) FROM {table} e "
            f"LEFT JOIN entity_stats s ON s.kind = ? AND s.source_id = e.source_site_id "
            f"WHERE e.source_site_id IN ({ph})",
            (kind, *unique_ids),
        ).fetchall()

        if mode == "all":
            if len(entity_rows) < len(unique_ids):
                return ["0"], []
            # Drive from the rarest required entity; probe remaining ones via PK EXISTS.
            ordered = sorted(((int(r[0]), int(r[1])) for r in entity_rows), key=lambda pair: pair[1])
            first_id, first_count = ordered[0]
            clauses: list[str] = []
            out_params: list[Any] = []
            if first_count <= 25_000:
                clauses.append(f"m.id IN (SELECT rel.movie_id FROM {join_table} rel WHERE rel.{column} = ?)")
            else:
                clauses.append(
                    f"EXISTS (SELECT 1 FROM {join_table} rel WHERE rel.movie_id = m.id AND rel.{column} = ?)"
                )
            out_params.append(first_id)
            for other_id, _ in ordered[1:]:
                clauses.append(
                    f"EXISTS (SELECT 1 FROM {join_table} rel WHERE rel.movie_id = m.id AND rel.{column} = ?)"
                )
                out_params.append(other_id)
            return clauses, out_params

        if not entity_rows:
            return (["0"], []) if mode == "any" else ([], [])
        internal_ids = [int(r[0]) for r in entity_rows]
        est_links = sum(int(r[1]) for r in entity_rows)
        int_ph = ", ".join("?" * len(internal_ids))
        if est_links > 25_000:
            prefix = "NOT EXISTS" if mode == "not" else "EXISTS"
            sql = (
                f"{prefix} (SELECT 1 FROM {join_table} rel "
                f"WHERE rel.movie_id = m.id AND rel.{column} IN ({int_ph}))"
            )
            return [sql], internal_ids
        operator = "NOT IN" if mode == "not" else "IN"
        sql = f"m.id {operator} (SELECT rel.movie_id FROM {join_table} rel WHERE rel.{column} IN ({int_ph}))"
        return [sql], internal_ids

    def _fts_spec(self, filters: SearchFilters) -> _FtsSpec | None:
        """Return FTS5 branches when the text query is pure FTS5 (trigram mode), else ``None``."""

        if not self.trigram:
            return None
        tokens = split_query_tokens(filters.q)[:MAX_QUERY_TOKENS]
        if not tokens:
            return None
        joiner = " OR " if filters.title_mode == "any" else " AND "
        long_tokens = [t for t in tokens if len(t) >= TRIGRAM_MIN_LENGTH]
        short_tokens = [t for t in tokens if len(t) < TRIGRAM_MIN_LENGTH]
        branches: list[tuple[str, str]] = []
        if short_tokens:
            short_match = joiner.join(
                _fts_phrase(token) if is_cjk(token) else _fts_phrase(token) + "*" for token in short_tokens
            )
            branches.append(("movie_search_short", short_match))
        if long_tokens:
            long_match = joiner.join(_fts_phrase(token) for token in long_tokens)
            branches.append(("movie_search", long_match))
        return _FtsSpec(mode=filters.title_mode, branches=tuple(branches), token_count=len(tokens))

    def _fts_probe_count(self, table: str, match_expr: str, limit: int) -> int:
        return int(
            self.conn.execute(
                f"SELECT COUNT(*) FROM (SELECT 1 FROM {table} WHERE {table} MATCH ? LIMIT ?)",
                (match_expr, limit),
            ).fetchone()[0]
        )

    def _fts_is_high_cardinality(self, fts: _FtsSpec) -> bool:
        if fts.mode == "all" and fts.token_count > 1:
            return False
        for table, match_expr in fts.branches:
            if (
                self._fts_probe_count(table, match_expr, FTS_HIGH_CARDINALITY_PROBE)
                >= FTS_HIGH_CARDINALITY_PROBE
            ):
                return True
        return False

    @staticmethod
    def _fts_exists_clause(fts: _FtsSpec) -> tuple[str, list[Any]]:
        joiner = " OR " if fts.mode == "any" else " AND "
        parts = [
            f"EXISTS (SELECT 1 FROM {table} WHERE {table} MATCH ? AND rowid = m.id)"
            for table, _ in fts.branches
        ]
        params: list[Any] = [match_expr for _, match_expr in fts.branches]
        return "(" + joiner.join(parts) + ")", params

    def _build_non_text_where(self, filters: SearchFilters) -> _StructuredWhere:
        clauses = ["m.status = 'active'"]
        params: list[Any] = []
        has_selective_driver = False
        required_tag = None
        indexed_range_clauses: list[str] = []
        indexed_range_params: list[Any] = []

        for field_name, kind, mode in ENTITY_FILTERS:
            ids: list[int] = getattr(filters, field_name)
            if ids:
                extra_clauses, extra_params = self._entity_clause(kind, mode, ids)
                if mode != "not" and any(c == "0" or c.startswith("m.id IN (") for c in extra_clauses):
                    has_selective_driver = True
                if field_name == "tag_all" and len(extra_clauses) > 1:
                    # _entity_clause puts the least frequent required tag first.
                    required_tag = (len(clauses), int(extra_params[0]))
                clauses.extend(extra_clauses)
                params.extend(extra_params)

        if filters.published_from:
            clauses.append("m.published_at >= ?")
            params.append(filters.published_from)
            indexed_range_clauses.append("m.published_at >= ?")
            indexed_range_params.append(filters.published_from)
        if filters.published_to:
            clauses.append("m.published_at < date(?, '+1 day')")
            params.append(filters.published_to)
            indexed_range_clauses.append("m.published_at < date(?, '+1 day')")
            indexed_range_params.append(filters.published_to)
        for column, low, high in (
            ("view_count", filters.min_views, filters.max_views),
            ("favorite_count", filters.min_favorites, filters.max_favorites),
        ):
            if low is not None:
                if low > 0:
                    clauses.append(f"m.{column} >= ?")
                    indexed_range_clauses.append(f"m.{column} >= ?")
                    indexed_range_params.append(low)
                else:
                    clauses.append(f"COALESCE(m.{column}, 0) >= ?")
                params.append(low)
            if high is not None:
                clauses.append(f"COALESCE(m.{column}, 0) <= ?")
                params.append(high)
        return _StructuredWhere(
            clauses,
            params,
            has_selective_driver,
            indexed_range_clauses,
            indexed_range_params,
            required_tag,
        )

    def _has_selective_range_filter(
        self, indexed_range_clauses: list[str], indexed_range_params: list[Any]
    ) -> bool:
        if not indexed_range_clauses:
            return False
        # LIMIT bounds the size of a single index range, not the work needed
        # to intersect multiple ranges. Leave those queries to the baseline plan.
        if len(indexed_range_clauses) > 1:
            return True
        range_where = " AND ".join(["m.status = 'active'", *indexed_range_clauses])
        count = int(
            self.conn.execute(
                f"SELECT COUNT(*) FROM (SELECT 1 FROM movies m WHERE {range_where} LIMIT ?)",
                [*indexed_range_params, FTS_HIGH_CARDINALITY_PROBE],
            ).fetchone()[0]
        )
        return count < FTS_HIGH_CARDINALITY_PROBE

    @contextmanager
    def _read_snapshot(self) -> Iterator[None]:
        """Pin multi-statement reads to one SQLite snapshot without nesting transactions."""

        if self.conn.in_transaction:
            yield
            return
        self.conn.execute("BEGIN")
        try:
            yield
        finally:
            self.conn.execute("ROLLBACK")

    def build_where(self, filters: SearchFilters) -> tuple[str, list[Any]]:
        structured = self._build_non_text_where(filters)
        non_text_clauses, non_text_params = structured.clauses, structured.params
        text_clause, text_params = self._text_clause(filters)
        if text_clause:
            clauses = [non_text_clauses[0], text_clause, *non_text_clauses[1:]]
            params = [*text_params, *non_text_params]
        else:
            clauses = non_text_clauses
            params = non_text_params
        return " AND ".join(clauses), params

    def _fetch_page_ids(
        self, where_sql: str, params: list[Any], *, sort_sql: str, page: int, page_size: int
    ) -> list[int]:
        return [
            int(r[0])
            for r in self.conn.execute(
                f"""
                SELECT m.id
                FROM movies m
                WHERE {where_sql}
                ORDER BY {sort_sql}
                LIMIT ? OFFSET ?
                """,
                [*params, page_size, (page - 1) * page_size],
            ).fetchall()
        ]

    def _fetch_page_ids_fts_bounded(
        self,
        fts: _FtsSpec,
        non_text_where: str,
        non_text_params: list[Any],
        *,
        sort_sql: str,
        page: int,
        page_size: int,
    ) -> list[int] | None:
        """Scan a bounded prefix of the covering sort index with correlated FTS ``EXISTS``.

        Returns the exact page IDs if ``offset + page_size`` matches are found within the scan
        budget, or ``None`` if the leading sort window is sparse so the caller can fall back to
        the ``IN`` plan.
        """

        offset = (page - 1) * page_size
        needed = offset + page_size
        exists_clause, exists_params = self._fts_exists_clause(fts)
        budget = min(
            max(needed * FTS_EXISTS_SCAN_MULTIPLIER, FTS_EXISTS_MIN_SCAN),
            FTS_EXISTS_MAX_SCAN,
        )
        # Keep ORDER BY on the query we consume. Project misses as NULL so LIMIT
        # bounds candidates examined, even when all matches are at the far end.
        sql = f"""
            SELECT CASE WHEN {non_text_where} AND {exists_clause} THEN m.id END
            FROM movies m
            WHERE m.status = 'active'
            ORDER BY {sort_sql}
            LIMIT ?
        """
        matched: list[int] = []
        with closing(self.conn.execute(sql, [*non_text_params, *exists_params, budget])) as rows:
            for scanned, row in enumerate(rows, 1):
                if row[0] is not None:
                    matched.append(int(row[0]))
                    if len(matched) == needed:
                        return matched[offset:]
                if scanned == FTS_EXISTS_PILOT_SCAN and len(matched) < FTS_EXISTS_PILOT_MIN_HITS:
                    return None
        return None

    def _tag_count_fits_budget(self, tag_id: int) -> bool:
        # entity_stats counts active movies, but the reverse index also contains
        # missing and suppressed ones. Probe only that covering index before
        # driving a join with more candidates than the active-movie scan.
        budget = min(active_movie_count(self.conn), TAG_COUNT_MAX_CANDIDATES)
        excess = self.conn.execute(
            "SELECT 1 FROM movie_tags WHERE tag_id = ? LIMIT 1 OFFSET ?", (tag_id, budget)
        ).fetchone()
        return excess is None

    def _bounded_count(
        self, where_sql: str, params: list[Any], *, max_results: int, tag_driver: bool = False
    ) -> tuple[int, bool]:
        if where_sql == "m.status = 'active'" and not params:
            raw_total = active_movie_count(self.conn)
        else:
            source = (
                "movie_tags driver CROSS JOIN movies m ON m.id = driver.movie_id"
                if tag_driver
                else "movies m"
            )
            raw_total = int(
                self.conn.execute(
                    f"SELECT COUNT(*) FROM (SELECT 1 FROM {source} WHERE {where_sql} LIMIT ?)",
                    [*params, max_results + 1],
                ).fetchone()[0]
            )
        capped = raw_total > max_results
        return min(raw_total, max_results), capped

    def _fts_stream_count(
        self,
        table: str,
        match_expr: str,
        non_text_where: str,
        non_text_params: list[Any],
        *,
        limit: int,
    ) -> int:
        return int(
            self.conn.execute(
                f"""
                SELECT COUNT(*) FROM (
                    SELECT 1
                    FROM {table} f
                    CROSS JOIN movies m ON m.id = f.rowid
                    WHERE f.{table} MATCH ? AND {non_text_where}
                    LIMIT ?
                )
                """,
                [match_expr, *non_text_params, limit],
            ).fetchone()[0]
        )

    def _bounded_count_fts(
        self,
        fts: _FtsSpec,
        non_text_where: str,
        non_text_params: list[Any],
        *,
        max_results: int,
    ) -> tuple[int, bool]:
        limit = max_results + 1
        if len(fts.branches) == 1:
            table, match_expr = fts.branches[0]
            raw_total = self._fts_stream_count(
                table, match_expr, non_text_where, non_text_params, limit=limit
            )
            return min(raw_total, max_results), raw_total > max_results

        (short_table, short_match), (long_table, long_match) = fts.branches
        with self._read_snapshot():
            c1 = self._fts_stream_count(
                short_table, short_match, non_text_where, non_text_params, limit=limit
            )
            if c1 > max_results:
                return max_results, True
            if c1 == 0:
                c2 = self._fts_stream_count(
                    long_table, long_match, non_text_where, non_text_params, limit=limit
                )
                return min(c2, max_results), c2 > max_results
            raw_total = int(
                self.conn.execute(
                    f"""
                    SELECT COUNT(*) FROM (
                        SELECT rowid FROM (
                            SELECT f.rowid AS rowid
                            FROM {short_table} f
                            CROSS JOIN movies m ON m.id = f.rowid
                            WHERE f.{short_table} MATCH ? AND {non_text_where}
                            LIMIT ?
                        )
                        UNION
                        SELECT rowid FROM (
                            SELECT f.rowid AS rowid
                            FROM {long_table} f
                            CROSS JOIN movies m ON m.id = f.rowid
                            WHERE f.{long_table} MATCH ? AND {non_text_where}
                            LIMIT ?
                        )
                        LIMIT ?
                    )
                    """,
                    [short_match, *non_text_params, limit, long_match, *non_text_params, limit, limit],
                ).fetchone()[0]
            )
        return min(raw_total, max_results), raw_total > max_results

    def _hydrate_cards(self, page_ids: list[int]) -> list[MovieCard]:
        if not page_ids:
            return []
        id_ph = ", ".join("?" * len(page_ids))
        fetched = {
            int(r["id"]): r
            for r in self.conn.execute(
                f"""
                SELECT {CARD_COLUMNS}
                FROM movies m LEFT JOIN authors a ON a.id = m.author_id
                WHERE m.id IN ({id_ph})
                """,
                page_ids,
            ).fetchall()
        }
        rows = [fetched[mid] for mid in page_ids if mid in fetched]
        return load_cards(self.conn, rows, with_tags=True)

    def search(self, filters: SearchFilters, *, page: int, page_size: int, max_results: int) -> SearchPage:
        """One page of results. Counting stops at ``max_results`` and is skipped when page 1 < page_size."""

        structured = self._build_non_text_where(filters)
        non_text_clauses, non_text_params = structured.clauses, structured.params
        non_text_where = " AND ".join(non_text_clauses)
        text_clause, text_params = self._text_clause(filters)
        if text_clause:
            where_sql = " AND ".join([non_text_clauses[0], text_clause, *non_text_clauses[1:]])
            params = [*text_params, *non_text_params]
        else:
            where_sql = non_text_where
            params = non_text_params

        fts = self._fts_spec(filters) if not structured.has_selective_driver else None
        if fts is not None and self._has_selective_range_filter(
            structured.range_clauses, structured.range_params
        ):
            fts = None
        sort_sql = SORT_CLAUSES[filters.sort]
        requested_page = max(page, 1)

        def fetch_page(target_page: int) -> list[int]:
            if (
                fts is not None
                and target_page * page_size <= FTS_EXISTS_MAX_WINDOW
                and self._fts_is_high_cardinality(fts)
            ):
                bounded = self._fetch_page_ids_fts_bounded(
                    fts,
                    non_text_where,
                    non_text_params,
                    sort_sql=sort_sql,
                    page=target_page,
                    page_size=page_size,
                )
                if bounded is not None:
                    return bounded
            return self._fetch_page_ids(
                where_sql, params, sort_sql=sort_sql, page=target_page, page_size=page_size
            )

        def count_matches() -> tuple[int, bool]:
            if (
                structured.required_tag is not None
                and not text_clause
                and not structured.has_selective_driver
                and not structured.range_clauses
            ):
                # Counting needs no display order. Stream the required tag's unique
                # movie IDs from the reverse index, avoiding random probes in hot-score order.
                clause_index, tag_id = structured.required_tag
                if self._tag_count_fits_budget(tag_id):
                    count_clauses = non_text_clauses.copy()
                    count_clauses[clause_index] = "driver.tag_id = ?"
                    return self._bounded_count(
                        " AND ".join(count_clauses), params, max_results=max_results, tag_driver=True
                    )
            if fts is None or (len(fts.branches) == 2 and fts.mode == "all"):
                return self._bounded_count(where_sql, params, max_results=max_results)
            return self._bounded_count_fts(fts, non_text_where, non_text_params, max_results=max_results)

        if requested_page == 1 and params:
            page_ids = fetch_page(1)
            if len(page_ids) < page_size and len(page_ids) <= max_results:
                total, capped, pages, actual_page = len(page_ids), False, 1, 1
            else:
                total, capped = count_matches()
                pages = page_count(total, page_size)
                actual_page = 1
                if len(page_ids) > total:
                    page_ids = page_ids[:total]
        else:
            total, capped = count_matches()
            pages = page_count(total, page_size)
            actual_page = min(requested_page, pages)
            page_ids = fetch_page(actual_page)

        return SearchPage(
            items=self._hydrate_cards(page_ids),
            total=total,
            total_is_capped=capped,
            page=actual_page,
            page_count=pages,
        )

    # --- dynamic facets ----------------------------------------------------------------------

    @staticmethod
    def _single_numeric_range_index(filters: SearchFilters) -> tuple[str, str, int] | None:
        if filters.sort not in ("published_desc", "published_asc"):
            return None
        if split_query_tokens(filters.q):
            return None
        if filters.published_from or filters.published_to:
            return None
        if filters.max_favorites is not None or filters.max_views is not None:
            return None
        if any(getattr(filters, field_name) for field_name, _, _ in ENTITY_FILTERS):
            return None
        if filters.min_favorites is not None and filters.min_favorites > 0 and filters.min_views is None:
            return "idx_movies_favorites", "favorite_count", filters.min_favorites
        if filters.min_views is not None and filters.min_views > 0 and filters.min_favorites is None:
            return "idx_movies_views", "view_count", filters.min_views
        return None

    def _sample_facet_matches_range_index(
        self,
        filters: SearchFilters,
        *,
        sample_cap: int,
        index_name: str,
        column: str,
        threshold: int,
    ) -> tuple[list[int], Counter[int], bool] | None:
        direction = "ASC" if filters.sort == "published_asc" else "DESC"
        with self._read_snapshot():
            probe_count = int(
                self.conn.execute(
                    f"""
                    SELECT COUNT(*) FROM (
                        SELECT 1
                        FROM movies INDEXED BY {index_name}
                        WHERE status = 'active' AND {column} >= ?
                        LIMIT ?
                    )
                    """,
                    (threshold, RANGE_INDEX_SAMPLE_CAP),
                ).fetchone()[0]
            )
            if probe_count == 0:
                return [], Counter(), False
            if probe_count >= RANGE_INDEX_SAMPLE_CAP:
                return None
            matched = self.conn.execute(
                f"""
                WITH top_ids AS (
                    SELECT id, published_at, source_site_id
                    FROM movies INDEXED BY {index_name}
                    WHERE status = 'active' AND {column} >= ?
                    ORDER BY published_at {direction}, source_site_id {direction}
                    LIMIT ?
                )
                SELECT m.id, m.author_id
                FROM top_ids
                JOIN movies m ON m.id = top_ids.id
                ORDER BY top_ids.published_at {direction}, top_ids.source_site_id {direction}
                """,
                (threshold, sample_cap + 1),
            ).fetchall()
        sampled = len(matched) > sample_cap
        matched = matched[:sample_cap]
        movie_ids = [int(r[0]) for r in matched]
        author_counts = Counter(int(r[1]) for r in matched if r[1] is not None)
        return movie_ids, author_counts, sampled

    def _sample_facet_matches(
        self, filters: SearchFilters, *, sample_cap: int
    ) -> tuple[list[int], Counter[int], bool]:
        range_spec = self._single_numeric_range_index(filters)
        if range_spec is not None:
            index_name, column, threshold = range_spec
            fast = self._sample_facet_matches_range_index(
                filters,
                sample_cap=sample_cap,
                index_name=index_name,
                column=column,
                threshold=threshold,
            )
            if fast is not None:
                return fast
        where_sql, params = self.build_where(filters)
        sort_sql = SORT_CLAUSES[filters.sort]
        matched = self.conn.execute(
            f"SELECT m.id, m.author_id FROM movies m WHERE {where_sql} ORDER BY {sort_sql} LIMIT ?",
            [*params, sample_cap + 1],
        ).fetchall()
        sampled = len(matched) > sample_cap
        matched = matched[:sample_cap]
        movie_ids = [int(r[0]) for r in matched]
        author_counts = Counter(int(r[1]) for r in matched if r[1] is not None)
        return movie_ids, author_counts, sampled

    def facet_counts(
        self,
        filters: SearchFilters,
        *,
        limit: int = 5,
        pinned: Mapping[EntityKind, Sequence[int]] | None = None,
        sample_cap: int = FACET_SAMPLE_CAP,
    ) -> tuple[dict[EntityKind, list[RankingRow]], bool]:
        """Compute entity counts over matching movies (bounded to ``sample_cap`` for O(1) tail latency).

        Disjunctive ``ANY`` dimensions (authors, characters, origins) omit their own ``*_any``
        selection so sibling union candidates remain selectable alongside the active filter.
        """

        base_ids, base_authors, is_sampled = self._sample_facet_matches(filters, sample_cap=sample_cap)
        result: dict[EntityKind, list[RankingRow]] = {}
        for kind in FACET_ORDER_KINDS:
            alt_filters = _without_disjunctive_any(filters, kind)
            if alt_filters is not None:
                kind_ids, kind_authors, kind_sampled = self._sample_facet_matches(
                    alt_filters, sample_cap=sample_cap
                )
                is_sampled = is_sampled or kind_sampled
            else:
                kind_ids, kind_authors = base_ids, base_authors
            pinned_ids = list(dict.fromkeys((pinned or {}).get(kind, ())))
            result[kind] = self._facet_kind_rows(
                kind,
                movie_ids=kind_ids,
                author_counts=kind_authors,
                pinned_source_ids=pinned_ids,
                limit=limit,
            )
        return result, is_sampled

    def _load_pinned_facet_rows(
        self,
        kind: EntityKind,
        *,
        movie_ids: list[int],
        author_counts: Counter[int],
        pinned_source_ids: list[int],
    ) -> tuple[list[RankingRow], set[int]]:
        if not pinned_source_ids:
            return [], set()
        table, join_table, column = ENTITY_TABLES[kind]
        pin_ph = ", ".join("?" * len(pinned_source_ids))
        meta_rows = self.conn.execute(
            f"""
            SELECT e.id AS internal_id, e.source_site_id AS source_id, e.name,
                   {ENTITY_STATS_COLUMNS}
            FROM {table} e
            {ENTITY_STATS_JOIN}
            WHERE e.source_site_id IN ({pin_ph})
            """,
            (kind, *pinned_source_ids),
        ).fetchall()
        by_source = {int(r["source_id"]): r for r in meta_rows}
        internal_counts: dict[int, int] = {}
        if movie_ids and meta_rows:
            if kind == "authors":
                internal_counts = {
                    int(r["internal_id"]): author_counts.get(int(r["internal_id"]), 0) for r in meta_rows
                }
            else:
                id_ph = ", ".join("?" * len(movie_ids))
                int_ids = [int(r["internal_id"]) for r in meta_rows]
                int_ph = ", ".join("?" * len(int_ids))
                for crow in self.conn.execute(
                    f"SELECT {column}, COUNT(*) FROM {join_table} "
                    f"WHERE {column} IN ({int_ph}) AND movie_id IN ({id_ph}) GROUP BY {column}",
                    [*int_ids, *movie_ids],
                ):
                    internal_counts[int(crow[0])] = int(crow[1])

        pinned_rows: list[RankingRow] = []
        seen_source_ids: set[int] = set()
        for sid in pinned_source_ids:
            mrow = by_source.get(sid)
            if mrow is None:
                continue
            seen_source_ids.add(sid)
            pinned_rows.append(
                row_to_ranking(
                    mrow,
                    kind=kind,
                    movie_count=internal_counts.get(int(mrow["internal_id"]), 0),
                )
            )
        return pinned_rows, seen_source_ids

    def _facet_kind_rows(
        self,
        kind: EntityKind,
        *,
        movie_ids: list[int],
        author_counts: Counter[int],
        pinned_source_ids: list[int],
        limit: int,
    ) -> list[RankingRow]:
        table, join_table, column = ENTITY_TABLES[kind]
        pinned_rows, seen_source_ids = self._load_pinned_facet_rows(
            kind,
            movie_ids=movie_ids,
            author_counts=author_counts,
            pinned_source_ids=pinned_source_ids,
        )
        if not movie_ids:
            return pinned_rows[: max(limit, len(pinned_rows))]

        top_candidates: list[RankingRow] = []
        fetch_limit = limit + len(seen_source_ids)
        if kind == "authors":
            if author_counts:
                top_internal = [aid for aid, _ in author_counts.most_common(fetch_limit * 2)]
                a_ph = ", ".join("?" * len(top_internal))
                arows = self.conn.execute(
                    f"""
                    SELECT e.id AS internal_id, e.source_site_id AS source_id, e.name,
                           {ENTITY_STATS_COLUMNS}
                    FROM authors e
                    {ENTITY_STATS_JOIN}
                    WHERE e.id IN ({a_ph})
                    """,
                    ("authors", *top_internal),
                ).fetchall()
                scored_authors = sorted(
                    arows,
                    key=lambda r: (
                        -author_counts[int(r["internal_id"])],
                        -int(r["popularity"]),
                        str(r["name"]),
                    ),
                )
                for r in scored_authors:
                    sid = int(r["source_id"])
                    if sid in seen_source_ids:
                        continue
                    top_candidates.append(
                        row_to_ranking(
                            r,
                            kind="authors",
                            movie_count=author_counts[int(r["internal_id"])],
                        )
                    )
        else:
            id_ph = ", ".join("?" * len(movie_ids))
            crows = self.conn.execute(
                f"""
                WITH counts AS (
                    SELECT rel.{column} AS entity_id, COUNT(*) AS cnt
                    FROM {join_table} rel
                    WHERE rel.movie_id IN ({id_ph})
                    GROUP BY rel.{column}
                )
                SELECT e.source_site_id AS source_id, e.name, counts.cnt AS cnt,
                       {ENTITY_STATS_COLUMNS}
                FROM counts
                JOIN {table} e ON e.id = counts.entity_id
                {ENTITY_STATS_JOIN}
                ORDER BY counts.cnt DESC, popularity DESC, e.name ASC
                LIMIT ?
                """,
                (*movie_ids, kind, fetch_limit),
            ).fetchall()
            for r in crows:
                sid = int(r["source_id"])
                if sid in seen_source_ids:
                    continue
                top_candidates.append(row_to_ranking(r, kind=kind, movie_count=int(r["cnt"])))

        remaining = max(0, limit - len(pinned_rows))
        return pinned_rows + top_candidates[:remaining]

    # --- cards & detail ----------------------------------------------------------------------

    def get_movie(self, source_site_id: int) -> MovieDetailView | None:
        row = self.conn.execute(
            f"""
            SELECT {CARD_COLUMNS}, m.oreno3d_url, m.external_video_url, m.author_comment, m.status,
                   m.detail_fetched_at
            FROM movies m LEFT JOIN authors a ON a.id = m.author_id
            WHERE m.source_site_id = ? AND m.status != 'suppressed'
            """,
            (source_site_id,),
        ).fetchone()
        if row is None:
            return None
        movie_id = int(row["id"])
        relations = {
            kind: load_relations(self.conn, kind, [movie_id]).get(movie_id, ())
            for kind in ("tags", "origins", "characters")
        }
        card = load_cards(self.conn, [row])[0]
        return MovieDetailView(
            card=card,
            oreno3d_url=str(row["oreno3d_url"]),
            external_video_url=row["external_video_url"],
            author_comment=row["author_comment"],
            status="missing" if row["status"] == "missing" else "active",
            detail_fetched_at=row["detail_fetched_at"],
            tags=relations["tags"],
            origins=relations["origins"],
            characters=relations["characters"],
        )

    def related_movies(self, source_site_id: int, *, limit: int = 12) -> list[MovieCard]:
        """Weighted neighbours: same author +10, shared character/origin +5 each, shared tag +1.

        Works for both ``active`` and ``missing`` source movies (only ``active`` candidates are
        returned) so archived pages still recommend watchable works. ``MATERIALIZED`` + ``CROSS JOIN``
        pins SQLite's join order from the single source movie outward without scanning ``movies``.
        """

        fanout_cap = max(100, active_movie_count(self.conn) // 20)
        weights: tuple[tuple[EntityKind, int], ...] = (("characters", 5), ("origins", 5), ("tags", 1))
        branches = []
        for kind, weight in weights:
            table, join_table, column = ENTITY_TABLES[kind]
            branches.append(
                f"""
                SELECT o.movie_id, {weight}
                FROM src
                CROSS JOIN {join_table} s ON s.movie_id = src.id
                CROSS JOIN {table} e ON e.id = s.{column}
                LEFT JOIN entity_stats es ON es.kind = '{kind}' AND es.source_id = e.source_site_id
                CROSS JOIN {join_table} o ON o.{column} = s.{column}
                WHERE o.movie_id != src.id AND COALESCE(es.movie_count, 0) <= src.fanout_cap
                """
            )
        rows = self.conn.execute(
            f"""
            WITH src AS MATERIALIZED (
                SELECT id, author_id, ? AS fanout_cap
                FROM movies
                WHERE source_site_id = ? AND status != 'suppressed'
            ),
            weighted(movie_id, weight) AS (
                SELECT m.id, 10
                FROM src
                CROSS JOIN movies m ON m.author_id = src.author_id AND m.status = 'active'
                WHERE m.id != src.id
                UNION ALL {" UNION ALL ".join(branches)}
            ),
            scored AS (
                SELECT movie_id, SUM(weight) AS score FROM weighted GROUP BY movie_id
            )
            SELECT {CARD_COLUMNS}
            FROM scored s
            CROSS JOIN movies m ON m.id = s.movie_id
            LEFT JOIN authors a ON a.id = m.author_id
            WHERE m.status = 'active'
            ORDER BY s.score DESC, m.popularity DESC, m.source_site_id DESC
            LIMIT ?
            """,
            (fanout_cap, source_site_id, limit),
        ).fetchall()
        return load_cards(self.conn, rows, with_tags=True)

    # --- entities ----------------------------------------------------------------------------

    def autocomplete_with_counts(
        self, kind: EntityKind, query: str, *, limit: int = 10
    ) -> list[tuple[EntityLink, int]]:
        table = ENTITY_TABLES[kind][0]
        cleaned = clean_text(query)
        if not cleaned:
            rows = self.conn.execute(
                "SELECT source_id AS id, name, movie_count FROM entity_stats WHERE kind = ? "
                "ORDER BY popularity DESC, name LIMIT ?",
                (kind, limit),
            ).fetchall()
        else:
            like = f"%{escape_like(cleaned)}%"
            rows = self.conn.execute(
                f"""
                SELECT e.source_site_id AS id, e.name, COALESCE(s.movie_count, 0) AS movie_count
                FROM {table} e
                LEFT JOIN entity_stats s ON s.kind = ? AND s.source_id = e.source_site_id
                WHERE e.name LIKE ? ESCAPE '\\'
                ORDER BY INSTR(LOWER(e.name), LOWER(?)) = 1 DESC, COALESCE(s.popularity, 0) DESC, e.name
                LIMIT ?
                """,
                (kind, like, cleaned, limit),
            ).fetchall()
        return [(EntityLink(int(row["id"]), str(row["name"])), int(row["movie_count"])) for row in rows]

    def autocomplete(self, kind: EntityKind, query: str, *, limit: int = 10) -> list[EntityLink]:
        return [item for item, _ in self.autocomplete_with_counts(kind, query, limit=limit)]

    def resolve_entity_names(
        self, kind: EntityKind, raw_text: str, *, limit: int = 5
    ) -> tuple[list[int], list[str]]:
        """Resolve comma-separated entity names (or numeric IDs) typed without JS selection."""

        table = ENTITY_TABLES[kind][0]
        phrases = [clean_text(part) for part in raw_text.replace("，", ",").replace("、", ",").split(",")]
        phrases = [part for part in phrases if part][:limit]
        matched: list[int] = []
        unmatched: list[str] = []
        seen: set[int] = set()
        for phrase in phrases:
            if phrase.isascii() and phrase.isdigit():
                candidate_id = int(phrase)
                exists = self.conn.execute(
                    f"SELECT source_site_id FROM {table} WHERE source_site_id = ?",
                    (candidate_id,),
                ).fetchone()
                if exists is not None:
                    if candidate_id not in seen:
                        seen.add(candidate_id)
                        matched.append(candidate_id)
                    continue
            like = f"%{escape_like(phrase)}%"
            row = self.conn.execute(
                f"""
                SELECT e.source_site_id AS id
                FROM {table} e
                LEFT JOIN entity_stats s ON s.kind = ? AND s.source_id = e.source_site_id
                WHERE e.name LIKE ? ESCAPE '\\'
                ORDER BY LOWER(e.name) = LOWER(?) DESC,
                         INSTR(LOWER(e.name), LOWER(?)) = 1 DESC,
                         COALESCE(s.popularity, 0) DESC,
                         e.source_site_id
                LIMIT 1
                """,
                (kind, like, phrase, phrase),
            ).fetchone()
            if row is None:
                unmatched.append(phrase)
            else:
                entity_id = int(row["id"])
                if entity_id not in seen:
                    seen.add(entity_id)
                    matched.append(entity_id)
        return matched, unmatched

    def resolve_entities(self, kind: EntityKind, source_ids: list[int]) -> list[EntityLink]:
        if not source_ids:
            return []
        table = ENTITY_TABLES[kind][0]
        placeholders = ", ".join("?" * len(source_ids))
        rows = self.conn.execute(
            f"SELECT source_site_id, name FROM {table} WHERE source_site_id IN ({placeholders})",
            source_ids,
        ).fetchall()
        lookup = {int(row["source_site_id"]): str(row["name"]) for row in rows}
        return [EntityLink(item, lookup[item]) for item in source_ids if item in lookup]
