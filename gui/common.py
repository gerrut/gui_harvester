"""Shared GUI helpers: application context, thread bridge, table model, export."""
from __future__ import annotations

import logging
import threading
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QObject, QSortFilterProxyModel, Qt, Signal
from PySide6.QtWidgets import QAbstractItemView, QFileDialog, QHeaderView, QMessageBox, QTableView, QWidget

from harvester import db
from harvester.config import EndpointStore, Settings
from harvester.export import write_xlsx

log = logging.getLogger("harvester.gui")


class Bridge(QObject):
    """Signals used to pass events from worker threads to the GUI thread."""

    state_changed = Signal(str, object)  # endpoint id, state dict
    log_message = Signal(str)
    harvest_idle = Signal()
    data_changed = Signal()  # database content changed (processing / compliance finished)


class QtLogHandler(logging.Handler):
    def __init__(self, bridge: Bridge):
        super().__init__()
        self.bridge = bridge
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S"))

    def emit(self, record):
        try:
            self.bridge.log_message.emit(self.format(record))
        except Exception:
            pass


class AppContext:
    def __init__(self, settings: Settings, store: EndpointStore, bridge: Bridge):
        self.settings = settings
        self.store = store
        self.bridge = bridge
        self.manager = None  # HarvestManager, set by the main window
        self.background_stop = threading.Event()

    def query(self, q, params=None, readonly: bool = False, limit: int | None = None):
        """Run a query and return (headers, rows)."""
        with db.connect(self.settings) as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    if readonly:
                        cur.execute("SET TRANSACTION READ ONLY")
                    cur.execute(q, params)
                    if cur.description is None:
                        return [], []
                    headers = [d.name for d in cur.description]
                    rows = cur.fetchmany(limit) if limit else cur.fetchall()
                    return headers, [tuple(r) for r in rows]


    def iter_query(self, q, params=None, batch: int = 2000):
        """Yield the rows of a query through a server-side cursor (constant memory). First yields the headers."""
        with db.connect(self.settings) as conn:
            with conn.transaction():
                with conn.cursor(name="export_cursor") as cur:
                    cur.itersize = batch
                    cur.execute(q, params)
                    yield [d.name for d in cur.description]
                    for row in cur:
                        yield tuple(row)


class _Task(QObject):
    done = Signal(object)
    failed = Signal(str)


_tasks: set = set()


def run_background(fn, on_done=None, on_error=None) -> None:
    """Run ``fn`` in a thread; callbacks are executed in the GUI thread."""
    task = _Task()
    _tasks.add(task)

    def finish(*_):
        _tasks.discard(task)

    if on_done:
        task.done.connect(on_done)
    if on_error:
        task.failed.connect(on_error)
    task.done.connect(finish)
    task.failed.connect(finish)

    def target():
        try:
            result = fn()
        except Exception as exc:
            log.exception("background task failed")
            task.failed.emit(str(exc))
        else:
            task.done.emit(result)

    threading.Thread(target=target, daemon=True).start()


def fmt(value) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, float):
        return f"{value:.1f}"
    return str(value)


class RowsModel(QAbstractTableModel):
    SortRole = Qt.ItemDataRole.UserRole.value + 1

    def __init__(self, headers=None, rows=None, parent=None):
        super().__init__(parent)
        self.headers = list(headers or [])
        self.rows = list(rows or [])
        self.colors: dict[int, object] = {}  # column -> callable(value) -> QColor | None

    def set_rows(self, headers, rows):
        self.beginResetModel()
        self.headers = list(headers)
        self.rows = [tuple(r) for r in rows]
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.headers)

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        value = self.rows[index.row()][index.column()]
        if role == Qt.DisplayRole:
            s = fmt(value)
            return s if len(s) <= 300 else s[:300] + "…"
        if role == Qt.ToolTipRole:
            s = fmt(value)
            return s if len(s) > 40 else None
        if role == self.SortRole:
            if isinstance(value, (int, float)):
                return value
            return fmt(value).lower()
        if role == Qt.BackgroundRole and index.column() in self.colors:
            return self.colors[index.column()](value)
        if role == Qt.TextAlignmentRole and isinstance(value, (int, float)):
            return Qt.AlignRight | Qt.AlignVCenter
        return None

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if role == Qt.DisplayRole and orientation == Qt.Horizontal and section < len(self.headers):
            return self.headers[section]
        return None


class DataTable(QTableView):
    """Sortable read-only table on top of a RowsModel."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.source = RowsModel(parent=self)
        self.proxy = QSortFilterProxyModel(self)
        self.proxy.setSourceModel(self.source)
        self.proxy.setSortRole(RowsModel.SortRole)
        self.setModel(self.proxy)
        self.setSortingEnabled(True)
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.setAlternatingRowColors(True)
        self.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        self.horizontalHeader().setStretchLastSection(True)
        self.verticalHeader().setVisible(False)
        self.verticalHeader().setDefaultSectionSize(22)

    def set_rows(self, headers, rows, resize: bool = True):
        # new content starts in its own (query) order, not in the sort order of the previous content
        self.proxy.sort(-1)
        self.horizontalHeader().setSortIndicator(-1, Qt.AscendingOrder)
        self.source.set_rows(headers, rows)
        if resize:
            self.resizeColumnsToContents()
            for c in range(len(headers)):
                if self.columnWidth(c) > 400:
                    self.setColumnWidth(c, 400)

    def source_row(self, proxy_index) -> tuple | None:
        if not proxy_index.isValid():
            return None
        return self.source.rows[self.proxy.mapToSource(proxy_index).row()]

    def header_of(self, proxy_index) -> str:
        return self.source.headers[proxy_index.column()]

    def visible_rows(self) -> list[tuple]:
        return [self.source.rows[self.proxy.mapToSource(self.proxy.index(r, 0)).row()] for r in range(self.proxy.rowCount())]


def export_table(parent: QWidget, table: DataTable, default_name: str, info: dict | None = None) -> None:
    if not table.source.rows:
        QMessageBox.information(parent, "Export", "There is nothing to export.")
        return
    name = f"{default_name}_{datetime.now():%Y%m%d_%H%M}.xlsx"
    path, _ = QFileDialog.getSaveFileName(parent, "Export to Excel", str(Path.home() / name), "Excel (*.xlsx)")
    if not path:
        return
    if not path.lower().endswith(".xlsx"):
        path += ".xlsx"
    try:
        write_xlsx(path, table.source.headers, table.visible_rows(), default_name, info)
    except Exception as exc:
        QMessageBox.critical(parent, "Export failed", str(exc))
        return
    log.info("exported %d rows to %s", len(table.source.rows), path)
