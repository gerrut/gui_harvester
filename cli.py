#!/usr/bin/env python3
"""Command line interface (for cron jobs / servers without a display).

    python cli.py list
    python cli.py harvest [--mode harvest|incremental|full] [ENDPOINT_ID ...]
    python cli.py process [ENDPOINT_ID ...]
    python cli.py reload [ENDPOINT_ID ...]
    python cli.py compliance [ENDPOINT_ID ...]
    python cli.py init-db
"""
import argparse
import logging
import signal
import sys
import threading

from harvester import db, pipeline
from harvester.config import EndpointStore, load_settings
from harvester.manager import MODES, HarvestManager
from harvester.logsetup import setup_logging
from harvester.state import load_state


def main() -> int:
    parser = argparse.ArgumentParser(description="OAI-PMH harvester")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="list endpoints and their harvest state")
    h = sub.add_parser("harvest", help="harvest endpoints (default: all enabled)")
    h.add_argument("--mode", choices=MODES, default="harvest")
    h.add_argument("--no-process", action="store_true", help="do not load pages into the database while harvesting")
    h.add_argument("endpoints", nargs="*")
    p = sub.add_parser("process", help="load harvested files into the database")
    p.add_argument("endpoints", nargs="*")
    r = sub.add_parser("reload", help="load all harvested files again (after a mapping change)")
    r.add_argument("endpoints", nargs="*")
    c = sub.add_parser("compliance", help="run the compliance check")
    c.add_argument("endpoints", nargs="*")
    sub.add_parser("init-db", help="create / update the database schema")
    sub.add_parser("dedup", help="recompute the duplicate links between publications")
    args = parser.parse_args()

    settings = load_settings()
    setup_logging(settings.data_dir / "logs", f"harvester command line ({args.command})")
    store = EndpointStore()

    def select(ids, enabled_only=True):
        if not ids:
            return [e for e in store.endpoints if e.enabled or not enabled_only]
        eps = [store.get(i) for i in ids]
        missing = [i for i, e in zip(ids, eps) if e is None]
        if missing:
            sys.exit(f"unknown endpoint(s): {', '.join(missing)}")
        return eps

    if args.command == "list":
        for ep in store.endpoints:
            st = load_state(settings.endpoint_dir(ep.id))
            print(f"{ep.id:30} {st.status:10} total={st.total_records:<8} last={st.last_successful_harvest or '-':22} {ep.url}")
        return 0

    if args.command == "dedup":
        from harvester import dedup
        with db.connect(settings) as conn:
            db.ensure_schema(conn, db.load_all_mappings(settings))
            print(dedup.rebuild(conn, settings))
            for ep_id, records, dups, shared in dedup.summary(conn):
                print(f"{ep_id:40} records={records:<8} duplicates={dups:<8} also in another repository={shared}")
        return 0

    if args.command == "init-db":
        db.init_database(settings)
        print("database schema is up to date")
        return 0

    if args.command == "process":
        r = pipeline.process_endpoints(settings, select(args.endpoints, enabled_only=False))
        print(f"{r.files} files, {r.upserted} stored, {r.deleted} deleted, {r.errors} errors")
        return 0 if not r.errors else 1

    if args.command == "reload":
        r = pipeline.reload_endpoints(settings, select(args.endpoints, enabled_only=False))
        print(f"{r.files} files, {r.upserted} stored, {r.deleted} deleted, {r.errors} errors")
        return 0 if not r.errors else 1

    if args.command == "compliance":
        ids = [e.id for e in select(args.endpoints, enabled_only=False)] if args.endpoints else None
        n = pipeline.run_compliance(settings, endpoint_ids=ids)
        print(f"{n} publications checked")
        return 0

    # harvest
    settings.harvest["process_during_harvest"] = not args.no_process
    done = threading.Event()
    loader = pipeline.LiveLoader(settings)
    manager = HarvestManager(settings, store, on_page=loader.notify, on_idle=done.set)

    def interrupt(*_):
        print("stopping…")
        manager.stop()
        loader.stop_event.set()

    signal.signal(signal.SIGINT, interrupt)
    eps = select(args.endpoints)
    if not eps:
        print("no endpoints")
        return 0
    manager.start(eps, args.mode)
    while not done.wait(1):
        pass
    loader.wait_idle()
    failed = [ep.id for ep in eps if load_state(settings.endpoint_dir(ep.id)).status != "completed"]
    if failed:
        print(f"not completed: {', '.join(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
