"""Keep the Mac awake while harvesting (macOS ``caffeinate``).

``caffeinate -i -s -w <pid>`` prevents idle sleep (and system sleep while on power)
until it is stopped, or until this program ends. Closing the lid of a laptop still
puts it to sleep, unless an external display is connected. On other systems this
does nothing.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading

log = logging.getLogger("harvester.keepawake")


class KeepAwake:
    def __init__(self, enabled: bool = True):
        self.enabled = enabled and shutil.which("caffeinate") is not None
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()

    def start(self) -> None:
        with self._lock:
            if not self.enabled or (self._proc and self._proc.poll() is None):
                return
            try:
                self._proc = subprocess.Popen(["caffeinate", "-i", "-s", "-w", str(os.getpid())],
                                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                log.info("keeping the Mac awake while harvesting")
            except OSError as exc:
                log.warning("could not keep the Mac awake: %s", exc)
                self.enabled = False

    def stop(self) -> None:
        with self._lock:
            if self._proc and self._proc.poll() is None:
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
                log.info("the Mac may sleep again")
            self._proc = None

    @property
    def active(self) -> bool:
        return bool(self._proc and self._proc.poll() is None)
