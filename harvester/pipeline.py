"""High level operations shared by the GUI and the command line."""
from __future__ import annotations

import logging
import threading

from . import db
from .compliance import ComplianceChecker
from .config import Endpoint, Settings
from .processor import Processor, ProcessResult

log = logging.getLogger("harvester.pipeline")


def process_endpoints(settings: Settings, endpoints: list[Endpoint], stop_event: threading.Event | None = None,
                      check_compliance: bool = True) -> ProcessResult:
    processor = Processor(settings)
    total = ProcessResult()
    for ep in endpoints:
        if stop_event is not None and stop_event.is_set():
            break
        try:
            result = processor.process_endpoint(ep, stop_event)
        except Exception as exc:
            log.error("%s: processing failed: %s", ep.name, exc)
            total.errors += 1
            continue
        total.add(result)
        if check_compliance and result.publication_ids:
            run_compliance(settings, publication_ids=result.publication_ids, stop_event=stop_event)
    return total


def run_compliance(settings: Settings, publication_ids=None, endpoint_ids=None, stop_event=None, progress=None) -> int:
    checker = ComplianceChecker.from_settings(settings)
    with db.connect(settings) as conn:
        db.ensure_schema(conn, db.load_all_mappings(settings))
        return checker.run(conn, publication_ids=publication_ids, endpoint_ids=endpoint_ids,
                           stop_event=stop_event, progress=progress)


class LiveLoader:
    """Loads harvested pages into the database while the harvest is running.

    ``notify(ep)`` is called by a harvest thread after each saved page. Loading
    runs in a separate small thread pool, so it never delays the requests of the
    harvester; pages that arrive while an endpoint is being loaded are picked up
    in the next round.
    """

    def __init__(self, settings: Settings, on_loaded=None, max_workers: int = 2):
        from concurrent.futures import ThreadPoolExecutor

        self.settings = settings
        self.on_loaded = on_loaded  # callable(endpoint, ProcessResult)
        self.stop_event = threading.Event()
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="loader")
        self._lock = threading.Lock()
        self._scheduled: set[str] = set()
        self._dirty: set[str] = set()
        self._idle = threading.Event()
        self._idle.set()

    def notify(self, ep: Endpoint) -> None:
        with self._lock:
            if ep.id in self._scheduled:
                self._dirty.add(ep.id)
                return
            self._scheduled.add(ep.id)
            self._idle.clear()
        self._executor.submit(self._run, ep)

    def busy(self) -> bool:
        with self._lock:
            return bool(self._scheduled)

    def wait_idle(self, timeout: float | None = None) -> bool:
        return self._idle.wait(timeout)

    def _run(self, ep: Endpoint) -> None:
        while True:
            try:
                result = process_endpoints(self.settings, [ep], self.stop_event)
                if self.on_loaded and (result.files or result.errors):
                    self.on_loaded(ep, result)
            except Exception:
                log.exception("%s: loading into the database failed", ep.name)
            with self._lock:
                if ep.id in self._dirty and not self.stop_event.is_set():
                    self._dirty.discard(ep.id)
                    continue
                self._dirty.discard(ep.id)
                self._scheduled.discard(ep.id)
                if not self._scheduled:
                    self._idle.set()
                return

    def shutdown(self) -> None:
        self.stop_event.set()
        self._executor.shutdown(wait=False, cancel_futures=True)


def reload_endpoints(settings: Settings, endpoints: list[Endpoint], stop_event: threading.Event | None = None) -> ProcessResult:
    """Load all harvested pages of the endpoints again (e.g. after a mapping change)."""
    from . import dedup

    processor = Processor(settings)
    for ep in endpoints:
        processor.restore_archives(ep)
    result = process_endpoints(settings, endpoints, stop_event)
    with db.connect(settings) as conn:
        dedup.rebuild(conn, settings)
    return result


SET_MATCH = ("EXISTS (SELECT 1 FROM unnest(string_to_array(coalesce(p.set_spec, ''), '; ')) AS s(spec) "
             "WHERE s.spec = %(set)s OR s.spec LIKE %(set)s || ':%%')")


def count_outside_set(settings: Settings, ep: Endpoint) -> tuple[int, int]:
    """(records of the endpoint outside its configured set, all records of the endpoint)."""
    with db.connect(settings) as conn:
        row = conn.execute(
            f"SELECT count(*) FILTER (WHERE NOT {SET_MATCH}), count(*) FROM publications p WHERE p.endpoint_id = %(ep)s",
            {"set": ep.set_spec, "ep": ep.id}).fetchone()
        return row[0], row[1]


def remove_outside_set(settings: Settings, ep: Endpoint) -> int:
    """Delete the publications of an endpoint that are not in its configured set (or a subset of it).

    Used after a set was configured for an endpoint that was harvested without one.
    """
    from . import dedup
    from .processor import Processor

    if not ep.set_spec:
        raise ValueError(f"{ep.name}: no set configured")
    with db.connect(settings) as conn:
        with conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (db.DATA_LOCK,))
            cur = conn.execute(f"DELETE FROM publications p WHERE p.endpoint_id = %(ep)s AND NOT {SET_MATCH}",
                               {"set": ep.set_spec, "ep": ep.id})
            removed = cur.rowcount
        Processor._delete_orphans(conn)
        dedup.rebuild(conn, settings)
    log.info("%s: %d publications outside set '%s' removed", ep.name, removed, ep.set_spec)
    return removed
