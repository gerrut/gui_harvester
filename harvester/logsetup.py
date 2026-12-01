"""Logging to the console and to data/logs/harvester.log (rotating, 5 x 5 MB)."""
from __future__ import annotations

import logging
import logging.handlers
import os
import signal
import sys
import threading

FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"


def setup_logging(log_dir, program: str) -> logging.Logger:
    log_dir.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if not any(isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler) for h in root.handlers):
        console = logging.StreamHandler()
        console.setFormatter(logging.Formatter(FORMAT))
        root.addHandler(console)
    fh = logging.handlers.RotatingFileHandler(log_dir / "harvester.log", maxBytes=5_000_000, backupCount=5,
                                              encoding="utf-8")
    fh.setFormatter(logging.Formatter(FORMAT))
    root.addHandler(fh)
    log = logging.getLogger("harvester")

    # record crashes and the reason the program ends
    def excepthook(exc_type, exc, tb):
        logging.getLogger("harvester").critical("unhandled error", exc_info=(exc_type, exc, tb))
        sys.__excepthook__(exc_type, exc, tb)

    def thread_excepthook(args):
        logging.getLogger("harvester").critical("unhandled error in thread %s", args.thread and args.thread.name,
                                                exc_info=(args.exc_type, args.exc_value, args.exc_traceback))

    sys.excepthook = excepthook
    threading.excepthook = thread_excepthook
    for sig in (signal.SIGHUP, signal.SIGTERM):
        previous = signal.getsignal(sig)

        def handler(signum, frame, previous=previous):
            logging.getLogger("harvester").warning(
                "%s received signal %s (%s) and ends", program, signum,
                "terminal closed" if signum == signal.SIGHUP else "asked to stop")
            if callable(previous):
                previous(signum, frame)
            else:
                os._exit(128 + signum)

        signal.signal(sig, handler)
    log.info("%s started (process %d)", program, os.getpid())
    return log
