"""Queries for the Insights tab: questions answered per repository and for the whole set.

Every function takes a ``Scope`` (the repository filter) and returns plain rows,
so the GUI can compare one repository with all repositories.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date

import psycopg
import requests

from . import dedup
from .db import BASE_SCHEMA, _add_columns

log = logging.getLogger("harvester.insights")

# Columns used below; created when missing so the queries always work.
REQUIRED_COLUMNS = {
    "publications": ["publication_type", "date_issued", "urn_nbn", "handle", "human_start_page", "uri", "doi",
                     "host_title", "host_issn", "license", "license_label"],
    "files": ["access_rights", "embargo_date", "license", "doi"],
    "authors": ["orcid"],
}
YEAR = "CASE WHEN p.date_issued ~ '^[0-9]{4}' THEN substr(p.date_issued, 1, 4)::int END"
PTYPE = "coalesce(p.publication_type, '(none)')"
JOURNAL_TYPES = ["article", "contributionToPeriodical", "review", "annotation"]
PUBLISHER_AGENCIES = {"Crossref", "mEDRA", "JaLC", "KISTI", "Airiti", "CNKI", "ISTIC", "OP"}
FILE_CATEGORIES = ["Open access file", "Embargoed file", "Closed / restricted file", "No file"]
IDENTIFIER_CATEGORIES = ["URN:NBN and handle", "URN:NBN only", "Handle only", "None"]
DOI_CATEGORIES = ["Publisher DOI", "DataCite DOI", "Other DOI", "DOI, agency not looked up", "Invalid DOI value", "No DOI"]
VALID_DOI = "^10\\.[0-9]{4,9}/\\S+"
NO_LICENSE = "(no licence)"

SAFE_DATE_FUNCTION = """
CREATE OR REPLACE FUNCTION harvester_date(t text) RETURNS date LANGUAGE plpgsql IMMUTABLE AS $$
BEGIN
  IF t ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}' THEN RETURN substr(t, 1, 10)::date; END IF;
  RETURN NULL;
EXCEPTION WHEN others THEN RETURN NULL;
END $$"""

# DOI of the publication (else of its first file), normalised: 'https://doi.org/', 'doi.org/', 'dx.doi.org/',
# 'doi:' prefixes removed and a URL encoded slash (%2F) decoded.
DOI_EXPR = (
    "lower(trim(replace(regexp_replace(split_part(coalesce(p.doi, fd.doi), '; ', 1), "
    "'^\\s*((https?://)?(dx\\.)?doi\\.org/|doi:\\s*)', '', 'i'), '%%2F', '/')))"  # %% = literal % (queries always have parameters)
)
FIRST_FILE_DOI = (
    "LEFT JOIN LATERAL (SELECT f.doi FROM publication_files pf JOIN files f ON f.id = pf.file_id "
    "WHERE pf.publication_id = p.id AND f.doi IS NOT NULL ORDER BY pf.position LIMIT 1) fd ON true"
)


UNIQUE = "p.duplicate_of IS NULL"  # skip extra copies of a publication within a repository (see dedup.py)
UNIQUE_ACROSS = "p.duplicate_of IS NULL AND p.cross_duplicate_of IS NULL"


@dataclass
class Scope:
    """Repository filter on the publications table (alias p). Duplicates are always left out."""

    where: str = UNIQUE
    params: list = field(default_factory=list)
    label: str = "All repositories"

    @classmethod
    def all(cls, once_across_repositories: bool = True) -> "Scope":
        """All repositories; a publication found in several repositories (same DOI) counts once when asked."""
        return cls(UNIQUE_ACROSS if once_across_repositories else UNIQUE)

    @classmethod
    def repository(cls, repo_expr: str, value: str, label: str) -> "Scope":
        return cls(f"{UNIQUE} AND {repo_expr} = %s", [value], label)


def prepare(conn: psycopg.Connection) -> None:
    with conn.transaction():
        for stmt in BASE_SCHEMA:  # idempotent; adds tables introduced in newer versions (doi_prefixes)
            conn.execute(stmt)
        for table, cols in REQUIRED_COLUMNS.items():
            _add_columns(conn, table, cols)
        dedup.ensure_schema(conn)
        conn.execute(SAFE_DATE_FUNCTION)


def _rows(conn, sql: str, params) -> list[tuple]:
    return [tuple(r) for r in conn.execute(sql, params).fetchall()]


# --------------------------------------------------------------- questions
def publications_per_year(conn, scope: Scope) -> list[tuple]:
    """(year, publication type, publications)"""
    return _rows(conn, f"SELECT {YEAR}, {PTYPE}, count(*) FROM publications p WHERE {scope.where} GROUP BY 1, 2", scope.params)


def file_availability(conn, scope: Scope) -> list[tuple]:
    """(publication type, file category, publications)"""
    return _rows(conn, f"""
        WITH base AS (SELECT p.id, {PTYPE} AS ptype FROM publications p WHERE {scope.where}),
        f AS (
          SELECT pf.publication_id,
                 bool_or(f.access_rights ILIKE '%%openaccess%%'
                         AND coalesce(harvester_date(f.embargo_date) <= current_date, true)) AS open_now,
                 bool_or(harvester_date(f.embargo_date) > current_date
                         OR f.access_rights ILIKE '%%embargo%%') AS embargoed
          FROM publication_files pf JOIN files f ON f.id = pf.file_id
          WHERE pf.publication_id IN (SELECT id FROM base)
          GROUP BY 1)
        SELECT b.ptype,
               CASE WHEN f.publication_id IS NULL THEN 'No file'
                    WHEN f.open_now THEN 'Open access file'
                    WHEN f.embargoed THEN 'Embargoed file'
                    ELSE 'Closed / restricted file' END,
               count(*)
        FROM base b LEFT JOIN f ON f.publication_id = b.id
        GROUP BY 1, 2""", scope.params)


def local_identifiers(conn, scope: Scope) -> list[tuple]:
    """(identifier category, publications)"""
    return _rows(conn, f"""
        SELECT CASE WHEN has_urn AND has_hdl THEN 'URN:NBN and handle'
                    WHEN has_urn THEN 'URN:NBN only'
                    WHEN has_hdl THEN 'Handle only' ELSE 'None' END, count(*)
        FROM (SELECT coalesce(p.urn_nbn, '') ~* '^urn:nbn:' AS has_urn,
                     (coalesce(p.handle, '') <> ''
                      OR coalesce(p.human_start_page, '') ~* '(hdl\\.handle\\.net/|/handle/)'
                      OR coalesce(p.uri, '') ~* 'hdl\\.handle\\.net/') AS has_hdl
              FROM publications p WHERE {scope.where}) x
        GROUP BY 1""", scope.params)


def doi_per_year(conn, scope: Scope) -> list[tuple]:
    """(year, DOI category, publications). Uses the publication DOI, else the DOI of the first file."""
    publishers = list(PUBLISHER_AGENCIES)
    return _rows(conn, f"""
        WITH d AS (
          SELECT {YEAR} AS year, {DOI_EXPR} AS doi
          FROM publications p {FIRST_FILE_DOI} WHERE {scope.where})
        SELECT d.year,
               CASE WHEN coalesce(d.doi, '') = '' THEN 'No DOI'
                    WHEN d.doi !~ '{VALID_DOI}' THEN 'Invalid DOI value'
                    WHEN dp.prefix IS NULL THEN 'DOI, agency not looked up'
                    WHEN dp.agency = ANY(%s) THEN 'Publisher DOI'
                    WHEN dp.agency = 'DataCite' THEN 'DataCite DOI'
                    ELSE 'Other DOI' END,
               count(*)
        FROM d LEFT JOIN doi_prefixes dp ON dp.prefix = split_part(d.doi, '/', 1)
        GROUP BY 1, 2""", scope.params + [publishers])


def orcid_per_type(conn, scope: Scope) -> list[tuple]:
    """(publication type, publications, publications with at least one ORCID)"""
    return _rows(conn, f"""
        WITH base AS (SELECT p.id, {PTYPE} AS ptype FROM publications p WHERE {scope.where}),
        o AS (SELECT DISTINCT pa.publication_id FROM publication_authors pa JOIN authors a ON a.id = pa.author_id
              WHERE a.orcid IS NOT NULL AND pa.publication_id IN (SELECT id FROM base))
        SELECT b.ptype, count(*), count(o.publication_id)
        FROM base b LEFT JOIN o ON o.publication_id = b.id
        GROUP BY 1 ORDER BY 2 DESC""", scope.params)


def journal_key_sql() -> str:
    """Normalised journal title: case, '&' vs 'and', punctuation and a leading 'The' are ignored."""
    return (
        "trim(regexp_replace(regexp_replace(regexp_replace(lower(split_part(p.host_title, ';', 1)), "
        "'&', ' and ', 'g'), '[^[:alnum:]]+', ' ', 'g'), '^\\s*the\\s+', ''))"
    )


def top_journals(conn, scope: Scope, years: int = 5, limit: int = 100) -> list[tuple]:
    """(journal key, title, ISSNs, publications) for the last ``years`` years, journal-type publications."""
    first_year = date.today().year - years + 1
    return _rows(conn, f"""
        SELECT {journal_key_sql()} AS key,
               mode() WITHIN GROUP (ORDER BY trim(split_part(p.host_title, ';', 1))) AS title,
               string_agg(DISTINCT p.host_issn, '; ') AS issn,
               count(*) AS n
        FROM publications p
        WHERE p.host_title IS NOT NULL AND {PTYPE} = ANY(%s) AND {YEAR} >= %s AND {scope.where}
        GROUP BY 1 ORDER BY n DESC, title LIMIT %s""", [JOURNAL_TYPES, first_year] + scope.params + [limit])


def journal_counts(conn, scope: Scope, keys: list[str], years: int = 5) -> dict[str, int]:
    first_year = date.today().year - years + 1
    rows = _rows(conn, f"""
        SELECT {journal_key_sql()}, count(*) FROM publications p
        WHERE p.host_title IS NOT NULL AND {PTYPE} = ANY(%s) AND {YEAR} >= %s AND {scope.where}
          AND {journal_key_sql()} = ANY(%s)
        GROUP BY 1""", [JOURNAL_TYPES, first_year] + scope.params + [keys])
    return dict(rows)


def journal_totals(conn, scope: Scope, years: int = 5) -> tuple[int, int, int]:
    """(journal-type publications, of which with a journal title, distinct journals) in the last ``years`` years."""
    first_year = date.today().year - years + 1
    return _rows(conn, f"""
        SELECT count(*), count(p.host_title), count(DISTINCT {journal_key_sql()})
        FROM publications p WHERE {PTYPE} = ANY(%s) AND {YEAR} >= %s AND {scope.where}""",
                 [JOURNAL_TYPES, first_year] + scope.params)[0]


def licenses_per_year(conn, scope: Scope, level: str) -> list[tuple]:
    """(year, licence URL or None, count). level 'publication': publications; 'file': files."""
    if level == "publication":
        sql = f"SELECT {YEAR}, nullif(trim(split_part(p.license, ';', 1)), ''), count(*) FROM publications p " \
              f"WHERE {scope.where} GROUP BY 1, 2"
    else:
        sql = f"""SELECT {YEAR}, nullif(trim(split_part(f.license, ';', 1)), ''), count(*)
                  FROM publications p JOIN publication_files pf ON pf.publication_id = p.id
                  JOIN files f ON f.id = pf.file_id WHERE {scope.where} GROUP BY 1, 2"""
    return _rows(conn, sql, scope.params)


def license_labels(conn) -> dict[str, str]:
    """Licence URL -> most used human readable label (from the publication level)."""
    rows = _rows(conn, """
        SELECT DISTINCT ON (url) url, label FROM (
          SELECT trim(split_part(license, ';', 1)) AS url, trim(split_part(license_label, ';', 1)) AS label, count(*) AS n
          FROM publications WHERE license IS NOT NULL AND license_label IS NOT NULL GROUP BY 1, 2) x
        ORDER BY url, n DESC""", [])
    return {u: l for u, l in rows if u and l}


_CC = re.compile(r"creativecommons\.org/(licenses|publicdomain)/([a-z\-]+)/(\d+\.\d+)?", re.I)


def license_name(url: str | None, labels: dict[str, str]) -> str:
    if not url:
        return NO_LICENSE
    m = _CC.search(url)
    if m:
        kind, code, version = m.group(1).lower(), m.group(2).lower(), m.group(3) or ""
        if kind == "publicdomain":
            return {"zero": "CC0", "mark": "Public Domain Mark"}.get(code, f"Public domain {code}") + (f" {version}" if version and code == "zero" else "")
        return f"CC {code.upper()} {version}".strip()
    label = labels.get(url)
    if label:
        return label if len(label) <= 40 else label[:38] + "…"
    return url


# ---------------------------------------------------------- DOI agencies
def unknown_doi_prefixes(conn) -> list[str]:
    rows = _rows(conn, f"""
        SELECT DISTINCT split_part({DOI_EXPR}, '/', 1) AS prefix
        FROM publications p {FIRST_FILE_DOI}
        WHERE coalesce(p.doi, fd.doi) IS NOT NULL AND {DOI_EXPR} ~ '{VALID_DOI}'""", [])
    known = {r[0] for r in _rows(conn, "SELECT prefix FROM doi_prefixes", [])}
    return sorted(p for (p,) in rows if p and re.match(r"^10\.\d+$", p) and p not in known)


def lookup_doi_agencies(conn, prefixes: list[str], timeout: float = 30, progress=None) -> int:
    """Ask doi.org which registration agency issued each prefix (Crossref = publisher DOI, DataCite, ...)."""
    stored = 0
    session = requests.Session()
    session.headers["User-Agent"] = "OAI-PMH-Harvester/1.0"
    for start in range(0, len(prefixes), 40):
        chunk = prefixes[start:start + 40]
        resp = session.get("https://doi.org/ra/" + ",".join(chunk), timeout=timeout)
        resp.raise_for_status()
        rows = []
        for item in resp.json():
            prefix = str(item.get("DOI", "")).lower()
            if prefix in chunk:
                rows.append((prefix, item.get("RA") or item.get("status") or "Unknown"))
        with conn.transaction():
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO doi_prefixes (prefix, agency, checked_at) VALUES (%s, %s, now()) "
                    "ON CONFLICT (prefix) DO UPDATE SET agency = EXCLUDED.agency, checked_at = now()", rows)
        stored += len(rows)
        if progress:
            progress(stored, len(prefixes))
    log.info("registration agency looked up for %d DOI prefixes", stored)
    return stored


# ------------------------------------------------------- duplicates by DOI
def doi_duplicates_within(conn, scope: Scope) -> list[tuple]:
    """(endpoint_id, DOI groups with >1 publication, publications in those groups) per repository.

    Technical copies (the same record under several OAI identifiers) are already left out by the
    scope; what remains are different records in one repository with the same DOI."""
    return _rows(conn, f"""
        SELECT endpoint_id, count(*), sum(n) FROM (
          SELECT p.endpoint_id, p.doi_key, count(*) AS n FROM publications p
          WHERE p.doi_key IS NOT NULL AND {scope.where} GROUP BY 1, 2 HAVING count(*) > 1) x
        GROUP BY 1 ORDER BY 2 DESC""", scope.params)


def doi_duplicates_within_list_sql(scope: Scope, repo_expr: str) -> tuple[str, list]:
    sql = f"""
        WITH d AS (SELECT p.endpoint_id, p.doi_key FROM publications p
                   WHERE p.doi_key IS NOT NULL AND {scope.where} GROUP BY 1, 2 HAVING count(*) > 1)
        SELECT p.doi_key AS doi, {repo_expr} AS repository, p.oai_identifier, {PTYPE} AS publication_type,
               to_jsonb(p) ->> 'title' AS title, p.date_issued
        FROM publications p JOIN d ON d.endpoint_id = p.endpoint_id AND d.doi_key = p.doi_key
        WHERE p.duplicate_of IS NULL
        ORDER BY p.doi_key, p.oai_identifier"""
    return sql, list(scope.params)


def doi_overlap(conn) -> list[tuple]:
    """(endpoint a, endpoint b, shared DOIs) for every pair of repositories."""
    return _rows(conn, """
        WITH d AS (SELECT DISTINCT endpoint_id, doi_key FROM publications
                   WHERE doi_key IS NOT NULL AND duplicate_of IS NULL)
        SELECT a.endpoint_id, b.endpoint_id, count(*)
        FROM d a JOIN d b ON a.doi_key = b.doi_key AND a.endpoint_id <> b.endpoint_id
        GROUP BY 1, 2""", [])


def doi_counts(conn) -> dict[str, int]:
    """Distinct DOIs per repository (unique publications)."""
    return dict(_rows(conn, """SELECT endpoint_id, count(DISTINCT doi_key) FROM publications
                               WHERE doi_key IS NOT NULL AND duplicate_of IS NULL GROUP BY 1""", []))


def doi_shared_list_sql(scope: Scope, repo_expr: str) -> tuple[str, list]:
    """Publications of the scope whose DOI also occurs in another repository."""
    sql = f"""
        SELECT p.doi_key AS doi, {repo_expr} AS repository, p.oai_identifier, {PTYPE} AS publication_type,
               to_jsonb(p) ->> 'title' AS title, p.date_issued,
               (SELECT string_agg(DISTINCT o.endpoint_id, '; ') FROM publications o
                WHERE o.doi_key = p.doi_key AND o.endpoint_id <> p.endpoint_id AND o.duplicate_of IS NULL)
                 AS also_in
        FROM publications p
        WHERE p.doi_key IS NOT NULL AND p.duplicate_of IS NULL AND {scope.where.replace('p.cross_duplicate_of IS NULL', 'true')}
          AND EXISTS (SELECT 1 FROM publications o WHERE o.doi_key = p.doi_key
                      AND o.endpoint_id <> p.endpoint_id AND o.duplicate_of IS NULL)
        ORDER BY p.doi_key, repository"""
    return sql, list(scope.params)


# -------------------------------------------- licence: publication vs file
def _norm_licence(url: str | None) -> str:
    if not url:
        return ""
    u = url.strip().lower()
    u = re.sub(r"^https?://", "", u)
    return u.rstrip("/")


def licence_comparison(conn, scope: Scope) -> list[tuple]:
    """(year, publication licence URL, tuple of file licence URLs, has files, publications)."""
    rows = _rows(conn, f"""
        WITH f AS (
          SELECT pf.publication_id,
                 array_agg(DISTINCT trim(split_part(f.license, ';', 1))) FILTER (WHERE coalesce(f.license, '') <> '') AS lics
          FROM publication_files pf JOIN files f ON f.id = pf.file_id
          WHERE pf.publication_id IN (SELECT p.id FROM publications p WHERE {scope.where})
          GROUP BY 1)
        SELECT {YEAR}, nullif(trim(split_part(p.license, ';', 1)), ''), f.lics, f.publication_id IS NOT NULL, count(*)
        FROM publications p LEFT JOIN f ON f.publication_id = p.id
        WHERE {scope.where}
        GROUP BY 1, 2, 3, 4""", scope.params + scope.params)
    return [(y, pub, tuple(lics or ()), has, n) for y, pub, lics, has, n in rows]


LICENCE_COMPARISON = ["Same licence", "Different licence", "Licence only on the publication",
                      "Licence only on the file(s)", "No licence at all", "No file"]


def licence_category(pub: str | None, file_lics: tuple, has_files: bool) -> str:
    if not has_files:
        return "No file"
    p = _norm_licence(pub)
    f = {_norm_licence(x) for x in file_lics if x}
    if not p and not f:
        return "No licence at all"
    if p and not f:
        return "Licence only on the publication"
    if f and not p:
        return "Licence only on the file(s)"
    return "Same licence" if f == {p} else "Different licence"


def licence_mismatch_list_sql(scope: Scope, repo_expr: str) -> tuple[str, list]:
    """Publications whose file licence(s) differ from the licence of the publication."""
    norm = "regexp_replace(regexp_replace(lower(trim(split_part({c}, ';', 1))), '^https?://', ''), '/$', '')"
    pn, fn = norm.format(c="p.license"), norm.format(c="f.license")
    sql = f"""
        SELECT p.oai_identifier, {repo_expr} AS repository, {PTYPE} AS publication_type,
               to_jsonb(p) ->> 'title' AS title, p.date_issued,
               trim(split_part(p.license, ';', 1)) AS publication_licence,
               string_agg(DISTINCT coalesce(nullif(trim(split_part(f.license, ';', 1)), ''), '(none)'), '; ') AS file_licences
        FROM publications p JOIN publication_files pf ON pf.publication_id = p.id JOIN files f ON f.id = pf.file_id
        WHERE {scope.where}
        GROUP BY p.id
        HAVING (coalesce(p.license, '') <> '' OR bool_or(coalesce(f.license, '') <> ''))
           AND bool_or(coalesce({fn}, '') IS DISTINCT FROM coalesce({pn}, ''))
        ORDER BY repository, p.date_issued DESC NULLS LAST"""
    return sql, list(scope.params)
