"""Deduplication of publications.

Within a repository: a repository can offer the same publication under several
OAI identifiers (e.g. Pure offers every publication in two views). Every
publication gets a ``work_key`` from its persistent identifiers (by default the
first available of URN:NBN, handle and DOI). Of the publications of one endpoint
with the same work key the oldest record is kept as the original; the others get
``duplicate_of`` = the id of that original. The records themselves stay, because
their OAI identifiers are needed to process deletions.

Across repositories: co-authored publications occur in several repositories.
``doi_key`` is the normalised DOI. The repository of the oldest publication with a DOI
"owns" it; publications with that DOI in *other* repositories get ``cross_duplicate_of``
= the id of that oldest one. Different records with the same DOI within one repository
(e.g. chapters with the DOI of the book) are not merged.

Statistics, compliance and insights only count publications with
``duplicate_of IS NULL`` (and, for "all repositories" when chosen,
``cross_duplicate_of IS NULL``).
"""
from __future__ import annotations

import logging

import psycopg

from .config import Settings

log = logging.getLogger("harvester.dedup")

DEDUP_LOCK = 7_210_003
KEY_SOURCES = ("urn_nbn", "handle", "doi")

SCHEMA = [
    "ALTER TABLE publications ADD COLUMN IF NOT EXISTS work_key TEXT",
    "ALTER TABLE publications ADD COLUMN IF NOT EXISTS doi_key TEXT",
    "ALTER TABLE publications ADD COLUMN IF NOT EXISTS duplicate_of BIGINT REFERENCES publications (id) ON DELETE SET NULL",
    "ALTER TABLE publications ADD COLUMN IF NOT EXISTS cross_duplicate_of BIGINT REFERENCES publications (id) ON DELETE SET NULL",
    "CREATE INDEX IF NOT EXISTS publications_work_key_idx ON publications (endpoint_id, work_key)",
    "CREATE INDEX IF NOT EXISTS publications_doi_key_idx ON publications (doi_key)",
    "CREATE INDEX IF NOT EXISTS publications_duplicate_idx ON publications (duplicate_of) WHERE duplicate_of IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS publications_cross_duplicate_idx ON publications (cross_duplicate_of) "
    "WHERE cross_duplicate_of IS NOT NULL",
]

# chr(37) = '%': no literal percent sign, so the SQL works with and without query parameters
_DOI = ("lower(trim(replace(regexp_replace(split_part(p.doi, '; ', 1), "
        "'^\\s*((https?://)?(dx\\.)?doi\\.org/|doi:\\s*)', '', 'i'), chr(37) || '2F', '/')))")
DOI_KEY = f"(CASE WHEN {_DOI} ~ '^10\\.[0-9]{{4,9}}/\\S+' THEN {_DOI} END)"
_PARTS = {
    "urn_nbn": "'urn:' || nullif(lower(trim(split_part(p.urn_nbn, ';', 1))), '')",
    "handle": ("'hdl:' || nullif(lower(regexp_replace(trim(split_part(p.handle, ';', 1)), "
               "'^(hdl:|https?://hdl\\.handle\\.net/)', '', 'i')), '')"),
    "doi": f"'doi:' || {DOI_KEY}",
}


def work_key_sql(sources=KEY_SOURCES) -> str:
    parts = [_PARTS[s] for s in sources if s in _PARTS]
    return f"coalesce({', '.join(parts)})" if parts else "NULL::text"


def ensure_schema(conn: psycopg.Connection) -> None:
    for stmt in SCHEMA:
        conn.execute(stmt)
    for col in KEY_SOURCES:  # the key expressions need these columns
        conn.execute(f"ALTER TABLE publications ADD COLUMN IF NOT EXISTS {col} TEXT")


def _sources(settings: Settings | None):
    if settings is None:
        return KEY_SOURCES
    return tuple((settings.data.get("deduplication") or {}).get("work_key", KEY_SOURCES))


def _relink_within(cur, pairs: set[tuple[str, str]]) -> set[str]:
    """Recompute duplicate_of for (endpoint_id, work_key) groups. Returns doi_keys of changed rows."""
    if not pairs:
        return set()
    eps, keys = zip(*sorted(pairs))
    cur.execute("""
        WITH g AS (
          SELECT p.id, min(p.id) OVER (PARTITION BY p.endpoint_id, p.work_key) AS canon
          FROM publications p
          WHERE (p.endpoint_id, p.work_key) IN (SELECT * FROM unnest(%s::text[], %s::text[])))
        UPDATE publications p SET duplicate_of = nullif(g.canon, g.id)
        FROM g WHERE g.id = p.id AND p.duplicate_of IS DISTINCT FROM nullif(g.canon, g.id)
        RETURNING p.doi_key""", (list(eps), list(keys)))
    return {r[0] for r in cur.fetchall() if r[0]}


def _relink_across(cur, doi_keys: set[str]) -> None:
    if not doi_keys:
        return
    cur.execute("""
        WITH g AS (
          SELECT p.id, p.endpoint_id,
                 CASE WHEN p.duplicate_of IS NULL
                      THEN min(p.id) FILTER (WHERE p.duplicate_of IS NULL) OVER (PARTITION BY p.doi_key) END AS canon
          FROM publications p WHERE p.doi_key = ANY(%s)),
        c AS (SELECT g.id, CASE WHEN o.endpoint_id <> g.endpoint_id THEN g.canon END AS canon
              FROM g LEFT JOIN publications o ON o.id = g.canon)
        UPDATE publications p SET cross_duplicate_of = c.canon
        FROM c WHERE c.id = p.id AND p.cross_duplicate_of IS DISTINCT FROM c.canon""",
                (sorted(doi_keys),))


def update(conn: psycopg.Connection, publication_ids, removed: list[tuple[str, str | None, str | None]] = (),
           settings: Settings | None = None) -> None:
    """Update keys and duplicate links after publications were stored or deleted.

    ``removed``: (endpoint_id, work_key, doi_key) of deleted publications.
    """
    ids = sorted(publication_ids)
    if not ids and not removed:
        return
    within: set[tuple[str, str]] = {(e, w) for e, w, _ in removed if w}
    across: set[str] = {d for _, _, d in removed if d}
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (DEDUP_LOCK,))
        with conn.cursor() as cur:
            if ids:
                cur.execute(f"""
                    UPDATE publications p SET work_key = {work_key_sql(_sources(settings))}, doi_key = {DOI_KEY}
                    FROM publications o WHERE o.id = p.id AND p.id = ANY(%s)
                    RETURNING p.endpoint_id, o.work_key, p.work_key, o.doi_key, p.doi_key""", (ids,))
                for ep, old_w, new_w, old_d, new_d in cur.fetchall():
                    within.update((ep, w) for w in (old_w, new_w) if w)
                    across.update(d for d in (old_d, new_d) if d)
                # publications without a work key are never duplicates
                cur.execute("""UPDATE publications SET duplicate_of = NULL
                               WHERE id = ANY(%s) AND work_key IS NULL AND duplicate_of IS NOT NULL
                               RETURNING doi_key""", (ids,))
                across.update(r[0] for r in cur.fetchall() if r[0])
                cur.execute("""UPDATE publications SET cross_duplicate_of = NULL
                               WHERE id = ANY(%s) AND doi_key IS NULL AND cross_duplicate_of IS NOT NULL""", (ids,))
            across |= _relink_within(cur, within)
            _relink_across(cur, across)


def rebuild(conn: psycopg.Connection, settings: Settings | None = None) -> dict:
    """Recompute keys and duplicate links for all publications (only changed rows are written)."""
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (DEDUP_LOCK,))
        with conn.cursor() as cur:
            wk = work_key_sql(_sources(settings))
            cur.execute(f"""UPDATE publications p SET work_key = {wk}, doi_key = {DOI_KEY}
                            WHERE p.work_key IS DISTINCT FROM {wk} OR p.doi_key IS DISTINCT FROM {DOI_KEY}""")
            keys_changed = cur.rowcount
            cur.execute("""
                WITH g AS (
                  SELECT p.id, CASE WHEN p.work_key IS NOT NULL
                                    THEN min(p.id) OVER (PARTITION BY p.endpoint_id, p.work_key) END AS canon
                  FROM publications p)
                UPDATE publications p SET duplicate_of = nullif(g.canon, g.id)
                FROM g WHERE g.id = p.id AND p.duplicate_of IS DISTINCT FROM nullif(g.canon, g.id)""")
            within = cur.rowcount
            cur.execute("""
                WITH g AS (
                  SELECT p.id, p.endpoint_id,
                         CASE WHEN p.duplicate_of IS NULL AND p.doi_key IS NOT NULL
                              THEN min(p.id) FILTER (WHERE p.duplicate_of IS NULL) OVER (PARTITION BY p.doi_key) END AS canon
                  FROM publications p),
                c AS (SELECT g.id, CASE WHEN o.endpoint_id <> g.endpoint_id THEN g.canon END AS canon
                      FROM g LEFT JOIN publications o ON o.id = g.canon)
                UPDATE publications p SET cross_duplicate_of = c.canon
                FROM c WHERE c.id = p.id AND p.cross_duplicate_of IS DISTINCT FROM c.canon""")
            across = cur.rowcount
    result = {"keys_changed": keys_changed, "within_changed": within, "across_changed": across}
    log.info("deduplication rebuilt: %s", result)
    return result


def summary(conn: psycopg.Connection) -> list[tuple]:
    """(endpoint_id, records, duplicates within the repository, also in another repository)"""
    return [tuple(r) for r in conn.execute("""
        SELECT endpoint_id, count(*), count(duplicate_of),
               count(*) FILTER (WHERE duplicate_of IS NULL AND doi_key IS NOT NULL AND EXISTS (
                   SELECT 1 FROM publications o WHERE o.doi_key = publications.doi_key
                   AND o.endpoint_id <> publications.endpoint_id AND o.duplicate_of IS NULL))
        FROM publications GROUP BY 1 ORDER BY 1""").fetchall()]
