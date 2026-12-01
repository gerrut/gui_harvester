"""Compliance tab: overview per repository / publication type, per field, and publication lists."""
from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QComboBox, QDialog, QFileDialog, QGroupBox, QHBoxLayout, QLabel, QMessageBox, QPushButton, QSplitter, QToolButton,
    QVBoxLayout, QWidget,
)

from harvester.compliance import ComplianceConfig

from .common import AppContext, DataTable, run_background
from harvester.export import write_xlsx_stream
from harvester import pipeline

log = logging.getLogger("harvester.gui")

ALL = "(all)"
PAGE_SIZES = [100, 250, 500, 1000]
DEFAULT_PAGE_SIZE = 250
GROUPINGS = {
    "Endpoint": "p.endpoint_id",
    "Repository from oai:identifier": "split_part(p.oai_identifier, ':', 2)",
}
TYPE_EXPR = "coalesce(p.publication_type, '(none)')"
TITLE_EXPR = "to_jsonb(p) ->> 'title'"
SEVERITY_COLORS = {
    "error": QColor("#f8d7da"),
    "warning": QColor("#fff3cd"),
    "info": QColor("#cfe2ff"),
    "ok": QColor("#d1e7dd"),
}


def _severity_color(value):
    return SEVERITY_COLORS.get(str(value))


class ComplianceTab(QWidget):
    def __init__(self, ctx: AppContext, parent=None):
        super().__init__(parent)
        self.ctx = ctx
        self.config: ComplianceConfig | None = None

        # --- toolbar -------------------------------------------------------
        self.grouping = QComboBox()
        self.grouping.addItems(list(GROUPINGS))
        self.grouping.currentTextChanged.connect(lambda _: self.refresh())
        refresh = QPushButton("Refresh")
        refresh.clicked.connect(self.refresh)
        recheck = QPushButton("Re-run compliance check")
        recheck.clicked.connect(self.recheck)
        self.status = QLabel("")
        top = QHBoxLayout()
        top.addWidget(QLabel("Repository by:"))
        top.addWidget(self.grouping)
        top.addWidget(refresh)
        top.addWidget(recheck)
        top.addWidget(self.status, 1)

        # --- summary per repository x type --------------------------------
        self.summary = DataTable()
        self.summary.clicked.connect(self._summary_clicked)
        summary_box = QGroupBox("Publications per repository and publication type (click a row to filter, a count to list)")
        QVBoxLayout(summary_box).addWidget(self.summary)

        # --- per field ----------------------------------------------------
        self.repo_filter = QComboBox()
        self.type_filter = QComboBox()
        for combo in (self.repo_filter, self.type_filter):
            combo.addItem(ALL)
            combo.currentTextChanged.connect(lambda _: self.refresh_fields())
        filters = QHBoxLayout()
        filters.addWidget(QLabel("Repository:"))
        filters.addWidget(self.repo_filter, 1)
        filters.addWidget(QLabel("Publication type:"))
        filters.addWidget(self.type_filter, 1)
        self.fields = DataTable()
        self.fields.clicked.connect(self._field_clicked)
        fields_box = QGroupBox("Compliance per field (click a count to list the publications)")
        fl = QVBoxLayout(fields_box)
        fl.addLayout(filters)
        fl.addWidget(self.fields)

        upper = QSplitter(Qt.Horizontal)
        upper.addWidget(summary_box)
        upper.addWidget(fields_box)
        upper.setSizes([550, 650])

        # --- detail list --------------------------------------------------
        self.detail_label = QLabel("Click a count to list publications.")
        self.export_button = QPushButton("Export all to Excel")
        self.export_button.setToolTip("Exports every matching publication, not only the page shown")
        self.export_button.clicked.connect(self.export_detail)
        dbar = QHBoxLayout()
        dbar.addWidget(self.detail_label, 1)
        dbar.addWidget(self.export_button)

        # paging: only one page of publications is fetched from the database at a time
        self._detail = None  # current listing: query, params, order, total, page
        self.first_btn, self.prev_btn = QToolButton(), QToolButton()
        self.next_btn, self.last_btn = QToolButton(), QToolButton()
        for b, text, tip, step in ((self.first_btn, "⏮", "First page", "first"), (self.prev_btn, "◀", "Previous page", -1),
                                   (self.next_btn, "▶", "Next page", 1), (self.last_btn, "⏭", "Last page", "last")):
            b.setText(text)
            b.setToolTip(tip)
            b.clicked.connect(lambda _=False, step=step: self._go(step))
        self.page_label = QLabel("")
        self.page_size = QComboBox()
        for size in PAGE_SIZES:
            self.page_size.addItem(f"{size} per page", size)
        self.page_size.setCurrentIndex(PAGE_SIZES.index(DEFAULT_PAGE_SIZE))
        self.page_size.currentIndexChanged.connect(lambda _: self._go("first"))
        pbar = QHBoxLayout()
        for w in (self.first_btn, self.prev_btn, self.page_label, self.next_btn, self.last_btn):
            pbar.addWidget(w)
        pbar.addStretch()
        pbar.addWidget(self.page_size)

        self.detail = DataTable()
        self.detail.setSortingEnabled(False)  # sorting is done by the database, over all pages
        header = self.detail.horizontalHeader()
        header.setSectionsClickable(True)
        header.setSortIndicatorShown(True)
        header.sectionClicked.connect(self._sort_by)
        self.detail.doubleClicked.connect(self._show_publication)
        detail_box = QGroupBox("Publications (click a column header to sort, double click for all fields)")
        dl = QVBoxLayout(detail_box)
        dl.addLayout(dbar)
        dl.addWidget(self.detail)
        dl.addLayout(pbar)
        self._update_paging()

        splitter = QSplitter(Qt.Vertical)
        splitter.addWidget(upper)
        splitter.addWidget(detail_box)
        splitter.setSizes([380, 380])

        layout = QVBoxLayout(self)
        layout.addLayout(top)
        layout.addWidget(splitter)

    # ------------------------------------------------------------ helpers
    @property
    def repo_expr(self) -> str:
        return GROUPINGS[self.grouping.currentText()]

    def _repo_label(self, value: str) -> str:
        if self.grouping.currentText() == "Endpoint":
            ep = self.ctx.store.get(value)
            return f"{ep.name} [{value}]" if ep else value
        return value

    def _repo_value(self, label: str) -> str:
        if label.endswith("]") and "[" in label:
            return label.rsplit("[", 1)[1][:-1]
        return label

    def _filters(self, repo: str | None, ptype: str | None):
        where, params = ["p.duplicate_of IS NULL"], []  # extra copies of a publication are not counted
        if repo not in (None, ALL):
            where.append(f"{self.repo_expr} = %s")
            params.append(repo)
        if ptype not in (None, ALL):
            where.append(f"{TYPE_EXPR} = %s")
            params.append(ptype)
        return where, params

    def _set_combo(self, combo: QComboBox, items: list[str]):
        current = combo.currentText()
        combo.blockSignals(True)
        combo.clear()
        combo.addItem(ALL)
        combo.addItems(items)
        combo.setCurrentText(current if current in items else ALL)
        combo.blockSignals(False)

    # ------------------------------------------------------------ refresh
    def refresh(self):
        try:
            self.config = ComplianceConfig.load(self.ctx.settings.compliance_rules_file)
        except Exception as exc:
            self.status.setText(f"Compliance configuration error: {exc}")
            self.config = None
        try:
            _, rows = self.ctx.query(
                f"""
                WITH lvl AS (
                  SELECT cr.publication_id,
                         CASE WHEN bool_or(cr.severity = 'error') THEN 'error'
                              WHEN bool_or(cr.severity = 'warning') THEN 'warning' ELSE 'ok' END AS level
                  FROM compliance_results cr GROUP BY cr.publication_id)
                SELECT {self.repo_expr} AS repository, {TYPE_EXPR} AS ptype, count(*),
                       count(*) FILTER (WHERE lvl.level = 'ok'),
                       count(*) FILTER (WHERE lvl.level = 'warning'),
                       count(*) FILTER (WHERE lvl.level = 'error')
                FROM lvl JOIN publications p ON p.id = lvl.publication_id
                WHERE p.duplicate_of IS NULL
                GROUP BY 1, 2 ORDER BY 1, 2
                """
            )
            _, unchecked = self.ctx.query(
                "SELECT count(*) FROM publications p WHERE p.duplicate_of IS NULL AND NOT EXISTS "
                "(SELECT 1 FROM compliance_results cr WHERE cr.publication_id = p.id)"
            )
        except Exception as exc:
            self.status.setText(f"Database not available: {str(exc).splitlines()[0]}")
            return

        table = []
        per_repo: dict[str, list] = {}
        for repo, ptype, n, ok, warn, err in rows:
            table.append((self._repo_label(repo), ptype, n, ok, warn, err, round(100.0 * ok / n, 1) if n else None))
            agg = per_repo.setdefault(repo, [0, 0, 0, 0])
            for i, v in enumerate((n, ok, warn, err)):
                agg[i] += v
        totals = [0, 0, 0, 0]
        for repo, (n, ok, warn, err) in per_repo.items():
            table.append((self._repo_label(repo), ALL, n, ok, warn, err, round(100.0 * ok / n, 1) if n else None))
            for i, v in enumerate((n, ok, warn, err)):
                totals[i] += v
        if per_repo:
            n, ok, warn, err = totals
            table.append((ALL, ALL, n, ok, warn, err, round(100.0 * ok / n, 1) if n else None))
        self.summary.set_rows(
            ["Repository", "Publication type", "Publications", "Compliant", "Warnings", "Errors", "% compliant"], table
        )
        self.summary.source.colors = {
            3: lambda v: SEVERITY_COLORS["ok"] if v else None,
            4: lambda v: SEVERITY_COLORS["warning"] if v else None,
            5: lambda v: SEVERITY_COLORS["error"] if v else None,
        }
        self._set_combo(self.repo_filter, sorted(self._repo_label(r) for r in per_repo))
        self._set_combo(self.type_filter, sorted({r[1] for r in rows}))
        msg = f"{totals[0]} publications checked"
        if unchecked and unchecked[0][0]:
            msg += f" — {unchecked[0][0]} not checked yet (run the compliance check)"
        if self.config is not None:
            self.status.setText(msg)
        self.refresh_fields()

    def refresh_fields(self):
        repo = self.repo_filter.currentText()
        repo = None if repo == ALL else self._repo_value(repo)
        ptype = self.type_filter.currentText()
        ptype = None if ptype == ALL else ptype
        where, params = self._filters(repo, ptype)
        try:
            _, rows = self.ctx.query(
                f"""
                SELECT cr.field,
                       count(*) FILTER (WHERE cr.severity = 'ok'),
                       count(*) FILTER (WHERE cr.severity = 'info'),
                       count(*) FILTER (WHERE cr.severity = 'warning'),
                       count(*) FILTER (WHERE cr.severity = 'error'),
                       count(*),
                       string_agg(DISTINCT cr.rule_level, ', ')
                FROM compliance_results cr JOIN publications p ON p.id = cr.publication_id
                {'WHERE ' + ' AND '.join(where) if where else ''}
                GROUP BY cr.field ORDER BY cr.field
                """,
                params,
            )
        except Exception as exc:
            self.status.setText(f"Database not available: {str(exc).splitlines()[0]}")
            return
        rules = self.config.rules_for(ptype) if (self.config and ptype) else {}
        table = []
        for field, ok, info, warn, err, total, levels in rows:
            rule = rules.get(field)
            table.append((field, rule.describe() if rule else levels, ok, info, warn, err, total,
                          round(100.0 * (ok + info) / total, 1) if total else None))
        self.fields.set_rows(["Field", "Rule", "OK", "Info", "Warning", "Error", "Total", "% compliant"], table)
        self.fields.source.colors = {
            2: lambda v: SEVERITY_COLORS["ok"] if v else None,
            3: lambda v: SEVERITY_COLORS["info"] if v else None,
            4: lambda v: SEVERITY_COLORS["warning"] if v else None,
            5: lambda v: SEVERITY_COLORS["error"] if v else None,
        }

    # -------------------------------------------------------------- clicks
    def _summary_clicked(self, index):
        row = self.summary.source_row(index)
        if not row:
            return
        repo_label, ptype = row[0], row[1]
        for combo, text in ((self.repo_filter, repo_label), (self.type_filter, ptype)):
            combo.blockSignals(True)
            combo.setCurrentText(text)
            combo.blockSignals(False)
        self.refresh_fields()
        header = self.summary.header_of(index)
        levels = {"Publications": ["ok", "warning", "error"], "Compliant": ["ok"], "Warnings": ["warning"],
                  "Errors": ["error"]}.get(header)
        if levels:
            repo = None if repo_label == ALL else self._repo_value(repo_label)
            self.list_publications(repo, None if ptype == ALL else ptype, levels, f"{repo_label} / {ptype} / {header}")

    def _field_clicked(self, index):
        row = self.fields.source_row(index)
        if not row:
            return
        header = self.fields.header_of(index)
        severities = {"OK": ["ok"], "Info": ["info"], "Warning": ["warning"], "Error": ["error"],
                      "Total": ["ok", "info", "warning", "error"]}.get(header)
        if not severities:
            return
        repo = self.repo_filter.currentText()
        ptype = self.type_filter.currentText()
        self.list_field(row[0], None if repo == ALL else self._repo_value(repo), None if ptype == ALL else ptype,
                        severities, f"{repo} / {ptype} / field {row[0]} / {header}")

    def list_publications(self, repo, ptype, levels, label):
        where, params = self._filters(repo, ptype)
        q = f"""
            WITH lvl AS (
              SELECT cr.publication_id,
                     CASE WHEN bool_or(cr.severity = 'error') THEN 'error'
                          WHEN bool_or(cr.severity = 'warning') THEN 'warning' ELSE 'ok' END AS level,
                     count(*) FILTER (WHERE cr.severity = 'error') AS errors,
                     count(*) FILTER (WHERE cr.severity = 'warning') AS warnings,
                     string_agg(CASE WHEN cr.severity IN ('error', 'warning')
                                     THEN cr.field || ': ' || coalesce(cr.issues, '') END, ' | ' ORDER BY cr.field) AS problems
              FROM compliance_results cr GROUP BY cr.publication_id)
            SELECT p.oai_identifier, {self.repo_expr} AS repository, {TYPE_EXPR} AS publication_type,
                   {TITLE_EXPR} AS title, lvl.level AS compliance, lvl.errors, lvl.warnings, lvl.problems, p.datestamp
            FROM lvl JOIN publications p ON p.id = lvl.publication_id
            WHERE lvl.level = ANY(%s) {''.join(' AND ' + w for w in where)}
        """
        self._fill_detail(q, [levels] + params, label, severity_col=4,
                          default_order="errors DESC, warnings DESC, oai_identifier")

    def list_field(self, field, repo, ptype, severities, label):
        where, params = self._filters(repo, ptype)
        q = f"""
            SELECT p.oai_identifier, {self.repo_expr} AS repository, {TYPE_EXPR} AS publication_type,
                   {TITLE_EXPR} AS title, cr.field, cr.severity, cr.rule_level, cr.issues, cr.value, cr.occurrences,
                   p.datestamp
            FROM compliance_results cr JOIN publications p ON p.id = cr.publication_id
            WHERE cr.field = %s AND cr.severity = ANY(%s) {''.join(' AND ' + w for w in where)}
        """
        self._fill_detail(q, [field, severities] + params, label, severity_col=5, default_order="oai_identifier")

    def _fill_detail(self, q, params, label, severity_col, default_order):
        try:
            _, count = self.ctx.query(f"SELECT count(*) FROM ({q}) x", params)
        except Exception as exc:
            QMessageBox.warning(self, "Compliance", str(exc))
            return
        self._detail = {"query": q, "params": params, "label": label, "severity_col": severity_col,
                        "default_order": default_order, "sort": None, "total": count[0][0], "page": 0,
                        "endpoint_labels": self.grouping.currentText() == "Endpoint"}
        self._load_page()

    def _order_sql(self) -> str:
        d = self._detail
        if d["sort"] is None:
            return d["default_order"]
        col, ascending = d["sort"]
        return f"{col + 1} {'ASC' if ascending else 'DESC'} NULLS LAST, oai_identifier"

    def _pages(self) -> int:
        size = self.page_size.currentData()
        return max(1, -(-self._detail["total"] // size)) if self._detail else 1

    def _load_page(self):
        d = self._detail
        size = self.page_size.currentData()
        d["page"] = max(0, min(d["page"], self._pages() - 1))
        try:
            headers, rows = self.ctx.query(
                f"SELECT * FROM ({d['query']}) x ORDER BY {self._order_sql()} LIMIT %s OFFSET %s",
                d["params"] + [size, d["page"] * size])
        except Exception as exc:
            QMessageBox.warning(self, "Compliance", str(exc))
            return
        if d["endpoint_labels"]:
            rows = [r[:1] + (self._repo_label(r[1]),) + r[2:] for r in rows]
        self.detail.set_rows(headers, rows, resize=d["page"] == 0 and d["sort"] is None)
        self.detail.source.colors = {d["severity_col"]: _severity_color}
        header = self.detail.horizontalHeader()
        if d["sort"] is None:
            header.setSortIndicator(-1, Qt.AscendingOrder)
        else:
            header.setSortIndicator(d["sort"][0], Qt.AscendingOrder if d["sort"][1] else Qt.DescendingOrder)
        self.detail_label.setText(f"{d['label']}: {d['total']:,} publications".replace(",", "."))
        self._update_paging()

    def _update_paging(self):
        d = self._detail
        if not d or not d["total"]:
            self.page_label.setText("No publications" if d else "")
            for b in (self.first_btn, self.prev_btn, self.next_btn, self.last_btn):
                b.setEnabled(False)
            self.export_button.setEnabled(bool(d and d["total"]))
            return
        size, pages = self.page_size.currentData(), self._pages()
        first, last = d["page"] * size + 1, min(d["total"], (d["page"] + 1) * size)
        fmt = lambda v: f"{v:,}".replace(",", ".")
        self.page_label.setText(f"  Page {d['page'] + 1} of {fmt(pages)}  ·  rows {fmt(first)}–{fmt(last)} "
                                f"of {fmt(d['total'])}  ")
        self.first_btn.setEnabled(d["page"] > 0)
        self.prev_btn.setEnabled(d["page"] > 0)
        self.next_btn.setEnabled(d["page"] < pages - 1)
        self.last_btn.setEnabled(d["page"] < pages - 1)
        self.export_button.setEnabled(True)

    def _go(self, step):
        if not self._detail:
            return
        d = self._detail
        if step == "first":
            d["page"] = 0
        elif step == "last":
            d["page"] = self._pages() - 1
        else:
            d["page"] += step
        self._load_page()

    def _sort_by(self, column: int):
        if not self._detail:
            return
        d = self._detail
        if d["sort"] and d["sort"][0] == column:
            d["sort"] = (column, not d["sort"][1])
        else:
            d["sort"] = (column, True)
        d["page"] = 0
        self._load_page()

    def export_detail(self):
        d = self._detail
        if not d or not d["total"]:
            QMessageBox.information(self, "Export", "There is nothing to export.")
            return
        name = f"compliance_{datetime.now():%Y%m%d_%H%M}.xlsx"
        path, _ = QFileDialog.getSaveFileName(self, "Export to Excel", str(Path.home() / name), "Excel (*.xlsx)")
        if not path:
            return
        if not path.lower().endswith(".xlsx"):
            path += ".xlsx"
        query = f"SELECT * FROM ({d['query']}) x ORDER BY {self._order_sql()}"
        params, endpoint_labels, total = list(d["params"]), d["endpoint_labels"], d["total"]
        labels = {ep.id: f"{ep.name} [{ep.id}]" for ep in self.ctx.store.endpoints}
        info = {"selection": d["label"], "publications": total, "exported": datetime.now().strftime("%Y-%m-%d %H:%M")}

        def work():
            rows = self.ctx.iter_query(query, params)
            headers = next(rows)
            if endpoint_labels:
                rows = (r[:1] + (labels.get(r[1], r[1]),) + r[2:] for r in rows)
            return write_xlsx_stream(path, headers, rows, "compliance", info,
                                     progress=lambda n: log.info("export: %d / %d rows", n, total))

        self.export_button.setEnabled(False)
        self.export_button.setText("Exporting…")
        log.info("exporting %d publications to %s", total, path)

        def done(n):
            self.export_button.setText("Export all to Excel")
            self.export_button.setEnabled(True)
            log.info("exported %d rows to %s", n, path)
            QMessageBox.information(self, "Export", f"{n:,} rows exported to\n{path}".replace(",", "."))

        def failed(msg):
            self.export_button.setText("Export all to Excel")
            self.export_button.setEnabled(True)
            QMessageBox.critical(self, "Export failed", msg)

        run_background(work, done, failed)

    def _show_publication(self, index):
        row = self.detail.source_row(index)
        if row:
            PublicationDialog(self.ctx, row[0], self).exec()

    def recheck(self):
        self.status.setText("Compliance check running…")
        self.ctx.background_stop.clear()
        run_background(
            lambda: pipeline.run_compliance(self.ctx.settings, stop_event=self.ctx.background_stop),
            lambda n: self.refresh(),
            lambda msg: QMessageBox.critical(self, "Compliance check failed", msg),
        )


class PublicationDialog(QDialog):
    """All stored fields and compliance results of one publication."""

    def __init__(self, ctx: AppContext, oai_identifier: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle(oai_identifier)
        self.resize(1000, 700)
        layout = QVBoxLayout(self)
        fields, compliance, authors, files = DataTable(), DataTable(), DataTable(), DataTable()
        try:
            headers, rows = ctx.query("SELECT * FROM publications WHERE oai_identifier = %s", [oai_identifier])
            pub = dict(zip(headers, rows[0])) if rows else {}
            fields.set_rows(["Field", "Value"], [(k, v) for k, v in pub.items()])
            pid = pub.get("id")
            h, r = ctx.query(
                "SELECT field, severity, rule_level, issues, value, occurrences FROM compliance_results "
                "WHERE publication_id = %s ORDER BY field", [pid])
            compliance.set_rows(h, r)
            compliance.source.colors = {1: _severity_color}
            h, r = ctx.query(
                "SELECT pa.position, a.*, pa.* FROM publication_authors pa JOIN authors a ON a.id = pa.author_id "
                "WHERE pa.publication_id = %s ORDER BY pa.position", [pid])
            authors.set_rows(h, r)
            h, r = ctx.query(
                "SELECT pf.position, f.* FROM publication_files pf JOIN files f ON f.id = pf.file_id "
                "WHERE pf.publication_id = %s ORDER BY pf.position", [pid])
            files.set_rows(h, r)
        except Exception as exc:
            layout.addWidget(QLabel(f"Error: {exc}"))
        split = QSplitter(Qt.Vertical)
        for title, table in (("Fields", fields), ("Compliance", compliance), ("Authors", authors), ("Files", files)):
            box = QGroupBox(title)
            QVBoxLayout(box).addWidget(table)
            split.addWidget(box)
        layout.addWidget(split)
