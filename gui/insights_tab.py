"""Insights tab: questions answered per repository, compared with all repositories."""
from __future__ import annotations

import logging
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QFileDialog, QHBoxLayout, QLabel, QListWidget, QMessageBox, QPushButton, QScrollArea,
    QSplitter, QVBoxLayout, QWidget,
)

from harvester import db, insights as iq
from harvester.insights import Scope

from .charts import ALL_COLOR, REPO_COLOR, bar_chart
from .common import AppContext, DataTable, export_table, run_background
from harvester.export import write_xlsx_stream

log = logging.getLogger("harvester.gui")

GROUPINGS = {
    "Endpoint": "p.endpoint_id",
    "Repository from oai:identifier": "split_part(p.oai_identifier, ':', 2)",
}
QUESTIONS = [
    ("years", "Publications per year"),
    ("files", "Publications with a file (open or not)"),
    ("identifiers", "Local identifier (URN:NBN / handle)"),
    ("doi", "Publisher DOIs per year"),
    ("orcid", "Publications with an ORCID author"),
    ("journals", "Top 100 journals, last 5 years"),
    ("licenses", "Licences per year"),
    ("licence_diff", "Licence: publication vs file"),
    ("duplicates", "Duplicates by DOI"),
]
LIST_LIMIT = 10_000  # rows shown in a list; "Export table to Excel" writes all rows
YEAR_RANGES = {"Last 10 years": 10, "Last 25 years": 25, "All years": None}
MAX_SERIES = 8


def pct(part, whole) -> float | None:
    return round(100.0 * part / whole, 1) if whole else None


def pct_text(part, whole) -> str:
    p = pct(part, whole)
    return "–" if p is None else f"{p:.1f}%"


def n(value) -> str:
    return f"{value:,}".replace(",", ".")


def top_names(totals: dict[str, int], limit: int = MAX_SERIES) -> list[str]:
    return [k for k, _ in sorted(totals.items(), key=lambda kv: -kv[1])[:limit]]


class InsightsTab(QWidget):
    def __init__(self, ctx: AppContext, parent=None):
        super().__init__(parent)
        self.ctx = ctx
        self._prepared = False

        self.grouping = QComboBox()
        self.grouping.addItems(list(GROUPINGS))
        self.grouping.currentTextChanged.connect(lambda _: self.refresh())
        self.repo = QComboBox()
        self.repo.setMinimumWidth(280)
        self.repo.currentIndexChanged.connect(lambda _: self.show_question())
        self.years = QComboBox()
        self.years.addItems(list(YEAR_RANGES))
        self.years.setToolTip("Years shown in the charts (tables always show all years)")
        self.years.currentTextChanged.connect(lambda _: self.show_question())
        self.once = QCheckBox("Count shared publications once")
        self.once.setChecked(True)
        self.once.setToolTip("For 'all repositories': a publication found in several repositories (same DOI, "
                             "e.g. co-authored) is counted once. Duplicates within one repository are always "
                             "counted once.")
        self.once.toggled.connect(lambda _: self.refresh())
        refresh = QPushButton("Refresh")
        refresh.clicked.connect(self.refresh)
        top = QHBoxLayout()
        for w in (QLabel("Repository by:"), self.grouping, QLabel("Repository:"), self.repo,
                  QLabel("Charts:"), self.years, self.once, refresh):
            top.addWidget(w)
        top.addStretch()

        self.questions = QListWidget()
        for _, label in QUESTIONS:
            self.questions.addItem(label)
        self.questions.setMaximumWidth(260)
        self.questions.currentRowChanged.connect(lambda _: self.show_question())

        # --- answer panel ----------------------------------------------------
        self.title = QLabel()
        self.title.setStyleSheet("font-size: 15px; font-weight: 600;")
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        self.summary.setTextFormat(Qt.RichText)
        self.summary.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.extras = QHBoxLayout()
        self.charts = QHBoxLayout()
        self.table = DataTable()
        self.table.setMinimumHeight(240)
        export = QPushButton("Export table to Excel")
        export.clicked.connect(self._export)
        save = QPushButton("Save charts as PNG")
        save.clicked.connect(self._save_charts)
        buttons = QHBoxLayout()
        buttons.addStretch()
        buttons.addWidget(save)
        buttons.addWidget(export)

        panel = QWidget()
        pl = QVBoxLayout(panel)
        pl.addWidget(self.title)
        pl.addWidget(self.summary)
        pl.addLayout(self.extras)
        pl.addLayout(self.charts)
        pl.addWidget(self.table, 1)
        pl.addLayout(buttons)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(panel)

        split = QSplitter(Qt.Horizontal)
        split.addWidget(self.questions)
        split.addWidget(scroll)
        split.setSizes([230, 1000])

        layout = QVBoxLayout(self)
        layout.addLayout(top)
        layout.addWidget(split, 1)
        self.questions.setCurrentRow(0)

    # ------------------------------------------------------------- helpers
    @property
    def repo_expr(self) -> str:
        return GROUPINGS[self.grouping.currentText()]

    def _label(self, value: str) -> str:
        if self.grouping.currentText() == "Endpoint":
            ep = self.ctx.store.get(value)
            return ep.name if ep else value
        return value

    def scopes(self) -> tuple[Scope, Scope | None]:
        """(selected scope, all repositories or None when 'all' is selected)."""
        value = self.repo.currentData()
        everything = Scope.all(self.once.isChecked())
        if not value:
            return everything, None
        return Scope.repository(self.repo_expr, value, self.repo.currentText().rsplit("  (", 1)[0]), everything

    def chart_years(self, years) -> list[int]:
        years = sorted(y for y in years if y is not None and y <= date.today().year)
        span = YEAR_RANGES[self.years.currentText()]
        if span:
            years = [y for y in years if y > date.today().year - span]
        return years

    def _clear(self, layout):
        while layout.count():
            item = layout.takeAt(0)
            w = item.widget()
            if w is not None:  # detach at once, so old charts never overlap the new ones
                w.hide()
                w.setParent(None)
                w.deleteLater()

    def _connect(self):
        conn = db.connect(self.ctx.settings)
        if not self._prepared:
            iq.prepare(conn)
            self._prepared = True
        return conn

    # ------------------------------------------------------------- refresh
    def refresh(self):
        current = self.repo.currentData()
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    f"SELECT {self.repo_expr}, count(*) FROM publications p WHERE {iq.UNIQUE} "
                    f"GROUP BY 1 ORDER BY 1").fetchall()
                total = conn.execute(f"SELECT count(*) FROM publications p WHERE {Scope.all(self.once.isChecked()).where}"
                                     ).fetchone()[0]
        except Exception as exc:
            self.summary.setText(f"Database not available: {str(exc).splitlines()[0]}")
            return
        self.repo.blockSignals(True)
        self.repo.clear()
        self.repo.addItem(f"All repositories  ({n(total)})", None)
        for value, count in rows:
            self.repo.addItem(f"{self._label(value)}  ({n(count)})", value)
        idx = self.repo.findData(current)
        self.repo.setCurrentIndex(idx if idx >= 0 else 0)
        self.repo.blockSignals(False)
        self.show_question()

    def show_question(self):
        row = self.questions.currentRow()
        if row < 0 or self.repo.count() == 0:
            return
        key, label = QUESTIONS[row]
        self.title.setText(label)
        self._clear(self.extras)
        self._clear(self.charts)
        self.table.set_rows([], [])
        self._export_query = None  # (sql, params) when the table is a capped list: the export writes all rows
        scope, all_scope = self.scopes()
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            with self._connect() as conn:
                getattr(self, f"q_{key}")(conn, scope, all_scope)
        except Exception as exc:
            log.exception("insight query failed")
            self.summary.setText(f"Could not answer this question: {exc}")
        finally:
            QApplication.restoreOverrideCursor()

    def _add_chart(self, view):
        self.charts.addWidget(view, 1)

    def _compare(self, value_repo: str, value_all: str | None) -> str:
        return f"{value_repo}" + (f" <span style='color:gray'>(all repositories: {value_all})</span>" if value_all else "")

    # ----------------------------------------------------------- questions
    def q_years(self, conn, scope, all_scope):
        rows = iq.publications_per_year(conn, scope)
        per_year: dict = defaultdict(lambda: defaultdict(int))
        type_totals: dict[str, int] = defaultdict(int)
        for year, ptype, cnt in rows:
            per_year[year][ptype] += cnt
            type_totals[ptype] += cnt
        total = sum(type_totals.values())
        unknown = sum(per_year[None].values()) if None in per_year else 0
        types = top_names(type_totals)
        years = self.chart_years(per_year)
        series = {t: [per_year[y].get(t, 0) for y in years] for t in types}
        if len(type_totals) > len(types):
            series["Other"] = [sum(v for t, v in per_year[y].items() if t not in types) for y in years]
        self._add_chart(bar_chart(f"Publications per year by type — {scope.label}", [str(y) for y in years], series))

        all_year: dict = defaultdict(int)
        all_types: dict[str, int] = defaultdict(int)
        if all_scope:
            for year, ptype, cnt in iq.publications_per_year(conn, all_scope):
                all_year[year] += cnt
                all_types[ptype] += cnt
            all_total = sum(all_types.values())
            cats = types[::-1]
            self._add_chart(bar_chart(
                "Distribution of publication types (%)", cats,
                {scope.label: [pct(type_totals[t], total) or 0 for t in cats],
                 "All repositories": [pct(all_types.get(t, 0), all_total) or 0 for t in cats]},
                kind="grouped", horizontal=True, percent_values=True,
                colors={"All repositories": ALL_COLOR, scope.label: REPO_COLOR}))
        top_type = types[0] if types else "–"
        text = f"<b>{n(total)}</b> publications; most frequent type <b>{top_type}</b> " \
               f"({pct_text(type_totals.get(top_type, 0), total)})."
        if all_scope:
            text += f" This is {pct_text(total, sum(all_types.values()))} of all {n(sum(all_types.values()))} publications."
        if unknown:
            text += f" {n(unknown)} publications have no valid year."
        self.summary.setText(text)

        all_type_names = top_names(type_totals, 50)
        headers = ["Year"] + all_type_names + ["Total"] + (["All repositories", "Share of all"] if all_scope else [])
        table = []
        for y in sorted(per_year, key=lambda v: (v is None, -(v or 0))):
            t = sum(per_year[y].values())
            row = [y if y is not None else "(unknown)"] + [per_year[y].get(tp, 0) for tp in all_type_names] + [t]
            if all_scope:
                row += [all_year.get(y, 0), pct(t, all_year.get(y, 0))]
            table.append(row)
        self.table.set_rows(headers, table)

    def _file_data(self, conn, scope):
        per_type: dict = defaultdict(lambda: defaultdict(int))
        for ptype, cat, cnt in iq.file_availability(conn, scope):
            per_type[ptype][cat] += cnt
        totals = defaultdict(int)
        for cats in per_type.values():
            for c, v in cats.items():
                totals[c] += v
        return per_type, totals

    def q_files(self, conn, scope, all_scope):
        per_type, totals = self._file_data(conn, scope)
        total = sum(totals.values())
        with_file = total - totals.get("No file", 0)
        all_per_type, all_totals = self._file_data(conn, all_scope) if all_scope else ({}, {})
        all_total = sum(all_totals.values())
        a_with = all_total - all_totals.get("No file", 0)
        self.summary.setText(
            f"<b>{n(with_file)}</b> of {n(total)} publications have at least one file: " +
            self._compare(f"<b>{pct_text(with_file, total)}</b>", pct_text(a_with, all_total) if all_scope else None) +
            f"<br><b>{n(totals.get('Open access file', 0))}</b> publications have an open access file: " +
            self._compare(f"<b>{pct_text(totals.get('Open access file', 0), total)}</b>",
                          pct_text(all_totals.get('Open access file', 0), all_total) if all_scope else None))
        types = top_names({t: sum(c.values()) for t, c in per_type.items()}, 12)[::-1]
        self._add_chart(bar_chart(
            f"Files per publication type (share) — {scope.label}", types,
            {c: [per_type[t].get(c, 0) for t in types] for c in iq.FILE_CATEGORIES}, kind="percent", horizontal=True))
        if all_scope:
            cats = iq.FILE_CATEGORIES[::-1]
            self._add_chart(bar_chart(
                "Compared with all repositories (%)", cats,
                {scope.label: [pct(totals.get(c, 0), total) or 0 for c in cats],
                 "All repositories": [pct(all_totals.get(c, 0), all_total) or 0 for c in cats]},
                kind="grouped", horizontal=True, percent_values=True,
                colors={"All repositories": ALL_COLOR, scope.label: REPO_COLOR}))
        headers = ["Publication type", "Publications"] + iq.FILE_CATEGORIES + ["% with file", "% open access"]
        if all_scope:
            headers += ["All: % with file", "All: % open access"]
        table = []
        for t in top_names({t: sum(c.values()) for t, c in per_type.items()}, 100) + ["TOTAL"]:
            cats = totals if t == "TOTAL" else per_type[t]
            tot = sum(cats.values())
            row = [t, tot] + [cats.get(c, 0) for c in iq.FILE_CATEGORIES] + [
                pct(tot - cats.get("No file", 0), tot), pct(cats.get("Open access file", 0), tot)]
            if all_scope:
                acats = all_totals if t == "TOTAL" else all_per_type.get(t, {})
                atot = sum(acats.values())
                row += [pct(atot - acats.get("No file", 0), atot), pct(acats.get("Open access file", 0), atot)]
            table.append(row)
        self.table.set_rows(headers, table)

    def q_identifiers(self, conn, scope, all_scope):
        data = dict(iq.local_identifiers(conn, scope))
        total = sum(data.values())
        all_data = dict(iq.local_identifiers(conn, all_scope)) if all_scope else {}
        all_total = sum(all_data.values())
        has = total - data.get("None", 0)
        a_has = all_total - all_data.get("None", 0)
        self.summary.setText(
            f"<b>{n(has)}</b> of {n(total)} publications have a local persistent identifier (URN:NBN or handle): " +
            self._compare(f"<b>{pct_text(has, total)}</b>", pct_text(a_has, all_total) if all_scope else None) +
            (f"<br><b>{n(data.get('None', 0))}</b> publications have neither." if data.get("None") else
             "<br>All publications have a local identifier."))
        cats = iq.IDENTIFIER_CATEGORIES[::-1]
        series = {scope.label: [pct(data.get(c, 0), total) or 0 for c in cats]}
        if all_scope:
            series["All repositories"] = [pct(all_data.get(c, 0), all_total) or 0 for c in cats]
        self._add_chart(bar_chart("Local identifiers (%)", cats, series, kind="grouped", percent_values=True,
                                  horizontal=True,
                                  colors={"All repositories": ALL_COLOR, scope.label: REPO_COLOR}))
        headers = ["Identifier", "Publications", "%"] + (["All: publications", "All: %"] if all_scope else [])
        rows = [[c, data.get(c, 0), pct(data.get(c, 0), total)] +
                ([all_data.get(c, 0), pct(all_data.get(c, 0), all_total)] if all_scope else [])
                for c in iq.IDENTIFIER_CATEGORIES]
        self.table.set_rows(headers, rows)

    def q_doi(self, conn, scope, all_scope):
        unknown = iq.unknown_doi_prefixes(conn)
        if unknown:
            b = QPushButton(f"Look up the registration agency of {len(unknown)} DOI prefixes at doi.org")
            b.setToolTip("Sends only DOI prefixes (e.g. 10.1016) to https://doi.org/ra/ and stores the answer")
            b.clicked.connect(lambda: self._lookup_agencies(unknown, b))
            self.extras.addWidget(b)
            self.extras.addStretch()
        per_year: dict = defaultdict(lambda: defaultdict(int))
        totals: dict = defaultdict(int)
        for year, cat, cnt in iq.doi_per_year(conn, scope):
            per_year[year][cat] += cnt
            totals[cat] += cnt
        all_year: dict = defaultdict(lambda: defaultdict(int))
        all_totals: dict = defaultdict(int)
        if all_scope:
            for year, cat, cnt in iq.doi_per_year(conn, all_scope):
                all_year[year][cat] += cnt
                all_totals[cat] += cnt
        total, all_total = sum(totals.values()), sum(all_totals.values())
        pub = totals.get("Publisher DOI", 0)
        text = (f"<b>{n(pub)}</b> of {n(total)} publications have a DOI from a publisher (Crossref, mEDRA, JaLC, …): " +
                self._compare(f"<b>{pct_text(pub, total)}</b>",
                              pct_text(all_totals.get('Publisher DOI', 0), all_total) if all_scope else None))
        any_doi = total - totals.get("No DOI", 0)
        text += f"<br>{n(any_doi)} ({pct_text(any_doi, total)}) have any DOI; {n(totals.get('DataCite DOI', 0))} " \
                f"have a DataCite DOI (usually minted by a repository or for data)."
        if totals.get("DOI, agency not looked up"):
            text += f"<br><span style='color:#b8860b'>{n(totals['DOI, agency not looked up'])} DOIs are not " \
                    f"classified yet: use the button below.</span>"
        self.summary.setText(text)
        years = self.chart_years(per_year)
        self._add_chart(bar_chart(f"DOIs per year — {scope.label}", [str(y) for y in years],
                                  {c: [per_year[y].get(c, 0) for y in years] for c in iq.DOI_CATEGORIES}))
        series = {scope.label: [pct(per_year[y].get("Publisher DOI", 0), sum(per_year[y].values())) or 0 for y in years]}
        if all_scope:
            series["All repositories"] = [pct(all_year[y].get("Publisher DOI", 0), sum(all_year[y].values())) or 0
                                          for y in years]
        self._add_chart(bar_chart("Share with a publisher DOI per year (%)", [str(y) for y in years], series,
                                  kind="grouped", percent_values=True,
                                  colors={"All repositories": ALL_COLOR, scope.label: REPO_COLOR}))
        headers = ["Year"] + iq.DOI_CATEGORIES + ["Total", "% publisher DOI"] + (["All: % publisher DOI"] if all_scope else [])
        rows = []
        for y in sorted(per_year, key=lambda v: (v is None, -(v or 0))):
            t = sum(per_year[y].values())
            row = [y if y is not None else "(unknown)"] + [per_year[y].get(c, 0) for c in iq.DOI_CATEGORIES] + [
                t, pct(per_year[y].get("Publisher DOI", 0), t)]
            if all_scope:
                row.append(pct(all_year[y].get("Publisher DOI", 0), sum(all_year[y].values())))
            rows.append(row)
        self.table.set_rows(headers, rows)

    def _lookup_agencies(self, prefixes, button):
        button.setEnabled(False)
        button.setText("Looking up at doi.org…")

        def work():
            with db.connect(self.ctx.settings) as conn:
                return iq.lookup_doi_agencies(conn, prefixes)

        run_background(work, lambda _: self.show_question(),
                       lambda msg: (QMessageBox.warning(self, "doi.org", msg), self.show_question()))

    def q_orcid(self, conn, scope, all_scope):
        rows = iq.orcid_per_type(conn, scope)
        all_rows = {t: (tot, w) for t, tot, w in iq.orcid_per_type(conn, all_scope)} if all_scope else {}
        total, with_orcid = sum(r[1] for r in rows), sum(r[2] for r in rows)
        a_total, a_with = sum(v[0] for v in all_rows.values()), sum(v[1] for v in all_rows.values())
        self.summary.setText(
            f"<b>{n(with_orcid)}</b> of {n(total)} publications have at least one author with an ORCID: " +
            self._compare(f"<b>{pct_text(with_orcid, total)}</b>", pct_text(a_with, a_total) if all_scope else None))
        types = [r[0] for r in rows[:12]][::-1]
        by_type = {r[0]: r for r in rows}
        series = {scope.label: [pct(by_type[t][2], by_type[t][1]) or 0 for t in types]}
        if all_scope:
            series["All repositories"] = [pct(all_rows.get(t, (0, 0))[1], all_rows.get(t, (0, 0))[0]) or 0 for t in types]
        self._add_chart(bar_chart("Publications with at least one ORCID, per type (%)", types, series, kind="grouped",
                                  horizontal=True, percent_values=True,
                                  colors={"All repositories": ALL_COLOR, scope.label: REPO_COLOR}))
        headers = ["Publication type", "Publications", "With ORCID", "%"] + (["All: %"] if all_scope else [])
        table = [[t, tot, w, pct(w, tot)] + ([pct(all_rows.get(t, (0, 0))[1], all_rows.get(t, (0, 0))[0])]
                                            if all_scope else []) for t, tot, w in rows]
        table.append(["TOTAL", total, with_orcid, pct(with_orcid, total)] + ([pct(a_with, a_total)] if all_scope else []))
        self.table.set_rows(headers, table)

    def q_journals(self, conn, scope, all_scope):
        first_year = date.today().year - 4
        rows = iq.top_journals(conn, scope)
        jtotal, with_title, distinct = iq.journal_totals(conn, scope)
        all_counts = iq.journal_counts(conn, all_scope, [r[0] for r in rows]) if all_scope else {}
        in_top = sum(r[3] for r in rows)
        self.summary.setText(
            f"<b>{n(jtotal)}</b> journal publications ({', '.join(iq.JOURNAL_TYPES)}) since {first_year}; "
            f"{n(with_title)} ({pct_text(with_title, jtotal)}) mention the journal, in <b>{n(distinct)}</b> "
            f"different journals. The top 100 covers {pct_text(in_top, with_title)} of these.")
        top = rows[:20][::-1]
        self._add_chart(bar_chart(f"Top 20 journals {first_year}–{date.today().year} — {scope.label}",
                                  [r[1][:50] for r in top], {"Publications": [r[3] for r in top]},
                                  kind="grouped", horizontal=True))
        self.charts.itemAt(0).widget().setMinimumHeight(480)
        headers = ["Rank", "Journal", "ISSN", "Publications", "% of journal publications"]
        if all_scope:
            headers += ["All repositories", "Share of all"]
        table = []
        for i, (key, title, issn, cnt) in enumerate(rows, 1):
            row = [i, title, issn, cnt, pct(cnt, with_title)]
            if all_scope:
                row += [all_counts.get(key, 0), pct(cnt, all_counts.get(key, 0))]
            table.append(row)
        self.table.set_rows(headers, table)

    def q_licenses(self, conn, scope, all_scope):
        level = QComboBox()
        level.addItem("Publication level", "publication")
        level.addItem("File level", "file")
        level.setCurrentIndex(getattr(self, "_license_level", 0))
        level.currentIndexChanged.connect(lambda i: (setattr(self, "_license_level", i), self.show_question()))
        self.extras.addWidget(QLabel("Licences at:"))
        self.extras.addWidget(level)
        self.extras.addStretch()
        lvl = level.currentData()
        unit = "publications" if lvl == "publication" else "files"
        labels = iq.license_labels(conn)

        def collect(sc):
            per_year: dict = defaultdict(lambda: defaultdict(int))
            totals: dict = defaultdict(int)
            urls: dict = defaultdict(set)
            for year, url, cnt in iq.licenses_per_year(conn, sc, lvl):
                name = iq.license_name(url, labels)
                per_year[year][name] += cnt
                totals[name] += cnt
                if url:
                    urls[name].add(url)
            return per_year, totals, urls

        per_year, totals, urls = collect(scope)
        all_per_year, all_totals, _ = collect(all_scope) if all_scope else ({}, {}, {})
        total, all_total = sum(totals.values()), sum(all_totals.values())
        licensed = total - totals.get(iq.NO_LICENSE, 0)
        named = [k for k in top_names(totals, 50) if k != iq.NO_LICENSE]
        most = named[0] if named else "–"
        self.summary.setText(
            f"<b>{n(licensed)}</b> of {n(total)} {unit} have a licence: " +
            self._compare(f"<b>{pct_text(licensed, total)}</b>",
                          pct_text(all_total - all_totals.get(iq.NO_LICENSE, 0), all_total) if all_scope else None) +
            f"<br>Most used: <b>{most}</b> ({pct_text(totals.get(most, 0), total)})." +
            ("" if lvl == "publication" else
             "<br><span style='color:gray'>Licence URLs that are not Creative Commons get the label used for the "
             "same URL at publication level.</span>"))
        shown = top_names(totals, MAX_SERIES)
        years = self.chart_years(per_year)
        series = {k: [per_year[y].get(k, 0) for y in years] for k in shown}
        if len(totals) > len(shown):
            series["Other"] = [sum(v for k, v in per_year[y].items() if k not in shown) for y in years]
        self._add_chart(bar_chart(f"Licences per year ({unit}) — {scope.label}", [str(y) for y in years], series))
        if all_scope:
            cats = shown[::-1]
            self._add_chart(bar_chart(f"Licences compared with all repositories (% of {unit})", cats,
                                      {scope.label: [pct(totals.get(k, 0), total) or 0 for k in cats],
                                       "All repositories": [pct(all_totals.get(k, 0), all_total) or 0 for k in cats]},
                                      kind="grouped", horizontal=True, percent_values=True,
                                      colors={"All repositories": ALL_COLOR, scope.label: REPO_COLOR}))
        names = top_names(totals, 100)
        headers = ["Year"] + names + ["Total"]
        rows = []
        for y in sorted(per_year, key=lambda v: (v is None, -(v or 0))):
            rows.append([y if y is not None else "(unknown)"] + [per_year[y].get(k, 0) for k in names] +
                        [sum(per_year[y].values())])
        rows.append(["TOTAL"] + [totals.get(k, 0) for k in names] + [total])
        rows.append(["URL"] + ["; ".join(sorted(urls.get(k, []))) for k in names] + [""])
        self.table.set_rows(headers, rows)

    def _mode_combo(self, attr: str, items: list[str]) -> str:
        combo = QComboBox()
        combo.addItems(items)
        combo.setCurrentIndex(getattr(self, attr, 0))
        combo.currentIndexChanged.connect(lambda i: (setattr(self, attr, i), self.show_question()))
        self.extras.addWidget(combo)
        self.extras.addStretch()
        return combo.currentText()

    def _list_note(self, total: int) -> str:
        if total > LIST_LIMIT:
            return (f"<br><span style='color:gray'>The list shows the first {n(LIST_LIMIT)} of {n(total)} rows; "
                    f"<i>Export table to Excel</i> writes all of them.</span>")
        return ""

    def q_licence_diff(self, conn, scope, all_scope):
        view = self._mode_combo("_licdiff_mode", ["Cross table publication × file licence",
                                                  "Publications where the licences differ"])
        labels = iq.license_labels(conn)

        def categories(sc):
            per_year: dict = defaultdict(lambda: defaultdict(int))
            totals: dict = defaultdict(int)
            cross: dict = defaultdict(lambda: defaultdict(int))
            for year, pub, lics, has, cnt in iq.licence_comparison(conn, sc):
                cat = iq.licence_category(pub, lics, has)
                per_year[year][cat] += cnt
                totals[cat] += cnt
                if has:
                    files = " + ".join(sorted({iq.license_name(x, labels) for x in lics})) or iq.NO_LICENSE
                    cross[iq.license_name(pub, labels)][files] += cnt
            return per_year, totals, cross

        per_year, totals, cross = categories(scope)
        _, all_totals, _ = categories(all_scope) if all_scope else ({}, {}, {})
        with_files = sum(v for k, v in totals.items() if k != "No file")
        a_with = sum(v for k, v in all_totals.items() if k != "No file")
        cats = [c for c in iq.LICENCE_COMPARISON if c != "No file"]
        lines = []
        for c in cats:
            lines.append(f"{c}: <b>{n(totals.get(c, 0))}</b> " + self._compare(
                f"({pct_text(totals.get(c, 0), with_files)})",
                pct_text(all_totals.get(c, 0), a_with) if all_scope else None))
        text = (f"Of the <b>{n(with_files)}</b> publications with at least one file "
                f"({n(totals.get('No file', 0))} have no file):<br>" + "<br>".join(lines))
        series = {scope.label: [pct(totals.get(c, 0), with_files) or 0 for c in cats[::-1]]}
        if all_scope:
            series["All repositories"] = [pct(all_totals.get(c, 0), a_with) or 0 for c in cats[::-1]]
        self._add_chart(bar_chart("Licence of the publication compared with its file(s) (%)", cats[::-1], series,
                                  kind="grouped", horizontal=True, percent_values=True,
                                  colors={"All repositories": ALL_COLOR, scope.label: REPO_COLOR}))
        years = self.chart_years(per_year)
        self._add_chart(bar_chart(f"Per year — {scope.label}", [str(y) for y in years],
                                  {c: [per_year[y].get(c, 0) for y in years] for c in cats},
                                  colors={"Same licence": "#59a14f", "Different licence": "#e15759",
                                          "Licence only on the publication": "#f28e2b",
                                          "Licence only on the file(s)": "#76b7b2", "No licence at all": "#bab0ac"}))
        if view.startswith("Cross"):
            file_names = top_names({f: sum(c.get(f, 0) for c in cross.values()) for f in
                                    {f for c in cross.values() for f in c}}, 30)
            rows = []
            for pub_name in top_names({k: sum(v.values()) for k, v in cross.items()}, 100):
                rows.append([pub_name] + [cross[pub_name].get(f, 0) for f in file_names] + [sum(cross[pub_name].values())])
            self.table.set_rows(["Publication licence ↓ / file licence →"] + file_names + ["Total"], rows)
        else:
            sql, params = iq.licence_mismatch_list_sql(scope, self.repo_expr)
            total = self._fill_list(conn, sql, params)
            text += f"<br>{n(total)} publications have a file licence that differs from the publication licence." \
                    + self._list_note(total)
        self.summary.setText(text)

    def q_duplicates(self, conn, scope, all_scope):
        view = self._mode_combo("_dup_mode", ["Within the repository", "Shared with other repositories"])
        names = {ep.id: ep.name for ep in self.ctx.store.endpoints}
        copies = dict(conn.execute("SELECT endpoint_id, count(duplicate_of) FROM publications GROUP BY 1").fetchall())
        selected = self.repo.currentData()
        ep_filter = None
        if selected and self.grouping.currentText() == "Endpoint":
            ep_filter = selected
        if view.startswith("Within"):
            within_scope = scope if all_scope else Scope.all(False)
            data = iq.doi_duplicates_within(conn, Scope.all(False))
            per_ep = {e: (g, int(r)) for e, g, r in data}
            eps = sorted(set(copies) | set(per_ep), key=lambda e: names.get(e, e))
            self._add_chart(bar_chart(
                "Duplicates per repository", [names.get(e, e)[:40] for e in eps][::-1],
                {"Records sharing a DOI with another record": [per_ep.get(e, (0, 0))[1] for e in eps][::-1],
                 "Copies of the same record (left out)": [copies.get(e, 0) for e in eps][::-1]},
                kind="grouped", horizontal=True,
                colors={"Records sharing a DOI with another record": "#e15759",
                        "Copies of the same record (left out)": "#bab0ac"}))
            sel = [d for d in iq.doi_duplicates_within(conn, within_scope)]
            groups, recs = sum(r[1] for r in sel), sum(int(r[2]) for r in sel)
            sql, params = iq.doi_duplicates_within_list_sql(within_scope, self.repo_expr)
            total = self._fill_list(conn, sql, params)
            copy_note = (f"<br><span style='color:gray'>Not included: {n(copies.get(ep_filter, 0))} technical copies "
                         f"(the same record offered under another OAI identifier).</span>" if ep_filter else "")
            self.summary.setText(
                f"<b>{n(groups)}</b> DOIs are used by more than one record within the same repository, together "
                f"<b>{n(recs)}</b> records. These are different records (e.g. entered twice, or a chapter with the "
                f"DOI of the book)." + copy_note + self._list_note(total))
        else:
            overlap = iq.doi_overlap(conn)
            counts = iq.doi_counts(conn)
            if ep_filter:
                partners = {b: c for a, b, c in overlap if a == ep_filter}
                shared = conn.execute(
                    "SELECT count(DISTINCT p.doi_key) FROM publications p WHERE p.endpoint_id = %s AND "
                    "p.duplicate_of IS NULL AND p.doi_key IS NOT NULL AND EXISTS (SELECT 1 FROM publications o "
                    "WHERE o.doi_key = p.doi_key AND o.endpoint_id <> p.endpoint_id AND o.duplicate_of IS NULL)",
                    [ep_filter]).fetchone()[0]
                others = sorted(partners, key=lambda e: partners[e])
                if others:
                    self._add_chart(bar_chart(f"DOIs shared with other repositories — {scope.label}",
                                              [names.get(e, e)[:40] for e in others],
                                              {"Shared DOIs": [partners[e] for e in others]},
                                              kind="grouped", horizontal=True))
                sql, params = iq.doi_shared_list_sql(scope, self.repo_expr)
                total = self._fill_list(conn, sql, params)
                self.summary.setText(
                    f"<b>{n(shared)}</b> of the {n(counts.get(ep_filter, 0))} DOIs of {scope.label} "
                    f"({pct_text(shared, counts.get(ep_filter, 0))}) also occur in another repository."
                    + self._list_note(total))
            else:
                eps = sorted(counts, key=lambda e: names.get(e, e))
                matrix = defaultdict(dict)
                for a, b, c in overlap:
                    matrix[a][b] = c
                shared_any = dict(conn.execute("""
                    SELECT p.endpoint_id, count(DISTINCT p.doi_key) FROM publications p
                    WHERE p.duplicate_of IS NULL AND p.doi_key IS NOT NULL AND EXISTS (
                      SELECT 1 FROM publications o WHERE o.doi_key = p.doi_key AND o.endpoint_id <> p.endpoint_id
                      AND o.duplicate_of IS NULL) GROUP BY 1""").fetchall())
                cats = [names.get(e, e)[:40] for e in eps][::-1]
                self._add_chart(bar_chart("Share of the DOIs of each repository found in another repository (%)",
                                          cats, {"Shared": [pct(shared_any.get(e, 0), counts[e]) or 0 for e in eps][::-1]},
                                          kind="grouped", horizontal=True, percent_values=True))
                total_dois = conn.execute("SELECT count(DISTINCT doi_key) FROM publications WHERE duplicate_of IS NULL"
                                          ).fetchone()[0]
                in_several = conn.execute("""SELECT count(*) FROM (SELECT doi_key FROM publications
                    WHERE duplicate_of IS NULL AND doi_key IS NOT NULL GROUP BY 1
                    HAVING count(DISTINCT endpoint_id) > 1) x""").fetchone()[0]
                self.summary.setText(
                    f"<b>{n(total_dois)}</b> different DOIs in all repositories; <b>{n(in_several)}</b> of them "
                    f"({pct_text(in_several, total_dois)}) occur in more than one repository. The table shows the "
                    f"number of shared DOIs for every pair of repositories; choose a repository for the list.")
                self.table.set_rows(["Repository", "DOIs", "Shared with any other"] + [names.get(e, e) for e in eps],
                                    [[names.get(a, a), counts[a], shared_any.get(a, 0)] +
                                     [("–" if a == b else matrix[a].get(b, 0)) for b in eps] for a in eps])

    # -------------------------------------------------------------- export
    def _export(self):
        name = QUESTIONS[self.questions.currentRow()][0]
        info = {"question": self.title.text(), "repository": self.repo.currentText(),
                "generated": datetime.now().strftime("%Y-%m-%d %H:%M")}
        if not self._export_query:
            export_table(self, self.table, f"insights_{name}", info)
            return
        default = Path.home() / f"insights_{name}_{datetime.now():%Y%m%d_%H%M}.xlsx"
        path, _ = QFileDialog.getSaveFileName(self, "Export to Excel", str(default), "Excel (*.xlsx)")
        if not path:
            return
        path = path if path.lower().endswith(".xlsx") else path + ".xlsx"
        sql, params = self._export_query
        labels = {ep.id: ep.name for ep in self.ctx.store.endpoints}

        def work():
            rows = self.ctx.iter_query(sql, params)
            headers = next(rows)
            idx = [i for i, h in enumerate(headers) if h in ("repository", "also_in")]
            rows = (tuple("; ".join(labels.get(v, v) for v in str(c).split("; ")) if i in idx and c else c
                          for i, c in enumerate(r)) for r in rows)
            return write_xlsx_stream(path, headers, rows, name[:31], info)

        run_background(work, lambda n: QMessageBox.information(self, "Export", f"{n:,} rows exported to\n{path}"
                                                                .replace(",", ".")),
                       lambda msg: QMessageBox.critical(self, "Export failed", msg))

    def _fill_list(self, conn, sql: str, params: list) -> int:
        """Show at most LIST_LIMIT rows of a list; the export writes all of them. Returns the number of rows."""
        total = conn.execute(f"SELECT count(*) FROM ({sql}) x", params).fetchone()[0]
        cur = conn.execute(f"SELECT * FROM ({sql}) x LIMIT %s", params + [LIST_LIMIT])
        headers = [d.name for d in cur.description]
        labels = {ep.id: ep.name for ep in self.ctx.store.endpoints}
        idx = [i for i, h in enumerate(headers) if h in ("repository", "also_in")]
        rows = [tuple("; ".join(labels.get(v, v) for v in str(c).split("; ")) if i in idx and c else c
                      for i, c in enumerate(r)) for r in cur.fetchall()]
        self.table.set_rows(headers, rows)
        self._export_query = (sql, params)
        return total

    def _save_charts(self):
        views = [self.charts.itemAt(i).widget() for i in range(self.charts.count())]
        if not views:
            return
        folder = QFileDialog.getExistingDirectory(self, "Save charts in folder", str(Path.home()))
        if not folder:
            return
        name = QUESTIONS[self.questions.currentRow()][0]
        stamp = datetime.now().strftime("%Y%m%d_%H%M")
        for i, view in enumerate(views, 1):
            view.grab().save(str(Path(folder) / f"insights_{name}_{i}_{stamp}.png"))
        log.info("%d chart(s) saved in %s", len(views), folder)
