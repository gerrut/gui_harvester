"""Minimal OAI-PMH 2.0 client with retries and rate limiting."""
from __future__ import annotations

import logging
import threading
import time
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse

import requests
from lxml import etree

from .ratelimit import RateLimiter

log = logging.getLogger("harvester.oai")

OAI_NS = "http://www.openarchives.org/OAI/2.0/"
NS = {"oai": OAI_NS}
RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}


def make_parser() -> etree.XMLParser:
    # lxml parsers must not be shared between threads, so create one per use.
    return etree.XMLParser(huge_tree=True, resolve_entities=False, no_network=True)


class StopRequested(Exception):
    """The user asked to stop harvesting."""


class HarvestError(Exception):
    """A non recoverable error (after retries)."""


class OAIProtocolError(HarvestError):
    def __init__(self, code: str, message: str):
        super().__init__(f"OAI error '{code}': {message}")
        self.code = code
        self.message = message


class _Transient(Exception):
    def __init__(self, msg: str, retry_after: float | None = None):
        super().__init__(msg)
        self.retry_after = retry_after


def _retry_after(resp: requests.Response) -> float | None:
    value = resp.headers.get("Retry-After")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        return max(0.0, parsedate_to_datetime(value).timestamp() - time.time())
    except (TypeError, ValueError):
        return None


def oai_error(root: etree._Element) -> tuple[str, str] | None:
    err = root.find("oai:error", NS)
    if err is None:
        return None
    return err.get("code", "unknown"), (err.text or "").strip()


class OAIClient:
    def __init__(
        self,
        url: str,
        limiter: RateLimiter,
        stop_event: threading.Event | None = None,
        max_retries: int = 5,
        backoff: float = 10,
        backoff_max: float = 300,
        timeout: float = 120,
        user_agent: str = "OAI-PMH-Harvester/1.0",
        on_retry=None,
    ):
        self.url = url
        self.host = urlparse(url).netloc.lower() or url
        self.limiter = limiter
        self.stop_event = stop_event or threading.Event()
        self.max_retries = max_retries
        self.backoff = backoff
        self.backoff_max = backoff_max
        self.timeout = timeout
        self.on_retry = on_retry
        self.session = requests.Session()
        self.session.headers["User-Agent"] = user_agent

    def request(self, **params) -> tuple[bytes, etree._Element]:
        """Perform one OAI request, retrying transient failures."""
        attempt = 0
        while True:
            if self.stop_event.is_set():
                raise StopRequested()
            if not self.limiter.acquire(self.host, self.stop_event):
                raise StopRequested()
            try:
                resp = self.session.get(self.url, params=params, timeout=self.timeout)
                if resp.status_code in RETRY_STATUS:
                    raise _Transient(f"HTTP {resp.status_code}", _retry_after(resp))
                if resp.status_code >= 400:
                    raise HarvestError(f"HTTP {resp.status_code} for {resp.url}")
                content = resp.content
                try:
                    root = etree.fromstring(content, make_parser())
                except etree.XMLSyntaxError as exc:
                    raise _Transient(f"invalid XML in response: {exc}") from exc
                return content, root
            except (requests.RequestException, _Transient) as exc:
                attempt += 1
                if attempt > self.max_retries:
                    raise HarvestError(f"giving up after {self.max_retries} retries: {exc}") from exc
                delay = getattr(exc, "retry_after", None)
                if delay is None:
                    delay = min(self.backoff * 2 ** (attempt - 1), self.backoff_max)
                delay = min(delay, 3600)
                log.warning("%s: %s - retry %d/%d in %.0fs", self.host, exc, attempt, self.max_retries, delay)
                if self.on_retry:
                    self.on_retry(attempt, str(exc))
                if self.stop_event.wait(delay):
                    raise StopRequested()

    def checked(self, **params) -> tuple[bytes, etree._Element]:
        content, root = self.request(**params)
        err = oai_error(root)
        if err:
            raise OAIProtocolError(*err)
        return content, root

    # --- convenience verbs (used by the GUI endpoint dialog) ---------------
    def identify(self) -> dict:
        _, root = self.checked(verb="Identify")
        ident = root.find("oai:Identify", NS)
        get = lambda tag: (ident.findtext(f"oai:{tag}", default="", namespaces=NS) or "").strip()
        return {
            "repositoryName": get("repositoryName"),
            "baseURL": get("baseURL"),
            "protocolVersion": get("protocolVersion"),
            "earliestDatestamp": get("earliestDatestamp"),
            "deletedRecord": get("deletedRecord"),
            "granularity": get("granularity"),
            "adminEmail": get("adminEmail"),
        }

    def list_metadata_formats(self) -> list[str]:
        _, root = self.checked(verb="ListMetadataFormats")
        return [
            (e.text or "").strip()
            for e in root.iterfind("oai:ListMetadataFormats/oai:metadataFormat/oai:metadataPrefix", NS)
        ]

    def list_sets(self, max_pages: int = 20) -> list[tuple[str, str]]:
        sets: list[tuple[str, str]] = []
        params = {"verb": "ListSets"}
        for _ in range(max_pages):
            _, root = self.request(**params)
            err = oai_error(root)
            if err:
                if err[0] == "noSetHierarchy":
                    return sets
                raise OAIProtocolError(*err)
            for s in root.iterfind("oai:ListSets/oai:set", NS):
                sets.append(
                    (
                        (s.findtext("oai:setSpec", default="", namespaces=NS) or "").strip(),
                        (s.findtext("oai:setName", default="", namespaces=NS) or "").strip(),
                    )
                )
            token = root.findtext("oai:ListSets/oai:resumptionToken", namespaces=NS)
            if not token or not token.strip():
                break
            params = {"verb": "ListSets", "resumptionToken": token.strip()}
        return sets
