"""Statistics tab: harvest/database counts and a SQL query window."""
from __future__ import annotations

import logging

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QComboBox, QGroupBox, QHBoxLayout, QLabel, QMessageBox, QPlainTextEdit, QPushButton, QSplitter, QVBoxLayout,
    QWidget,
)

from harvester.state import load_state

from .common import AppContext, DataTable, export_table

log = logging.getLogger("harvester.gui")

ROW_LIMIT = 10000

EXAMPLES = {
    "Publications per type": "SELECT coalesce(publication_type, '(none)') AS publication_type, count(*) AS publications\n"
                             "FROM publications GROUP BY 1 ORDER BY 2 DESC",
    "Publications per year": "SELECT left(date_issued, 4) AS year, count(*) AS publications\n"
                             "FROM publications GROUP BY 1 ORDER BY 1 DESC",
    "Latest publications": "SELECT oai_identifier, endpoint_id, publication_type, title, date_issued, last_updated\n"
                           "FROM publications ORDER BY last_updated DESC LIMIT 200",
    "Authors with most publications": "SELECT a.full_name, a.orcid, a.dai, count(*) AS publications\n"
                                      "FROM authors a JOIN publication_authors pa ON pa.author_id = a.id\n"
                                      "GROUP BY a.id ORDER BY publications DESC LIMIT 200",
    "Publications without files": "SELECT p.oai_identifier, p.endpoint_id, p.publication_type, p.title\n"
                                  "FROM publications p\n"
                                  "WHERE NOT EXISTS (SELECT 1 FROM publication_files pf WHERE pf.publication_id = p.id)",
    "File access rights per endpoint": "SELECT p.endpoint_id, f.access_rights, count(*) AS files\n"
                                       "FROM publications p JOIN publication_files pf ON pf.publication_id = p.id\n"
                                       "JOIN files f ON f.id = pf.file_id GROUP BY 1, 2 ORDER BY 1, 3 DESC",
    "Publication with authors and files": "SELECT p.oai_identifier, p.title,\n"
                                          "  (SELECT string_agg(a.full_name, '; ' ORDER BY pa.position) FROM publication_authors pa\n"
                                          "     JOIN authors a ON a.id = pa.author_id WHERE pa.publication_id = p.id) AS authors,\n"
                                          "  (SELECT string_agg(f.url, '; ' ORDER BY pf.position) FROM publication_files pf\n"
                                          "     JOIN files f ON f.id = pf.file_id WHERE pf.publication_id = p.id) AS files\n"
                                          "FROM publications p LIMIT 500",
}


class StatsTab(QWidget):
    def __init__(self, ctx: AppContext, parent=None):
        super().__init__(parent)
        self.ctx = ctx

        refresh = QPushButton("Refresh")
        refresh.clicked.connect(self.refresh)
        self.status = QLabel("")
        top = QHBoxLayout()
        top.addWidget(refresh)
        top.addWidget(self.status, 1)

        self.endpoint_table = DataTable()
        self.type_table = DataTable()
        ep_box = QGroupBox("Records per endpoint")
        QVBoxLayout(ep_box).addWidget(self.endpoint_table)
        type_box = QGroupBox("Publications per type and endpoint")
        QVBoxLayout(type_box).addWidget(self.type_table)
        upper = QSplitter(Qt.Horizontal)
        upper.addWidget(ep_box)
        upper.addWidget(type_box)
        upper.setSizes([700, 500])

        # query
        self.examples = QComboBox()
        self.examples.addItem("Example queries…")
        self.examples.addItems(list(EXAMPLES))
        self.examples.currentTextChanged.connect(self._example)
        self.sql = QPlainTextEdit()
        self.sql.setPlaceholderText("SELECT … (read-only; tables: publications, authors, publication_authors, files, "
                                    "publication_files, compliance_results)")
        mono = QFont("Menlo")
        mono.setStyleHint(QFont.Monospace)
        self.sql.setFont(mono)
        self.sql.setMaximumHeight(140)
        run = QPushButton("Run query")
        run.clicked.connect(self.run_query)
        run.setShortcut("Ctrl+Return")
        export = QPushButton("Export to Excel")
        export.clicked.connect(lambda: export_table(self, self.result_table, "query", {"query": self.sql.toPlainText()}))
        self.query_status = QLabel("")
        qbar = QHBoxLayout()
        qbar.addWidget(self.examples)
        qbar.addWidget(run)
        qbar.addWidget(export)
        qbar.addWidget(self.query_status, 1)
        self.result_table = DataTable()
        query_box = QGroupBox("Query the database")
        ql = QVBoxLayout(query_box)
        ql.addWidget(self.sql)
        ql.addLayout(qbar)
        ql.addWidget(self.result_table)

        splitter = QSplitter(Qt.Vertical)
        splitter.addWidget(upper)
        splitter.addWidget(query_box)
        splitter.setSizes([300, 450])

        layout = QVBoxLayout(self)
        layout.addLayout(top)
        layout.addWidget(splitter)

    def _example(self, name):
        if name in EXAMPLES:
            self.sql.setPlainText(EXAMPLES[name])

    def refresh(self):
        endpoints = {ep.id: ep for ep in self.ctx.store.endpoints}
        db_counts: dict[str, tuple] = {}
        type_rows = []
        error = ""
        try:
            _, rows = self.ctx.query(
                """
                WITH pubs AS (SELECT endpoint_id, count(*) FILTER (WHERE duplicate_of IS NULL) AS n,
                                     count(duplicate_of) AS dup, max(last_updated) AS updated
                              FROM publications GROUP BY 1),
                     au AS (SELECT p.endpoint_id, count(DISTINCT pa.author_id) AS n
                            FROM publication_authors pa JOIN publications p ON p.id = pa.publication_id GROUP BY 1),
                     fi AS (SELECT p.endpoint_id, count(DISTINCT pf.file_id) AS n
                            FROM publication_files pf JOIN publications p ON p.id = pf.publication_id GROUP BY 1)
                SELECT pubs.endpoint_id, pubs.n, coalesce(au.n, 0), coalesce(fi.n, 0), pubs.updated, pubs.dup
                FROM pubs LEFT JOIN au USING (endpoint_id) LEFT JOIN fi USING (endpoint_id)
                """
            )
            db_counts = {r[0]: r[1:] for r in rows}
            _, type_rows = self.ctx.query(
                "SELECT coalesce(publication_type, '(none)'), endpoint_id, count(*) FROM publications "
                "WHERE duplicate_of IS NULL GROUP BY 1, 2"
            )
        except Exception as exc:
            error = f"Database not available: {str(exc).splitlines()[0]}"

        rows = []
        for ep_id in list(endpoints) + [i for i in db_counts if i not in endpoints]:
            ep = endpoints.get(ep_id)
            st = load_state(self.ctx.settings.endpoint_dir(ep_id))
            pubs, authors, files, updated, dups = db_counts.get(ep_id, (0, 0, 0, None, 0))
            ep_dir = self.ctx.settings.endpoint_dir(ep_id)
            rows.append((
                ep.name if ep else f"{ep_id} (removed)",
                st.total_records, st.total_deleted, st.last_successful_run_records,
                st.last_successful_harvest, len(list(ep_dir.glob("*.xml"))) if ep_dir.exists() else 0,
                pubs, dups, authors, files, updated,
            ))
        totals = ("TOTAL",) + tuple(sum((r[i] or 0) for r in rows) for i in (1, 2, 3)) + ("",) + tuple(
            sum((r[i] or 0) for r in rows) for i in (5, 6, 7, 8, 9)) + (None,)
        self.endpoint_table.set_rows(
            ["Endpoint", "Records harvested", "Deleted harvested", "Records last harvest", "Last successful harvest",
             "Files waiting", "Publications in DB", "Duplicates (not counted)", "Authors", "Files",
             "Last DB update"],
            rows + ([totals] if rows else []),
        )

        ep_ids = sorted({r[1] for r in type_rows})
        pivot: dict[str, dict] = {}
        for ptype, ep_id, n in type_rows:
            pivot.setdefault(ptype, {})[ep_id] = n
        headers = ["Publication type"] + [endpoints[e].name if e in endpoints else e for e in ep_ids] + ["Total"]
        prow = [
            (ptype,) + tuple(counts.get(e, 0) for e in ep_ids) + (sum(counts.values()),)
            for ptype, counts in sorted(pivot.items(), key=lambda kv: -sum(kv[1].values()))
        ]
        self.type_table.set_rows(headers, prow)
        self.status.setText(error or f"{sum(r[6] for r in rows)} publications in the database")

    def run_query(self):
        q = self.sql.toPlainText().strip()
        if not q:
            return
        try:
            headers, rows = self.ctx.query(q, readonly=True, limit=ROW_LIMIT)
        except Exception as exc:
            QMessageBox.warning(self, "Query", str(exc))
            return
        self.result_table.set_rows(headers, rows)
        more = " (limited)" if len(rows) >= ROW_LIMIT else ""
        self.query_status.setText(f"{len(rows)} rows{more}")
