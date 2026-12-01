"""Harvest tab: endpoints, harvest progress and log."""
from __future__ import annotations

import logging

from PySide6.QtCore import Qt
from PySide6.QtGui import QAction, QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QFrame, QHBoxLayout, QHeaderView, QLabel, QMenu, QMessageBox, QPlainTextEdit,
    QPushButton, QSplitter, QTableWidget, QTableWidgetItem, QToolButton, QVBoxLayout, QWidget,
)

from harvester import pipeline
from harvester.state import load_state

from .common import AppContext, run_background
from .endpoint_dialog import EndpointDialog

log = logging.getLogger("harvester.gui")

COLUMNS = ["Name", "Set", "Prefix", "Status", "Progress", "Retries", "Harvested", "Waiting",
           "Last successful harvest", "Last error"]
C_NAME, C_SET, C_PREFIX, C_STATUS, C_PROGRESS, C_RETRIES, C_TOTAL, C_WAITING, C_LAST, C_ERROR = range(len(COLUMNS))

MODES = [
    ("Harvest", "harvest", "Resume an unfinished harvest, otherwise harvest all records"),
    ("Check for new records", "incremental", "Harvest records added, changed or deleted since the last successful harvest"),
    ("Full re-harvest", "full", "Discard an unfinished harvest and harvest all records again"),
]
STATUS_COLORS = {
    "running": QColor("#cfe2ff"),
    "queued": QColor("#e2e3e5"),
    "completed": QColor("#d1e7dd"),
    "failed": QColor("#f8d7da"),
    "stopped": QColor("#fff3cd"),
}


def _n(value) -> str:
    return f"{value:,}".replace(",", ".") if isinstance(value, int) else str(value or "")


def _separator() -> QFrame:
    line = QFrame()
    line.setFrameShape(QFrame.VLine)
    line.setFrameShadow(QFrame.Sunken)
    return line


class HarvestTab(QWidget):
    def __init__(self, ctx: AppContext, parent=None):
        super().__init__(parent)
        self.ctx = ctx
        self._stopping = False

        # --- toolbar: one compact row ----------------------------------------
        def tool(text, slot, tip):
            b = QToolButton()
            b.setText(text)
            b.setToolTip(tip)
            b.setToolButtonStyle(Qt.ToolButtonTextOnly)
            b.clicked.connect(slot)
            return b

        add = tool("Add…", self.add_endpoint, "Add an endpoint")
        edit = tool("Edit…", self.edit_endpoint, "Edit the selected endpoint (or double click it)")
        remove = tool("Remove", self.remove_endpoint, "Remove the selected endpoints from the configuration")

        self.mode = QComboBox()
        for label, mode, tip in MODES:
            self.mode.addItem(label, mode)
            self.mode.setItemData(self.mode.count() - 1, tip, Qt.ToolTipRole)
        self.mode.setToolTip("What the Start button does")

        self.start_stop = QPushButton()
        self.start_stop.setDefault(True)
        self.start_stop.setMinimumWidth(170)
        self.start_stop.clicked.connect(self.start_or_stop)

        more = QToolButton()
        more.setText("More ▾")
        more.setStyleSheet("QToolButton::menu-indicator { image: none; width: 0px; }")
        more.setPopupMode(QToolButton.InstantPopup)
        menu = QMenu(more)
        menu.addAction("Load waiting files into the database", self.process)
        menu.addAction("Re-run compliance check (all publications)", self.compliance)
        menu.addAction("Reload all harvested files (after a mapping change)…", self.reload)
        menu.addSeparator()
        self.live_action = QAction("Load into the database while harvesting", menu, checkable=True)
        self.live_action.setChecked(bool(ctx.settings.harvest.get("process_during_harvest", True)))
        self.live_action.toggled.connect(lambda v: ctx.settings.harvest.__setitem__("process_during_harvest", v))
        menu.addAction(self.live_action)
        more.setMenu(menu)

        self.summary = QLabel("")
        self.summary.setTextInteractionFlags(Qt.TextSelectableByMouse)

        bar = QHBoxLayout()
        bar.setSpacing(6)
        for w in (add, edit, remove, _separator(), self.mode, self.start_stop, more):
            bar.addWidget(w)
        bar.addSpacing(12)
        bar.addWidget(self.summary, 1)

        # --- endpoints table ---------------------------------------------------
        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setWordWrap(False)
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Interactive)
        header.setStretchLastSection(True)
        self.table.doubleClicked.connect(lambda _: self.edit_endpoint())
        self.table.itemSelectionChanged.connect(self.update_controls)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._context_menu)

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(5000)
        self.log_view.setPlaceholderText("Log")

        splitter = QSplitter(Qt.Vertical)
        splitter.addWidget(self.table)
        splitter.addWidget(self.log_view)
        splitter.setSizes([420, 180])

        layout = QVBoxLayout(self)
        layout.addLayout(bar)
        layout.addWidget(splitter)

        ctx.bridge.state_changed.connect(self.on_state)
        ctx.bridge.log_message.connect(self.log_view.appendPlainText)
        ctx.bridge.harvest_idle.connect(self._harvest_idle)
        self.refresh_table()

    # ------------------------------------------------------------- controls
    def update_controls(self):
        busy = self.ctx.manager.is_busy() if self.ctx.manager else False
        if busy:
            self.start_stop.setText("Stopping…" if self._stopping else "■  Stop")
            self.start_stop.setEnabled(not self._stopping)
            self.start_stop.setToolTip("Stop all harvests (they can be resumed later)")
            self.mode.setEnabled(False)
        else:
            n = len(self.selected_endpoints())
            enabled = sum(1 for e in self.ctx.store.endpoints if e.enabled)
            self.start_stop.setText(f"▶  Start ({n} selected)" if n else f"▶  Start (all {enabled})")
            self.start_stop.setEnabled(bool(n or enabled))
            self.start_stop.setToolTip("Harvest the selected endpoints, or all enabled endpoints when none is selected")
            self.mode.setEnabled(True)
        self._update_summary()

    def _update_summary(self):
        active = len(self.ctx.manager.active()) if self.ctx.manager else 0
        waiting = sum(self._waiting(ep.id) for ep in self.ctx.store.endpoints)
        parts = [f"{len(self.ctx.store.endpoints)} endpoints"]
        if active:
            parts.append(f"{active} harvesting")
        if waiting:
            parts.append(f"{_n(waiting)} files waiting to be loaded")
        self.summary.setText(" · ".join(parts))

    def _harvest_idle(self):
        self._stopping = False
        log.info("all harvests finished")
        self.update_controls()

    def start_or_stop(self):
        if self.ctx.manager.is_busy():
            self.stop()
        else:
            eps = self.selected_endpoints() or [e for e in self.ctx.store.endpoints if e.enabled]
            self.harvest(eps, self.mode.currentData())

    # ---------------------------------------------------------------- table
    def _waiting(self, endpoint_id: str) -> int:
        ep_dir = self.ctx.settings.endpoint_dir(endpoint_id)
        return sum(1 for _ in ep_dir.glob("*.xml")) if ep_dir.exists() else 0

    def _row_of(self, endpoint_id: str) -> int:
        for r in range(self.table.rowCount()):
            item = self.table.item(r, C_NAME)
            if item and item.data(Qt.UserRole) == endpoint_id:
                return r
        return -1

    def _item(self, r: int, c: int) -> QTableWidgetItem:
        item = self.table.item(r, c)
        if item is None:
            item = QTableWidgetItem()
            self.table.setItem(r, c, item)
        return item

    def refresh_table(self):
        eps = self.ctx.store.endpoints
        self.table.setRowCount(len(eps))
        for r, ep in enumerate(eps):
            name = self._item(r, C_NAME)
            name.setText(ep.name if ep.enabled else f"{ep.name} (disabled)")
            name.setData(Qt.UserRole, ep.id)
            name.setToolTip(f"{ep.url}\nid: {ep.id}")
            self._item(r, C_SET).setText(ep.set_spec)
            self._item(r, C_PREFIX).setText(ep.metadata_prefix)
            self.on_state(ep.id, load_state(self.ctx.settings.endpoint_dir(ep.id)).to_dict())
        self.table.resizeColumnsToContents()
        if self.table.columnWidth(C_NAME) > 300:
            self.table.setColumnWidth(C_NAME, 300)
        self.update_controls()

    def on_state(self, endpoint_id: str, st: dict):
        r = self._row_of(endpoint_id)
        if r < 0:
            return
        status = st.get("status") or "idle"
        records = st.get("run_records") or 0
        size = st.get("complete_list_size")
        if status in ("failed", "stopped") and st.get("resumption_token"):
            status_text = f"{status} (resumable)"
        elif status == "running" and st.get("mode"):
            status_text = f"running · {st['mode']}"
        else:
            status_text = status
        if size:
            progress = f"{_n(records)} / {_n(size)} ({min(100, round(100 * records / size))}%)"
        else:
            progress = _n(records) if records or status == "running" else ""
        last = st.get("last_successful_harvest") or ""
        if last and st.get("last_successful_run_records") is not None:
            last += f"  ({_n(st['last_successful_run_records'])} rec.)"
        values = {
            C_STATUS: (status_text, None),
            C_PROGRESS: (progress, f"{_n(st.get('run_deleted') or 0)} deleted · {_n(st.get('page') or 0)} pages"
                         + (f"\nharvesting from {st['from_date']}" if st.get("from_date") else "")),
            C_RETRIES: (f"{st.get('run_retries') or 0} / {st.get('total_retries') or 0}", "this run / in total"),
            C_TOTAL: (_n(st.get("total_records") or 0), "records harvested in total (all runs)"),
            C_WAITING: (_n(self._waiting(endpoint_id)), "harvested files not yet loaded into the database"),
            C_LAST: (last, None),
            C_ERROR: (st.get("last_error") or "", st.get("last_error") or None),
        }
        for c, (text, tip) in values.items():
            item = self._item(r, c)
            item.setText(text)
            item.setToolTip(tip or "")
            if c in (C_PROGRESS, C_RETRIES, C_TOTAL, C_WAITING):
                item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
        color = STATUS_COLORS.get(status)
        for c in range(len(COLUMNS)):
            item = self._item(r, c)
            item.setBackground(color if color else QColor(0, 0, 0, 0))
            item.setForeground(QColor("black") if color else self.palette().text().color())
        self.update_controls()

    def selected_endpoints(self):
        rows = sorted({i.row() for i in self.table.selectionModel().selectedRows()})
        ids = [self.table.item(r, C_NAME).data(Qt.UserRole) for r in rows if self.table.item(r, C_NAME)]
        return [ep for ep in (self.ctx.store.get(i) for i in ids) if ep]

    def _context_menu(self, pos):
        if not self.table.itemAt(pos):
            return
        eps = self.selected_endpoints()
        if not eps:
            return
        busy = self.ctx.manager.is_busy()
        menu = QMenu(self)
        for label, mode, tip in MODES:
            act = menu.addAction(label, lambda m=mode: self.harvest(eps, m))
            act.setToolTip(tip)
            act.setEnabled(not self._stopping)
        menu.addAction("Load waiting files into the database", lambda: self.process(eps))
        menu.addAction("Reload all harvested files (after a mapping change)…", lambda: self.reload(eps))
        act = menu.addAction("Remove records outside the configured set…", lambda: self.remove_outside_set(eps[0]))
        act.setEnabled(len(eps) == 1 and bool(eps[0].set_spec))
        menu.addSeparator()
        menu.addAction("Edit…", self.edit_endpoint).setEnabled(len(eps) == 1)
        menu.addAction("Remove", self.remove_endpoint)
        if busy:
            menu.addSeparator()
            menu.addAction("Stop all harvests", self.stop)
        menu.exec(self.table.viewport().mapToGlobal(pos))

    # -------------------------------------------------------------- actions
    def add_endpoint(self):
        dlg = EndpointDialog(self.ctx, parent=self)
        if dlg.exec():
            ep = self.ctx.store.add(dlg.result_endpoint())
            log.info("endpoint added: %s (%s)", ep.name, ep.id)
            self.refresh_table()

    def edit_endpoint(self):
        sel = self.selected_endpoints()
        if len(sel) != 1:
            QMessageBox.information(self, "Edit endpoint", "Select one endpoint.")
            return
        if sel[0].id in self.ctx.manager.active():
            QMessageBox.information(self, "Edit endpoint", "This endpoint is being harvested.")
            return
        dlg = EndpointDialog(self.ctx, sel[0], parent=self)
        if dlg.exec():
            self.ctx.store.update(dlg.result_endpoint())
            self.refresh_table()

    def remove_endpoint(self):
        sel = self.selected_endpoints()
        if not sel:
            return
        if any(ep.id in self.ctx.manager.active() for ep in sel):
            QMessageBox.information(self, "Remove endpoint", "Stop harvesting these endpoints first.")
            return
        names = "\n".join(ep.name for ep in sel)
        if QMessageBox.question(
            self, "Remove endpoint",
            f"Remove these endpoints from the configuration?\n\n{names}\n\n"
            "Harvested files and database records are kept.",
        ) != QMessageBox.Yes:
            return
        for ep in sel:
            self.ctx.store.remove(ep.id)
        self.refresh_table()

    def harvest(self, eps, mode: str):
        if not eps:
            QMessageBox.information(self, "Harvest", "There are no enabled endpoints.")
            return
        try:
            started = self.ctx.manager.start(eps, mode)
        except RuntimeError as exc:
            QMessageBox.information(self, "Harvest", str(exc))
            return
        skipped = len(eps) - len(started)
        log.info("%s started for %d endpoint(s)%s", dict((m, l) for l, m, _ in MODES)[mode], len(started),
                 f", {skipped} already running" if skipped else "")
        self.update_controls()

    def stop(self):
        self._stopping = self.ctx.manager.is_busy()
        self.ctx.manager.stop()
        self.ctx.background_stop.set()
        log.info("stop requested — harvests can be resumed with Start")
        self.update_controls()

    def process(self, eps=None):
        eps = eps or self.selected_endpoints() or list(self.ctx.store.endpoints)
        self.ctx.background_stop.clear()
        log.info("loading waiting files of %d endpoint(s) into the database…", len(eps))

        def done(result):
            log.info("loading finished: %d files, %d records stored, %d deleted, %d errors",
                     result.files, result.upserted, result.deleted, result.errors)
            self.refresh_table()
            self.ctx.bridge.data_changed.emit()

        run_background(
            lambda: pipeline.process_endpoints(self.ctx.settings, eps, self.ctx.background_stop),
            done,
            lambda msg: QMessageBox.critical(self, "Loading failed", msg),
        )

    def reload(self, eps=None):
        eps = eps or self.selected_endpoints() or list(self.ctx.store.endpoints)
        busy = [ep.name for ep in eps if ep.id in self.ctx.manager.active()]
        if busy:
            QMessageBox.information(self, "Reload", "Wait until the harvest of these endpoints has finished:\n\n"
                                    + "\n".join(busy))
            return
        if QMessageBox.question(
            self, "Reload harvested files",
            f"Load all harvested pages of {len(eps)} endpoint(s) into the database again, using the current "
            "mapping? Existing publications are updated; nothing is downloaded again.",
        ) != QMessageBox.Yes:
            return
        self.ctx.background_stop.clear()
        log.info("reloading all harvested files of %d endpoint(s)…", len(eps))

        def done(result):
            log.info("reload finished: %d files, %d records, %d errors", result.files, result.records, result.errors)
            self.refresh_table()
            self.ctx.bridge.data_changed.emit()

        run_background(
            lambda: pipeline.reload_endpoints(self.ctx.settings, eps, self.ctx.background_stop),
            done,
            lambda msg: QMessageBox.critical(self, "Reload failed", msg),
        )

    def remove_outside_set(self, ep):
        if ep.id in self.ctx.manager.active():
            QMessageBox.information(self, "Remove records", "Wait until the harvest of this endpoint has finished.")
            return
        try:
            outside, total = pipeline.count_outside_set(self.ctx.settings, ep)
        except Exception as exc:
            QMessageBox.warning(self, "Remove records", str(exc))
            return
        if not outside:
            QMessageBox.information(self, "Remove records", f"All {total} records of {ep.name} are in set "
                                    f"'{ep.set_spec}'.")
            return
        if QMessageBox.warning(
            self, "Remove records outside the set",
            f"{outside:,} of {total:,} records of {ep.name} are not in the configured set '{ep.set_spec}' "
            f"(they were harvested before this set was configured).\n\nDelete these records from the database? "
            "This cannot be undone; the harvested XML files are kept.".replace(",", "."),
            QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) != QMessageBox.Yes:
            return
        log.info("%s: removing %d records outside set '%s'…", ep.name, outside, ep.set_spec)
        run_background(
            lambda: pipeline.remove_outside_set(self.ctx.settings, ep),
            lambda n: (log.info("%s: %d records removed", ep.name, n), self.ctx.bridge.data_changed.emit()),
            lambda msg: QMessageBox.critical(self, "Remove records failed", msg),
        )

    def compliance(self):
        self.ctx.background_stop.clear()
        log.info("compliance check started…")

        def progress(done, total):
            if done % 5000 < 500 or done == total:
                log.info("compliance: %d / %d", done, total)

        run_background(
            lambda: pipeline.run_compliance(self.ctx.settings, stop_event=self.ctx.background_stop, progress=progress),
            lambda n: (log.info("compliance check done (%d publications)", n), self.ctx.bridge.data_changed.emit()),
            lambda msg: QMessageBox.critical(self, "Compliance check failed", msg),
        )
