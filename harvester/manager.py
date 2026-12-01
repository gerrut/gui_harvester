"""Multi threaded harvesting of OAI-PMH endpoints.

* One worker thread harvests one endpoint at a time (the ListRecords chain of
  an endpoint is sequential because of resumption tokens).
* Endpoints are queued interleaved by host, so parallel threads work on
  different servers; endpoints on the same host share one rate limit
  (default: max 3 requests within 15 seconds).
* Every response page is written to data/<endpoint>/ before the resumption
  token is stored, so a failed or stopped harvest can be resumed.
"""
from __future__ import annotations

import logging
import os
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Callable

from .config import Endpoint, EndpointStore, Settings
from .oai import NS, HarvestError, OAIClient, OAIProtocolError, StopRequested, oai_error
from .keepawake import KeepAwake
from .locks import ProcessLock
from .ratelimit import RateLimiter
from .state import HarvestState, load_state, save_state, utcnow_iso

log = logging.getLogger("harvester.manager")

MODES = ("harvest", "incremental", "full")
# harvest:     resume an unfinished harvest, otherwise a full harvest
# incremental: resume an unfinished harvest, otherwise harvest records changed since the last successful harvest
# full:        discard any unfinished harvest and harvest everything


def interleave_by_host(endpoints: list[Endpoint]) -> list[Endpoint]:
    groups: "OrderedDict[str, list[Endpoint]]" = OrderedDict()
    for ep in endpoints:
        groups.setdefault(ep.host, []).append(ep)
    result: list[Endpoint] = []
    while any(groups.values()):
        for host in list(groups):
            if groups[host]:
                result.append(groups[host].pop(0))
    return result


def format_from(date: str, granularity: str | None) -> str:
    """Format a UTC datestamp for the OAI 'from' argument, respecting the repository granularity."""
    if not granularity or granularity.upper() == "YYYY-MM-DD" or len(date) <= 10:
        return date[:10]
    return date


class HarvestManager:
    def __init__(
        self,
        settings: Settings,
        store: EndpointStore,
        on_state: Callable[[str, dict], None] | None = None,
        on_page: Callable[[Endpoint], None] | None = None,
        on_idle: Callable[[], None] | None = None,
    ):
        self.settings = settings
        self.store = store
        self.on_state = on_state
        self.on_page = on_page  # called after every saved page (live loading into the database)
        self.on_idle = on_idle
        h = settings.harvest
        self.limiter = RateLimiter(h["rate_limit"]["max_requests"], h["rate_limit"]["window_seconds"])
        self.stop_event = threading.Event()
        self._lock = threading.Lock()
        self._active: set[str] = set()
        self._executor = ThreadPoolExecutor(max_workers=max(1, int(h["max_threads"])), thread_name_prefix="harvest")
        self.keep_awake = KeepAwake(bool(h.get("keep_awake", True)))

    # ------------------------------------------------------------------ API
    def active(self) -> set[str]:
        with self._lock:
            return set(self._active)

    def is_busy(self) -> bool:
        with self._lock:
            return bool(self._active)

    def start(self, endpoints: list[Endpoint], mode: str = "harvest") -> list[str]:
        if mode not in MODES:
            raise ValueError(f"unknown mode {mode}")
        with self._lock:
            if self.stop_event.is_set():
                if self._active:
                    raise RuntimeError("Still stopping the previous harvest, please wait a moment.")
                self.stop_event.clear()
            todo = interleave_by_host([ep for ep in endpoints if ep.id not in self._active])
            for ep in todo:
                self._active.add(ep.id)
        if todo:
            self.keep_awake.start()  # no sleep while harvesting (released when all harvests are done)
        for ep in todo:
            st = load_state(self.settings.endpoint_dir(ep.id))
            st.status = "queued"
            self._emit(ep, st)
            self._executor.submit(self._run, ep, mode)
        return [ep.id for ep in todo]

    def stop(self) -> None:
        self.stop_event.set()

    def shutdown(self) -> None:
        self.stop_event.set()
        self._executor.shutdown(wait=False, cancel_futures=True)
        self.keep_awake.stop()

    def make_client(self, url: str, stop_event: threading.Event | None = None, on_retry=None, max_retries=None) -> OAIClient:
        h = self.settings.harvest
        return OAIClient(
            url,
            self.limiter,
            stop_event or self.stop_event,
            max_retries=h["max_retries"] if max_retries is None else max_retries,
            backoff=h["retry_backoff_seconds"],
            backoff_max=h["retry_backoff_max_seconds"],
            timeout=h["timeout_seconds"],
            user_agent=h["user_agent"],
            on_retry=on_retry,
        )

    # ------------------------------------------------------------ internals
    def _emit(self, ep: Endpoint, state: HarvestState) -> None:
        if self.on_state:
            try:
                self.on_state(ep.id, state.to_dict())
            except Exception:  # never let the GUI break a harvest
                log.exception("state callback failed")

    def _page_saved(self, ep: Endpoint) -> None:
        if self.on_page and self.settings.harvest.get("process_during_harvest", True):
            try:
                self.on_page(ep)
            except Exception:
                log.exception("%s: could not schedule loading into the database", ep.name)

    def _run(self, ep: Endpoint, mode: str) -> None:
        try:
            self.harvest_endpoint(ep, mode)
            self._page_saved(ep)  # make sure everything harvested is loaded
        except Exception:
            log.exception("%s: unexpected error", ep.name)
        finally:
            with self._lock:
                self._active.discard(ep.id)
                idle = not self._active
            if idle:
                self.keep_awake.stop()
            if idle and self.on_idle:
                self.on_idle()

    def harvest_endpoint(self, ep: Endpoint, mode: str = "harvest") -> bool:
        """Harvest one endpoint. Returns True when the harvest completed.

        A lock file makes sure that no other program (a second GUI window or the
        command line) harvests the same endpoint at the same time: that would
        double the request rate and make both programs overwrite each other's state.
        """
        ep_dir = self.settings.endpoint_dir(ep.id)
        lock = ProcessLock(ep_dir / ".harvest.lock")
        if not lock.acquire():
            st = load_state(ep_dir)  # shown only, never saved: the other program owns the state
            st.last_error = (f"not started: this endpoint is already being harvested by another harvester "
                             f"program (process {lock.holder()})")
            log.error("%s: %s", ep.name, st.last_error)
            self._emit(ep, st)
            return False
        try:
            return self._harvest_locked(ep, mode)
        finally:
            lock.release()

    def _harvest_locked(self, ep: Endpoint, mode: str) -> bool:
        ep_dir = self.settings.endpoint_dir(ep.id)
        (ep_dir / "processed").mkdir(parents=True, exist_ok=True)
        st = load_state(ep_dir)

        def on_retry(attempt: int, message: str) -> None:
            st.run_retries += 1
            st.total_retries += 1
            st.last_error = f"retry {attempt}: {message}"
            save_state(ep_dir, st)
            self._emit(ep, st)

        client = self.make_client(ep.url, on_retry=on_retry)

        if self.stop_event.is_set():
            st.status = "stopped" if st.resumption_token else "idle"
            save_state(ep_dir, st)
            self._emit(ep, st)
            return False

        resuming = st.resumable and mode != "full"
        if resuming and st.run_set is not None and (st.run_set, st.run_prefix) != (ep.set_spec, ep.metadata_prefix):
            log.warning("%s: set or metadataPrefix changed since the unfinished harvest; starting a new harvest "
                        "instead of resuming", ep.name)
            resuming = False
        if resuming:
            log.info("%s: resuming harvest %s at page %d", ep.name, st.run_id, st.page + 1)
        else:
            st.mode = "full"
            st.from_date = None
            if mode == "incremental" and st.last_successful_harvest:
                st.mode = "incremental"
                if st.granularity is None:
                    try:
                        st.granularity = client.identify().get("granularity") or "YYYY-MM-DD"
                    except StopRequested:
                        raise
                    except HarvestError as exc:
                        log.warning("%s: Identify failed (%s), using day granularity", ep.name, exc)
                        st.granularity = "YYYY-MM-DD"
                st.from_date = format_from(st.last_successful_harvest, st.granularity)
            st.run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
            st.run_set, st.run_prefix = ep.set_spec, ep.metadata_prefix
            st.run_started = utcnow_iso()
            st.resumption_token = None
            st.run_response_date = None
            st.page = 0
            st.run_records = st.run_deleted = st.run_retries = 0
            st.complete_list_size = st.cursor = None
            log.info(
                "%s: starting %s harvest%s", ep.name, st.mode, f" from {st.from_date}" if st.from_date else ""
            )
        st.status = "running"
        st.last_error = ""
        save_state(ep_dir, st)
        self._emit(ep, st)

        bad_token_restarts = 0
        try:
            while True:
                if st.resumption_token:
                    params = {"verb": "ListRecords", "resumptionToken": st.resumption_token}
                else:
                    params = {"verb": "ListRecords", "metadataPrefix": ep.metadata_prefix}
                    if ep.set_spec:
                        params["set"] = ep.set_spec
                    if st.from_date:
                        params["from"] = st.from_date
                content, root = client.request(**params)
                if st.run_response_date is None:
                    st.run_response_date = (root.findtext("oai:responseDate", namespaces=NS) or "").strip() or utcnow_iso()

                err = oai_error(root)
                if err:
                    code, message = err
                    if code == "noRecordsMatch":
                        log.info("%s: no (new) records", ep.name)
                        break
                    if code == "badResumptionToken" and st.resumption_token and bad_token_restarts < 1:
                        bad_token_restarts += 1
                        log.warning("%s: resumption token expired, restarting the list from the beginning", ep.name)
                        st.resumption_token = None
                        continue
                    raise OAIProtocolError(code, message)

                list_records = root.find("oai:ListRecords", NS)
                if list_records is None:
                    raise HarvestError("response contains neither ListRecords nor an error")
                records = list_records.findall("oai:record", NS)
                deleted = sum(1 for r in records if r.find("oai:header", NS) is not None and r.find("oai:header", NS).get("status") == "deleted")

                st.page += 1
                if records:
                    self._write_page(ep_dir, f"{st.run_id}_p{st.page:05d}.xml", content)
                st.run_records += len(records)
                st.run_deleted += deleted
                st.total_records += len(records)
                st.total_deleted += deleted

                token_el = list_records.find("oai:resumptionToken", NS)
                token = (token_el.text or "").strip() if token_el is not None and token_el.text else ""
                if token_el is not None:
                    size = token_el.get("completeListSize")
                    cursor = token_el.get("cursor")
                    st.complete_list_size = int(size) if size and size.isdigit() else st.complete_list_size
                    st.cursor = int(cursor) if cursor and cursor.isdigit() else None
                st.resumption_token = token or None
                save_state(ep_dir, st)
                self._emit(ep, st)
                if records:
                    self._page_saved(ep)
                if not token:
                    break

            st.status = "completed"
            st.last_successful_harvest = st.run_response_date or st.run_started
            st.last_successful_run_finished = utcnow_iso()
            st.last_successful_run_records = st.run_records
            st.resumption_token = None
            st.last_error = ""
            log.info("%s: harvest completed, %d records (%d deleted) in %d pages", ep.name, st.run_records, st.run_deleted, st.page)
            return True
        except StopRequested:
            st.status = "stopped"
            log.info("%s: stopped at page %d (can be resumed)", ep.name, st.page)
            return False
        except HarvestError as exc:
            st.status = "failed"
            st.last_error = str(exc)
            log.error("%s: harvest failed: %s", ep.name, exc)
            return False
        except Exception as exc:
            st.status = "failed"
            st.last_error = f"{type(exc).__name__}: {exc}"
            log.exception("%s: harvest failed", ep.name)
            return False
        finally:
            save_state(ep_dir, st)
            self._emit(ep, st)

    @staticmethod
    def _write_page(ep_dir, name: str, content: bytes) -> None:
        path = ep_dir / name
        tmp = ep_dir / (name + ".part")
        with open(tmp, "wb") as fh:
            fh.write(content)
        os.replace(tmp, path)
