"""Full-text index maintenance: a trigram document and a short-token document per movie.

* ``movie_search`` (FTS5 ``trigram``) serves substring queries of three or more characters.
* ``movie_search_short`` (FTS5 ``unicode61`` with 1- and 2-character prefix indexes) serves
  the short queries trigrams cannot: every CJK unigram and bigram is stored as its own token
  (so "水着" or "夏" are exact index lookups), and the original words are stored too, so a
  one- or two-letter Latin query ("mm", "3d") becomes an indexed *word-prefix* match
  ("mm" -> "MMD") instead of a table scan.

On SQLite >= 3.43 with trigram support, both tables omit shadow ``%_content`` storage via
``content='', contentless_delete=1`` (and ``detail=none`` on ``movie_search_short``), cutting
FTS disk usage by more than half while retaining ``DELETE``, ``optimize`` and ``integrity-check``.
Only ``status = 'active'`` movies are indexed.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, Literal

from .connection import contentless_delete_supported, trigram_supported
from .sql import SEARCH_DOCUMENT_SELECT

# Hiragana, Katakana (+ phonetic ext.), CJK Ext-A, CJK Unified, Compatibility, Hangul syllables.
_CJK_CHARS: Final = r"\u3040-\u30ff\u31f0-\u31ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af"
CJK_RUN_RE: Final = re.compile(rf"[{_CJK_CHARS}]+")
# Overlapping 2-char boundary pairs between CJK and non-CJK word chars ("M字", "ドM", "第1", "1話").
MIXED_BIGRAM_RE: Final = re.compile(
    rf"(?=([{_CJK_CHARS}][^\W_{_CJK_CHARS}]|[^\W_{_CJK_CHARS}][{_CJK_CHARS}]))"
)
STREAM_BATCH_SIZE: Final = 5_000


def is_cjk(text: str) -> bool:
    return CJK_RUN_RE.fullmatch(text) is not None


def cjk_grams(text: str) -> str:
    """Space-separated, de-duplicated unigrams and bigrams of every CJK run in ``text``."""

    grams: dict[str, None] = {}
    for run in CJK_RUN_RE.findall(text):
        for index, char in enumerate(run):
            grams[char] = None
            if index + 1 < len(run):
                grams[run[index : index + 2]] = None
    return " ".join(grams)


def mixed_grams(text: str) -> str:
    """De-duplicated 2-character CJK↔alphanumeric boundary tokens (e.g. ``M字``, ``第1``, ``1話``)."""

    grams = {match.group(1): None for match in MIXED_BIGRAM_RE.finditer(text)}
    return " ".join(grams)


def short_token_document(title: str, keywords: str) -> str:
    """Document for ``movie_search_short``: CJK n-grams, mixed boundary bigrams, and non-CJK words."""

    text = f"{title} {keywords}"
    parts = (cjk_grams(text), mixed_grams(text), CJK_RUN_RE.sub(" ", text))
    return " ".join(part for part in parts if part).strip()


def movie_search_ddl(tokenizer: str | None = None, *, compact: bool | None = None) -> str:
    tok = tokenizer or ("trigram" if trigram_supported() else "unicode61")
    use_compact = (tok == "trigram" and contentless_delete_supported()) if compact is None else compact
    # Note: SQLite FTS5 §4.3.4 requires detail=full (default) on trigram tables for >3-char queries;
    # non-trigram fallback (< 3.34) needs stored column content for LIKE queries.
    extra = ", content='', contentless_delete=1" if (use_compact and tok == "trigram") else ""
    return f"CREATE VIRTUAL TABLE movie_search USING fts5(title, keywords, tokenize='{tok}'{extra})"


def movie_search_short_ddl(*, compact: bool | None = None) -> str:
    use_compact = contentless_delete_supported() if compact is None else compact
    extra = (
        ", content='', contentless_delete=1, detail=none" if use_compact else ", columnsize=0, detail=none"
    )
    return (
        "CREATE VIRTUAL TABLE movie_search_short "
        f"USING fts5(terms, tokenize='unicode61', prefix='1 2'{extra})"
    )


def index_movie(conn: sqlite3.Connection, movie_id: int) -> None:
    row = conn.execute(
        f"{SEARCH_DOCUMENT_SELECT} WHERE m.id = ? AND m.status = 'active'", (movie_id,)
    ).fetchone()
    conn.execute("DELETE FROM movie_search WHERE rowid = ?", (movie_id,))
    conn.execute("DELETE FROM movie_search_short WHERE rowid = ?", (movie_id,))
    if row is None:
        return
    title, keywords = str(row[1]), str(row[2])
    conn.execute(
        "INSERT INTO movie_search(rowid, title, keywords) VALUES (?, ?, ?)", (movie_id, title, keywords)
    )
    conn.execute(
        "INSERT INTO movie_search_short(rowid, terms) VALUES (?, ?)",
        (movie_id, short_token_document(title, keywords)),
    )


def index_movies_batch(conn: sqlite3.Connection, movie_ids: Sequence[int]) -> None:
    """Batch-reindex a bounded list of movie IDs using ``executemany``."""

    if not movie_ids:
        return
    for offset in range(0, len(movie_ids), 500):
        chunk = list(dict.fromkeys(movie_ids[offset : offset + 500]))
        id_params = [(mid,) for mid in chunk]
        conn.executemany("DELETE FROM movie_search WHERE rowid = ?", id_params)
        conn.executemany("DELETE FROM movie_search_short WHERE rowid = ?", id_params)
        placeholders = ", ".join("?" * len(chunk))
        rows = conn.execute(
            f"{SEARCH_DOCUMENT_SELECT} WHERE m.id IN ({placeholders}) AND m.status = 'active'",
            chunk,
        ).fetchall()
        if not rows:
            continue
        docs = [(int(r[0]), str(r[1]), str(r[2])) for r in rows]
        conn.executemany("INSERT INTO movie_search(rowid, title, keywords) VALUES (?, ?, ?)", docs)
        conn.executemany(
            "INSERT INTO movie_search_short(rowid, terms) VALUES (?, ?)",
            ((rowid, short_token_document(title, kw)) for rowid, title, kw in docs),
        )


def rebuild_all_indexes(conn: sqlite3.Connection, *, tokenizer: str | None = None) -> str:
    """Drop, recreate and stream-populate both FTS5 indexes over active movies, then optimize."""

    tok = tokenizer or ("trigram" if trigram_supported() else "unicode61")
    conn.execute("DROP TABLE IF EXISTS movie_search")
    conn.execute("DROP TABLE IF EXISTS movie_search_short")
    conn.execute(movie_search_ddl(tok))
    conn.execute(movie_search_short_ddl())
    cursor = conn.execute(f"{SEARCH_DOCUMENT_SELECT} WHERE m.status = 'active'")
    while batch := cursor.fetchmany(STREAM_BATCH_SIZE):
        docs = [(int(r[0]), str(r[1]), str(r[2])) for r in batch]
        conn.executemany("INSERT INTO movie_search(rowid, title, keywords) VALUES (?, ?, ?)", docs)
        conn.executemany(
            "INSERT INTO movie_search_short(rowid, terms) VALUES (?, ?)",
            ((rowid, short_token_document(title, kw)) for rowid, title, kw in docs),
        )
    optimize_indexes(conn)
    return tok


def merge_indexes(conn: sqlite3.Connection, *, pages: int = 64) -> None:
    """Bounded incremental FTS5 b-tree merge suitable for regular sync completion."""

    conn.execute("INSERT INTO movie_search(movie_search, rank) VALUES ('merge', ?)", (pages,))
    conn.execute("INSERT INTO movie_search_short(movie_search_short, rank) VALUES ('merge', ?)", (pages,))


def optimize_indexes(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO movie_search(movie_search) VALUES ('optimize')")
    conn.execute("INSERT INTO movie_search_short(movie_search_short) VALUES ('optimize')")


def verify_indexes(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO movie_search(movie_search) VALUES ('integrity-check')")
    conn.execute("INSERT INTO movie_search_short(movie_search_short) VALUES ('integrity-check')")


@dataclass(frozen=True, slots=True)
class IndexParityReport:
    """Non-mutating parity check across active movies, FTS5 tables, and ``fts_dirty``."""

    active_movies: int
    movie_search_rows: int
    movie_search_missing: int
    movie_search_extra: int
    movie_search_short_rows: int
    movie_search_short_missing: int
    movie_search_short_extra: int
    fts_dirty: bool
    integrity_error: str | None = None

    @property
    def ok(self) -> bool:
        return (
            not self.fts_dirty
            and self.integrity_error is None
            and self.movie_search_rows == self.active_movies
            and self.movie_search_missing == 0
            and self.movie_search_extra == 0
            and self.movie_search_short_rows == self.active_movies
            and self.movie_search_short_missing == 0
            and self.movie_search_short_extra == 0
        )

    def issues(self) -> list[str]:
        problems: list[str] = []
        if self.fts_dirty:
            problems.append("pending fts_dirty marker in app_meta")
        if (
            self.movie_search_missing
            or self.movie_search_extra
            or self.movie_search_rows != self.active_movies
        ):
            problems.append(
                f"movie_search drift (rows={self.movie_search_rows}, "
                f"missing={self.movie_search_missing}, extra={self.movie_search_extra})"
            )
        if (
            self.movie_search_short_missing
            or self.movie_search_short_extra
            or self.movie_search_short_rows != self.active_movies
        ):
            problems.append(
                f"movie_search_short drift (rows={self.movie_search_short_rows}, "
                f"missing={self.movie_search_short_missing}, extra={self.movie_search_short_extra})"
            )
        if self.integrity_error is not None:
            problems.append(f"FTS5 integrity-check failed: {self.integrity_error}")
        return problems


def _table_parity(
    conn: sqlite3.Connection, table: Literal["movie_search", "movie_search_short"]
) -> tuple[int, int, int]:
    total = int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    missing = int(
        conn.execute(
            f"""
            SELECT COUNT(*) FROM movies m
            WHERE m.status = 'active'
              AND NOT EXISTS (SELECT 1 FROM {table} f WHERE f.rowid = m.id)
            """
        ).fetchone()[0]
    )
    extra = int(
        conn.execute(
            f"""
            SELECT COUNT(*) FROM {table} f
            WHERE NOT EXISTS (SELECT 1 FROM movies m WHERE m.id = f.rowid AND m.status = 'active')
            """
        ).fetchone()[0]
    )
    return total, missing, extra


def verify_index_parity(conn: sqlite3.Connection) -> IndexParityReport:
    """Verify active-movie parity, ``fts_dirty`` state, and FTS5 integrity without mutating data."""

    dirty_row = conn.execute("SELECT value FROM app_meta WHERE key = 'fts_dirty'").fetchone()
    fts_dirty = dirty_row is not None and str(dirty_row[0]) not in ("", "0")
    active_movies = int(conn.execute("SELECT COUNT(*) FROM movies WHERE status = 'active'").fetchone()[0])
    ms_rows, ms_missing, ms_extra = _table_parity(conn, "movie_search")
    short_rows, short_missing, short_extra = _table_parity(conn, "movie_search_short")
    integrity_error: str | None = None
    try:
        verify_indexes(conn)
    except sqlite3.Error as exc:
        integrity_error = str(exc)
    return IndexParityReport(
        active_movies=active_movies,
        movie_search_rows=ms_rows,
        movie_search_missing=ms_missing,
        movie_search_extra=ms_extra,
        movie_search_short_rows=short_rows,
        movie_search_short_missing=short_missing,
        movie_search_short_extra=short_extra,
        fts_dirty=fts_dirty,
        integrity_error=integrity_error,
    )
