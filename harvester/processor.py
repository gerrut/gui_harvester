"""Processor: reads harvested OAI responses and stores them in PostgreSQL.

For every endpoint the XML pages in data/<endpoint>/ are processed in the
order they were harvested. Each page is handled in one transaction; after it
is committed the page is moved into data/<endpoint>/processed/processed_<date>.zip.
Deleted records (header status="deleted") are removed from the database.
"""
from __future__ import annotations

import logging
import shutil
import threading
import time
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import psycopg
from lxml import etree
from psycopg import sql

from . import db, dedup
from .config import Endpoint, Settings
from .locks import ProcessLock
from .mapping import EntityRow, EntitySpec, Mapping
from .oai import NS, make_parser

log = logging.getLogger("harvester.processor")

_endpoint_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
_locks_guard = threading.Lock()


def _lock_for(endpoint_id: str) -> threading.Lock:
    with _locks_guard:
        return _endpoint_locks[endpoint_id]


@dataclass
class ProcessResult:
    files: int = 0
    records: int = 0
    upserted: int = 0
    deleted: int = 0
    updated: int = 0  # existing publications that were overwritten
    errors: int = 0
    publication_ids: set = field(default_factory=set)
    removed: list = field(default_factory=list)  # (endpoint_id, work_key, doi_key) of deleted publications

    def add(self, other: "ProcessResult") -> None:
        self.files += other.files
        self.records += other.records
        self.upserted += other.upserted
        self.deleted += other.deleted
        self.updated += other.updated
        self.errors += other.errors
        self.publication_ids |= other.publication_ids
        self.removed += other.removed


class _Statements:
    """SQL statements generated from a mapping."""

    def __init__(self, mapping: Mapping):
        self.pub_cols = ["oai_identifier", "endpoint_id", "datestamp", "set_spec", "metadata_prefix"] + mapping.publication_columns
        updates = [
            sql.SQL("{0} = EXCLUDED.{0}").format(sql.Identifier(c)) for c in self.pub_cols if c != "oai_identifier"
        ] + [sql.SQL("last_updated = now()")]
        self.upsert_pub = sql.SQL(
            "INSERT INTO publications ({cols}) VALUES ({vals}) ON CONFLICT (oai_identifier) DO UPDATE SET {upd} RETURNING id, (xmax = 0) AS inserted"
        ).format(
            cols=sql.SQL(", ").join(map(sql.Identifier, self.pub_cols)),
            vals=sql.SQL(", ").join(sql.Placeholder() * len(self.pub_cols)),
            upd=sql.SQL(", ").join(updates),
        )
        self.entities = {}
        for spec, table, key_col, link_table, fk in (
            (mapping.authors, "authors", "author_key", "publication_authors", "author_id"),
            (mapping.files, "files", "file_key", "publication_files", "file_id"),
        ):
            if spec is None:
                continue
            self.entities[table] = (spec, self._entity_sql(spec, table, key_col, link_table, fk))

    @staticmethod
    def _entity_sql(spec: EntitySpec, table: str, key_col: str, link_table: str, fk: str):
        cols = [key_col] + spec.attr_columns
        updates = [sql.SQL("{0} = EXCLUDED.{0}").format(sql.Identifier(key_col))] + [
            sql.SQL("{0} = COALESCE(EXCLUDED.{0}, {1}.{0})").format(sql.Identifier(c), sql.Identifier(table))
            for c in spec.attr_columns
        ]
        upsert = sql.SQL("INSERT INTO {t} ({cols}) VALUES ({vals}) ON CONFLICT ({key}) DO UPDATE SET {upd} RETURNING id").format(
            t=sql.Identifier(table),
            cols=sql.SQL(", ").join(map(sql.Identifier, cols)),
            vals=sql.SQL(", ").join(sql.Placeholder() * len(cols)),
            key=sql.Identifier(key_col),
            upd=sql.SQL(", ").join(updates),
        )
        link_cols = ["publication_id", fk, "position"] + spec.link_columns
        link = sql.SQL("INSERT INTO {t} ({cols}) VALUES ({vals})").format(
            t=sql.Identifier(link_table),
            cols=sql.SQL(", ").join(map(sql.Identifier, link_cols)),
            vals=sql.SQL(", ").join(sql.Placeholder() * len(link_cols)),
        )
        clear = sql.SQL("DELETE FROM {t} WHERE publication_id = %s").format(t=sql.Identifier(link_table))
        return upsert, link, clear


class Processor:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._mappings: dict[str, tuple[Mapping, _Statements]] = {}

    def mapping_for(self, ep: Endpoint) -> tuple[Mapping, _Statements]:
        path = str(self.settings.mapping_file(ep.metadata_prefix, ep.mapping))
        if path not in self._mappings:
            m = Mapping.load(path)
            self._mappings[path] = (m, _Statements(m))
        return self._mappings[path]

    def restore_archives(self, ep: Endpoint) -> int:
        """Unpack data/<endpoint>/processed/*.zip so all harvested pages are loaded again
        (needed after changing the mapping). Returns the number of restored pages."""
        lock = _lock_for(ep.id)
        with lock, ProcessLock(self.settings.endpoint_dir(ep.id) / ".process.lock") as locked:
            if not locked:
                raise RuntimeError(f"{ep.name}: files are being loaded by another harvester program")
            ep_dir = self.settings.endpoint_dir(ep.id)
            restored = 0
            for zip_path in sorted((ep_dir / "processed").glob("*.zip")):
                with zipfile.ZipFile(zip_path) as zf:
                    for name in zf.namelist():
                        safe = Path(name).name  # never write outside the endpoint directory
                        if not safe.endswith(".xml"):
                            continue
                        target = ep_dir / safe
                        if not target.exists():
                            tmp = ep_dir / (safe + ".part")
                            tmp.write_bytes(zf.read(name))
                            tmp.replace(target)
                            restored += 1
                zip_path.unlink()
            log.info("%s: %d harvested pages restored from the archives, ready to be loaded again", ep.name, restored)
            return restored

    def pending_files(self, ep: Endpoint):
        return sorted(self.settings.endpoint_dir(ep.id).glob("*.xml"))

    def process_endpoint(self, ep: Endpoint, stop_event: threading.Event | None = None, progress=None) -> ProcessResult:
        result = ProcessResult()
        lock = _lock_for(ep.id)
        if not lock.acquire(blocking=False):
            log.info("%s: already being processed", ep.name)
            return result
        plock = ProcessLock(self.settings.endpoint_dir(ep.id) / ".process.lock")
        if not plock.acquire():
            lock.release()
            log.info("%s: files are being loaded by another harvester program (process %s)", ep.name, plock.holder())
            return result
        try:
            files = self.pending_files(ep)
            if not files:
                log.debug("%s: nothing to process", ep.name)
                return result
            mapping, stmts = self.mapping_for(ep)
            ep_dir = self.settings.endpoint_dir(ep.id)
            processed_dir = ep_dir / "processed"
            failed_dir = ep_dir / "failed"
            processed_dir.mkdir(parents=True, exist_ok=True)
            log.debug("%s: processing %d files with mapping '%s'", ep.name, len(files), mapping.name)
            with db.connect(self.settings) as conn:
                db.ensure_schema(conn, db.load_all_mappings(self.settings) + [mapping])
                for i, path in enumerate(files, 1):
                    if stop_event is not None and stop_event.is_set():
                        log.info("%s: processing stopped", ep.name)
                        break
                    try:
                        tree = etree.parse(str(path), make_parser())
                    except (etree.XMLSyntaxError, OSError) as exc:
                        log.error("%s: cannot parse %s (%s), moved to failed/", ep.name, path.name, exc)
                        failed_dir.mkdir(exist_ok=True)
                        shutil.move(str(path), failed_dir / path.name)
                        result.errors += 1
                        continue
                    records = tree.getroot().findall("oai:ListRecords/oai:record", NS)
                    try:
                        file_result = self._process_records(conn, ep, records, mapping, stmts)
                    except psycopg.OperationalError:
                        raise  # database unreachable: stop, keep files
                    except psycopg.Error as exc:
                        log.error("%s: database error in %s, file left in place: %s", ep.name, path.name, exc)
                        result.errors += 1
                        continue
                    file_result.files = 1
                    result.add(file_result)
                    try:  # keep the duplicate links up to date (see dedup.py)
                        dedup.update(conn, file_result.publication_ids, file_result.removed, self.settings)
                    except psycopg.Error as exc:
                        log.warning("%s: could not update duplicate links: %s", ep.name, exc)
                    zip_path = processed_dir / f"processed_{date.today():%Y%m%d}.zip"
                    with zipfile.ZipFile(zip_path, "a", compression=zipfile.ZIP_DEFLATED) as zf:
                        zf.write(path, arcname=path.name)
                    path.unlink()
                    if progress:
                        progress(ep, i, len(files))
                if result.deleted or result.updated:
                    self._delete_orphans(conn)  # authors / files no longer linked to any publication
            log.info(
                "%s: loaded %d file(s) into the database: %d records (%d new, %d updated, %d deleted, %d errors)",
                ep.name, result.files, result.records, result.upserted - result.updated, result.updated,
                result.deleted, result.errors,
            )
            return result
        finally:
            plock.release()
            lock.release()

    def _process_records(self, conn, ep: Endpoint, records, mapping: Mapping, stmts: _Statements) -> ProcessResult:
        for attempt in range(3):
            result = ProcessResult()
            try:
                with conn.transaction():
                    conn.execute("SELECT pg_advisory_xact_lock_shared(%s)", (db.DATA_LOCK,))
                    with conn.cursor() as cur:
                        for rec in records:
                            result.records += 1
                            try:
                                action, pid = self._process_record(cur, ep, rec, mapping, stmts)
                            except (ValueError, etree.XPathError) as exc:
                                result.errors += 1
                                log.warning("%s: skipped record: %s", ep.name, exc)
                                continue
                            if action == "deleted":
                                result.deleted += 1
                                if pid:
                                    result.removed.append(tuple(pid))
                            else:
                                result.upserted += 1
                                result.updated += action == "updated"
                                result.publication_ids.add(pid)
                return result
            except (psycopg.errors.DeadlockDetected, psycopg.errors.SerializationFailure):
                if attempt == 2:
                    raise
                time.sleep(1 + attempt)
        return ProcessResult()

    def _process_record(self, cur, ep: Endpoint, rec, mapping: Mapping, stmts: _Statements):
        header = rec.find("oai:header", NS)
        if header is None:
            raise ValueError("record without header")
        identifier = (header.findtext("oai:identifier", default="", namespaces=NS) or "").strip()
        if not identifier:
            raise ValueError("record without identifier")
        if header.get("status") == "deleted":
            cur.execute("DELETE FROM publications WHERE oai_identifier = %s RETURNING endpoint_id, work_key, doi_key",
                        (identifier,))
            return "deleted", cur.fetchone()
        pub, authors, files = mapping.extract(rec)
        pub.update(
            oai_identifier=identifier,
            endpoint_id=ep.id,
            datestamp=(header.findtext("oai:datestamp", default="", namespaces=NS) or "").strip() or None,
            set_spec=mapping.separator.join(
                (s.text or "").strip() for s in header.findall("oai:setSpec", NS) if s.text
            ) or None,
            metadata_prefix=ep.metadata_prefix,
        )
        cur.execute(stmts.upsert_pub, [pub.get(c) for c in stmts.pub_cols])
        pub_id, inserted = cur.fetchone()
        for table, rows in (("authors", authors), ("files", files)):
            if table not in stmts.entities:
                continue
            spec, (upsert, link, clear) = stmts.entities[table]
            cur.execute(clear, (pub_id,))
            if rows:
                self._store_entities(cur, pub_id, rows, spec, upsert, link)
        return ("inserted" if inserted else "updated"), pub_id

    @staticmethod
    def _store_entities(cur, pub_id: int, rows: list[EntityRow], spec: EntitySpec, upsert, link) -> None:
        # Merge attributes of rows with the same key, upsert in key order (consistent lock order).
        merged: dict[str, dict] = {}
        for row in rows:
            target = merged.setdefault(row.key, dict(row.attrs))
            for k, v in row.attrs.items():
                if target.get(k) is None and v is not None:
                    target[k] = v
        ids = {}
        for key in sorted(merged):
            cur.execute(upsert, [key] + [merged[key].get(c) for c in spec.attr_columns])
            ids[key] = cur.fetchone()[0]
        cur.executemany(
            link,
            [[pub_id, ids[row.key], pos] + [row.link.get(c) for c in spec.link_columns] for pos, row in enumerate(rows, 1)],
        )

    @staticmethod
    def _delete_orphans(conn) -> None:
        with conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (db.DATA_LOCK,))
            conn.execute("DELETE FROM authors a WHERE NOT EXISTS (SELECT 1 FROM publication_authors pa WHERE pa.author_id = a.id)")
            conn.execute("DELETE FROM files f WHERE NOT EXISTS (SELECT 1 FROM publication_files pf WHERE pf.file_id = f.id)")
