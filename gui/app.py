"""Main window."""
from __future__ import annotations

import logging
import sys
from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QMainWindow, QMessageBox, QTabWidget

from harvester import db, dedup
from harvester.config import EndpointStore, load_settings
from harvester.locks import ProcessLock
from harvester.logsetup import setup_logging
from harvester.manager import HarvestManager
from harvester.pipeline import LiveLoader
from harvester.state import load_state

from .common import AppContext, Bridge, QtLogHandler, run_background
from .compliance_tab import ComplianceTab
from .harvest_tab import HarvestTab
from .insights_tab import InsightsTab
from .stats_tab import StatsTab

log = logging.getLogger("harvester.gui")


class MainWindow(QMainWindow):
    def __init__(self, ctx: AppContext):
        super().__init__()
        self.ctx = ctx
        self.setWindowTitle("OAI-PMH Harvester")
        self.resize(1280, 800)

        def loaded(ep, result):
            # runs in a loader thread: hand over to the GUI thread through signals
            ctx.bridge.state_changed.emit(ep.id, load_state(ctx.settings.endpoint_dir(ep.id)).to_dict())
            ctx.bridge.data_changed.emit()

        self.loader = LiveLoader(ctx.settings, on_loaded=loaded)
        ctx.manager = HarvestManager(
            ctx.settings, ctx.store,
            on_state=lambda ep_id, st: ctx.bridge.state_changed.emit(ep_id, st),
            on_page=self.loader.notify,
            on_idle=lambda: ctx.bridge.harvest_idle.emit(),
        )

        tabs = QTabWidget()
        self.harvest_tab = HarvestTab(ctx)
        self.stats_tab = StatsTab(ctx)
        self.compliance_tab = ComplianceTab(ctx)
        self.insights_tab = InsightsTab(ctx)
        tabs.addTab(self.harvest_tab, "Harvest")
        tabs.addTab(self.stats_tab, "Statistics && query")
        tabs.addTab(self.compliance_tab, "Compliance")
        tabs.addTab(self.insights_tab, "Insights")
        tabs.currentChanged.connect(self._tab_changed)
        self.tabs = tabs
        self.setCentralWidget(tabs)

        # While pages are loaded every few seconds, refresh the visible statistics /
        # compliance tab at most every 10 seconds; hidden tabs refresh when opened.
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.setInterval(10_000)
        self._refresh_timer.timeout.connect(self._refresh_current)
        ctx.bridge.data_changed.connect(self._data_changed)

        self.statusBar().showMessage("Connecting to the database…")

        def db_ok(_):
            self.statusBar().showMessage("Database ready — checking for duplicate publications…")

            def rebuild():
                with db.connect(ctx.settings) as conn:
                    return dedup.rebuild(conn, ctx.settings)

            run_background(rebuild,
                           lambda r: (self.statusBar().showMessage("Database ready", 5000),
                                      ctx.bridge.data_changed.emit() if any(r.values()) else None),
                           lambda msg: log.error("duplicate check failed: %s", msg))

        def db_failed(msg):
            self.statusBar().showMessage(f"Database not available: {msg.splitlines()[0] if msg else msg}")
            log.error("database not available (%s); harvesting works, loading needs PostgreSQL", msg)

        run_background(lambda: db.init_database(ctx.settings), db_ok, db_failed)

    def _data_changed(self):
        if not self._refresh_timer.isActive():
            self._refresh_timer.start()

    def _refresh_current(self):
        widget = self.tabs.currentWidget()
        if widget in (self.stats_tab, self.compliance_tab, self.insights_tab):
            widget.refresh()

    def _tab_changed(self, index):
        self._refresh_current()

    def closeEvent(self, event):
        if self.ctx.manager.is_busy() or self.loader.busy():
            if QMessageBox.question(
                self, "Quit", "Harvesting or loading is in progress. Stop and quit? (It can be resumed later.)"
            ) != QMessageBox.Yes:
                event.ignore()
                return
        self.ctx.background_stop.set()
        self.ctx.manager.shutdown()
        self.loader.shutdown()
        event.accept()


def main() -> int:
    settings = load_settings()
    setup_logging(settings.data_dir / "logs", "harvester GUI")
    app = QApplication(sys.argv)
    app.setApplicationName("OAI-PMH Harvester")
    icon = QIcon(str(Path(__file__).with_name("icon.svg")))
    app.setWindowIcon(icon)  # window, task switcher and Dock
    bridge = Bridge()
    logging.getLogger("harvester").addHandler(QtLogHandler(bridge))
    instance = ProcessLock(settings.data_dir / ".gui.lock")
    if not instance.acquire():
        answer = QMessageBox.warning(
            None, "OAI-PMH Harvester is already running",
            f"Another harvester window is already open (process {instance.holder()}).\n\n"
            "Close that window first, or use it instead. Two windows cannot harvest or load the same "
            "endpoint at the same time; such an attempt is refused.",
            QMessageBox.Close | QMessageBox.Ignore, QMessageBox.Close)
        if answer != QMessageBox.Ignore:
            return 0
    ctx = AppContext(settings, EndpointStore(), bridge)
    window = MainWindow(ctx)
    window.show()
    code = app.exec()
    log.info("harvester GUI closed")
    return code
