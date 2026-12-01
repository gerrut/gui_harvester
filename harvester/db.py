"""PostgreSQL schema and connection helpers."""
from __future__ import annotations

import logging
import os
import threading

import psycopg
from psycopg import sql

from .config import Settings
from . import dedup
from .mapping import Mapping

log = logging.getLogger("harvester.db")

SCHEMA_LOCK = 7_210_001  # advisory lock keys
DATA_LOCK = 7_210_002

BASE_SCHEMA = [
    """CREATE TABLE IF NOT EXISTS publications (
        id BIGSERIAL PRIMARY KEY,
        oai_identifier TEXT NOT NULL UNIQUE,
        endpoint_id TEXT NOT NULL,
        datestamp TEXT,
        set_spec TEXT,
        metadata_prefix TEXT,
        first_harvested TIMESTAMPTZ NOT NULL DEFAULT now(),
        last_updated TIMESTAMPTZ NOT NULL DEFAULT now()
    )""",
    "CREATE INDEX IF NOT EXISTS publications_endpoint_idx ON publications (endpoint_id)",
    """CREATE TABLE IF NOT EXISTS authors (
        id BIGSERIAL PRIMARY KEY,
        author_key TEXT NOT NULL UNIQUE
    )""",
    """CREATE TABLE IF NOT EXISTS publication_authors (
        publication_id BIGINT NOT NULL REFERENCES publications (id) ON DELETE CASCADE,
        author_id BIGINT NOT NULL REFERENCES authors (id) ON DELETE CASCADE,
        position INT NOT NULL,
        PRIMARY KEY (publication_id, position)
    )""",
    "CREATE INDEX IF NOT EXISTS publication_authors_author_idx ON publication_authors (author_id)",
    """CREATE TABLE IF NOT EXISTS files (
        id BIGSERIAL PRIMARY KEY,
        file_key TEXT NOT NULL UNIQUE
    )""",
    """CREATE TABLE IF NOT EXISTS publication_files (
        publication_id BIGINT NOT NULL REFERENCES publications (id) ON DELETE CASCADE,
        file_id BIGINT NOT NULL REFERENCES files (id) ON DELETE CASCADE,
        position INT NOT NULL,
        PRIMARY KEY (publication_id, position)
    )""",
    "CREATE INDEX IF NOT EXISTS publication_files_file_idx ON publication_files (file_id)",
    """CREATE TABLE IF NOT EXISTS compliance_results (
        publication_id BIGINT NOT NULL REFERENCES publications (id) ON DELETE CASCADE,
        field TEXT NOT NULL,
        severity TEXT NOT NULL,
        rule_level TEXT,
        issues TEXT,
        value TEXT,
        occurrences INT,
        checked_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (publication_id, field)
    )""",
    "CREATE INDEX IF NOT EXISTS compliance_results_field_idx ON compliance_results (field, severity)",
    """CREATE TABLE IF NOT EXISTS doi_prefixes (
        prefix TEXT PRIMARY KEY,
        agency TEXT,                       -- registration agency according to doi.org (Crossref, DataCite, ...)
        checked_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )""",
]

_ensured: set[str] = set()
_ensured_lock = threading.Lock()


def connect(settings: Settings) -> psycopg.Connection:
    """Open an autocommit connection; use ``with conn.transaction():`` for transactions."""
    dsn = os.environ.get("HARVESTER_DSN")
    if dsn:
        return psycopg.connect(dsn, autocommit=True)
    params = {k: v for k, v in settings.database.items() if v not in (None, "")}
    return psycopg.connect(autocommit=True, **params)


def _add_columns(conn, table: str, columns) -> None:
    for col in columns:
        conn.execute(
            sql.SQL("ALTER TABLE {} ADD COLUMN IF NOT EXISTS {} TEXT").format(sql.Identifier(table), sql.Identifier(col))
        )


def ensure_schema(conn: psycopg.Connection, mappings: list[Mapping]) -> None:
    # cache on the column sets, so columns added to a mapping file are created without a restart
    key = repr(sorted(
        (m.source, tuple(m.publication_columns),
         tuple(m.authors.attr_columns + m.authors.link_columns) if m.authors else (),
         tuple(m.files.attr_columns + m.files.link_columns) if m.files else ())
        for m in mappings
    ))
    with _ensured_lock:
        if key in _ensured:
            return
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (SCHEMA_LOCK,))
        for stmt in BASE_SCHEMA:
            conn.execute(stmt)
        pub_cols, author_cols, author_link, file_cols, file_link = set(["publication_type"]), set(), set(), set(), set()
        for m in mappings:
            pub_cols.update(m.publication_columns)
            if m.authors:
                author_cols.update(m.authors.attr_columns)
                author_link.update(m.authors.link_columns)
            if m.files:
                file_cols.update(m.files.attr_columns)
                file_link.update(m.files.link_columns)
        _add_columns(conn, "publications", sorted(pub_cols))
        _add_columns(conn, "authors", sorted(author_cols))
        _add_columns(conn, "publication_authors", sorted(author_link))
        _add_columns(conn, "files", sorted(file_cols))
        _add_columns(conn, "publication_files", sorted(file_link))
        conn.execute("CREATE INDEX IF NOT EXISTS publications_type_idx ON publications (publication_type)")
        dedup.ensure_schema(conn)
    with _ensured_lock:
        _ensured.add(key)


def load_all_mappings(settings: Settings) -> list[Mapping]:
    mappings = []
    for prefix, path in settings.mapping_files().items():
        if path.exists():
            mappings.append(Mapping.load(path))
        else:
            log.warning("mapping file for %s not found: %s", prefix, path)
    return mappings


def init_database(settings: Settings) -> None:
    with connect(settings) as conn:
        ensure_schema(conn, load_all_mappings(settings))


def table_columns(conn: psycopg.Connection, table: str) -> list[str]:
    rows = conn.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_name = %s AND table_schema = current_schema() "
        "ORDER BY ordinal_position",
        (table,),
    ).fetchall()
    return [r[0] for r in rows]
