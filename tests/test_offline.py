"""Tests that run without a database or network:  python -m pytest tests"""
import sys
import threading
import time
from pathlib import Path

from lxml import etree

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from harvester.compliance import ComplianceChecker, ComplianceConfig  # noqa: E402
from harvester.manager import format_from, interleave_by_host  # noqa: E402
from harvester.config import Endpoint  # noqa: E402
from harvester.mapping import Mapping  # noqa: E402
from harvester.oai import NS  # noqa: E402
from harvester.ratelimit import RateLimiter  # noqa: E402

SAMPLE = Path(__file__).parent / "sample_nl_didl.xml"


def _records():
    return etree.parse(str(SAMPLE)).getroot().findall("oai:ListRecords/oai:record", NS)


def _extract():
    mapping = Mapping.load(ROOT / "config" / "mapping_nl_didl.yaml")
    return mapping.extract(_records()[0])


def test_publication_fields():
    pub, authors, files = _extract()
    assert pub["title"] == "Harvesting metadata at scale"
    assert pub["subtitle"] == "A case study"
    assert pub["title_translated"] == "Metadata oogsten op schaal"
    assert pub["publication_type"] == "article"
    assert pub["urn_nbn"] == "urn:nbn:nl:ui:12-1234"
    assert pub["date_issued"] == "2026-05"
    assert pub["subjects"] == "OAI-PMH; metadata"
    assert pub["abstract"] == "This article describes harvesting."
    assert pub["host_title"] == "Journal of Repositories"
    assert pub["host_issn"] == "1234-567X"
    assert (pub["host_volume"], pub["host_issue"], pub["start_page"], pub["end_page"]) == ("12", "3", "45", "67")
    assert pub["access_rights"] == "http://purl.org/eprint/accessRights/OpenAccess"
    assert pub["human_start_page"] == "https://repository.example.org/record/1234"
    assert pub["isbn"] is None


def test_authors_and_files():
    _, authors, files = _extract()
    assert [a.attrs["full_name"] for a in authors] == ["Jansen, J.", "de Vries, A.B."]
    assert authors[0].attrs["dai"] == "123456789"
    assert authors[0].key == "orcid=|dai=123456789|isni=|full_name=jansen, j."
    assert authors[1].attrs["orcid"] == "0000-0002-1825-0097"
    assert authors[1].key == "orcid=0000-0002-1825-0097|dai=|isni=|full_name=de vries, a.b."
    assert authors[0].link == {"role": "aut", "affiliation": "Example University"}
    assert len(files) == 1
    f = files[0]
    assert f.attrs["url"] == "https://repository.example.org/files/1234/article%20final.pdf"
    assert f.attrs["file_name"] == "article final.pdf"
    assert f.attrs["mime_type"] == "application/pdf"
    assert f.attrs["version"] == "publishedVersion"


def test_author_matching_needs_all_fields():
    mapping = Mapping.load(ROOT / "config" / "mapping_nl_didl.yaml")
    record = _records()[0]
    mods = record.find(".//{http://www.loc.gov/mods/v3}mods")
    base_key = mapping.extract(record)[1][0].key
    # same DAI, different name -> different author
    family = mods.find("{http://www.loc.gov/mods/v3}name/{http://www.loc.gov/mods/v3}namePart")
    family.text = "Janssen"
    assert mapping.extract(record)[1][0].key != base_key
    # same name and DAI, but an ORCID added -> different author
    family.text = "Jansen"
    assert mapping.extract(record)[1][0].key == base_key
    name = mods.find("{http://www.loc.gov/mods/v3}name")
    etree.SubElement(name, "{http://www.loc.gov/mods/v3}nameIdentifier", type="orcid").text = "0000-0001-2345-6789"
    assert mapping.extract(record)[1][0].key != base_key


def test_compliance_rules():
    pub, authors, files = _extract()
    config = ComplianceConfig.load(ROOT / "config" / "compliance.yaml")
    checker = ComplianceChecker(config)
    pub["id"] = 1
    author_rows = [dict(a.attrs, **a.link) for a in authors]
    file_rows = [dict(f.attrs, **f.link) for f in files]
    results = {r[1]: r for r in checker.check_publication(pub, author_rows, file_rows)}
    assert results["title"][2] == "ok"
    assert results["host_issn"][2] == "ok"
    assert results["doi"][2] == "ok"
    assert results["files.access_rights"][2] == "ok"
    assert results["authors.orcid"][2] == "ok"
    # article without a host title -> error; bad ISSN -> warning
    pub2 = dict(pub, host_title=None, host_issn="12345")
    results = {r[1]: r for r in checker.check_publication(pub2, author_rows, file_rows)}
    assert results["host_title"][2] == "error" and results["host_title"][4] == "empty"
    assert results["host_issn"][2] == "warning"
    # books get the book rules
    book = dict(pub, publication_type="book", isbn="978-90-1234-567-8")
    results = {r[1]: r for r in checker.check_publication(book, author_rows, file_rows)}
    assert "host_title" not in results
    assert results["isbn"][2] == "ok"
    # too many values
    pub3 = dict(pub, date_issued="2020; 2021")
    results = {r[1]: r for r in checker.check_publication(pub3, author_rows, file_rows)}
    assert results["date_issued"][2] == "error" and "max 1" in results["date_issued"][4]


def test_oai_dc_mapping_loads():
    Mapping.load(ROOT / "config" / "mapping_oai_dc.yaml")


def test_rate_limiter():
    limiter = RateLimiter(3, 0.5)
    start = time.monotonic()
    for _ in range(4):
        assert limiter.acquire("host")
    assert time.monotonic() - start >= 0.45
    stop = threading.Event()
    stop.set()
    for _ in range(3):
        limiter.acquire("other")
    assert limiter.acquire("other", stop) is False


def test_rate_limiter_spreads_requests_evenly():
    limiter = RateLimiter(3, 0.6)  # -> one request every 0.2 s, not a burst of 3
    times = []
    for _ in range(4):
        limiter.acquire("host")
        times.append(time.monotonic())
    gaps = [b - a for a, b in zip(times, times[1:])]
    assert all(g >= 0.19 for g in gaps), gaps
    # other hosts are not delayed
    start = time.monotonic()
    limiter.acquire("other-host")
    assert time.monotonic() - start < 0.05


def test_helpers():
    eps = [Endpoint("a", "a", "https://x.org/oai"), Endpoint("b", "b", "https://x.org/oai"),
           Endpoint("c", "c", "https://y.org/oai")]
    assert [e.id for e in interleave_by_host(eps)] == ["a", "c", "b"]
    assert format_from("2026-11-19T10:00:00Z", "YYYY-MM-DD") == "2026-11-19"
    assert format_from("2026-11-19T10:00:00Z", "YYYY-MM-DDThh:mm:ssZ") == "2026-11-19T10:00:00Z"


def test_process_lock_between_processes(tmp_path):
    import subprocess
    from harvester.locks import ProcessLock

    lock_file = tmp_path / ".harvest.lock"
    holder = subprocess.Popen(
        [sys.executable, "-c",
         "import sys, time; sys.path.insert(0, sys.argv[1]); from harvester.locks import ProcessLock; "
         "l = ProcessLock(sys.argv[2]); assert l.acquire(); print('locked', flush=True); time.sleep(30)",
         str(ROOT), str(lock_file)],
        stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "locked"
        lock = ProcessLock(lock_file)
        assert lock.acquire() is False  # held by the other process
        assert lock.holder() == str(holder.pid)
    finally:
        holder.kill()
        holder.wait()
    assert lock.acquire() is True  # released automatically when that process ended
    lock.release()


def test_compliance_keeps_values_with_semicolon():
    config = ComplianceConfig.load(ROOT / "config" / "compliance.yaml")
    checker = ComplianceChecker(config)
    rule = config.rules_for("article")["doi"]
    sici = "10.1002/(SICI)1097-4636(199603)30:3<351::AID-JBM9>3.0.CO;2-C"
    assert checker._split(sici, rule) == [sici]
    assert checker._split("a; b", rule) == ["a", "b"]
