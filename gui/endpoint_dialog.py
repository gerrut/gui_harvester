"""Dialog to add or edit an endpoint."""
from __future__ import annotations

import threading
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout,
    QLabel, QLineEdit, QMessageBox, QPushButton, QVBoxLayout,
)

from harvester.config import ROOT, Endpoint
from harvester.oai import HarvestError, StopRequested

from .common import AppContext


class EndpointDialog(QDialog):
    def __init__(self, ctx: AppContext, endpoint: Endpoint | None = None, parent=None):
        super().__init__(parent)
        self.ctx = ctx
        self.endpoint = endpoint
        self.setWindowTitle("Edit endpoint" if endpoint else "Add endpoint")
        self.setMinimumWidth(560)

        self.name = QLineEdit()
        self.url = QLineEdit()
        self.url.setPlaceholderText("https://repository.example.org/oai")
        self.prefix = QComboBox()
        self.prefix.setEditable(True)
        self.prefix.addItems(list(ctx.settings.mapping_files()))
        self.set_spec = QComboBox()
        self.set_spec.setEditable(True)
        self.set_spec.addItem("")
        self.enabled = QCheckBox("Include in 'Harvest all'")
        self.enabled.setChecked(True)
        self.mapping = QLineEdit()
        self.mapping.setPlaceholderText("default for the metadataPrefix (settings.yaml)")
        browse = QPushButton("…")
        browse.setFixedWidth(30)
        browse.clicked.connect(self._browse_mapping)
        mapping_row = QHBoxLayout()
        mapping_row.addWidget(self.mapping)
        mapping_row.addWidget(browse)

        form = QFormLayout()
        form.addRow("Name", self.name)
        form.addRow("Base URL", self.url)
        form.addRow("metadataPrefix", self.prefix)
        form.addRow("Set", self.set_spec)
        form.addRow("Mapping file", mapping_row)
        form.addRow("", self.enabled)

        self.info = QLabel("")
        self.info.setWordWrap(True)
        self.info.setTextInteractionFlags(Qt.TextSelectableByMouse)
        test = QPushButton("Identify")
        test.clicked.connect(self._identify)
        load = QPushButton("Load sets && formats")
        load.clicked.connect(self._load_sets)
        tools = QHBoxLayout()
        tools.addWidget(test)
        tools.addWidget(load)
        tools.addStretch()

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addLayout(tools)
        layout.addWidget(self.info)
        layout.addWidget(buttons)

        if endpoint:
            self.name.setText(endpoint.name)
            self.url.setText(endpoint.url)
            self.prefix.setCurrentText(endpoint.metadata_prefix)
            self.set_spec.setCurrentText(endpoint.set_spec)
            self.enabled.setChecked(endpoint.enabled)
            self.mapping.setText(endpoint.mapping)
        else:
            self.prefix.setCurrentText("nl_didl")

    def _browse_mapping(self):
        path, _ = QFileDialog.getOpenFileName(self, "Mapping file", str(ROOT / "config"), "YAML (*.yaml *.yml)")
        if path:
            try:
                path = str(Path(path).relative_to(ROOT))
            except ValueError:
                pass
            self.mapping.setText(path)

    def _client(self):
        url = self.url.text().strip()
        if not url.startswith(("http://", "https://")):
            raise HarvestError("enter a valid http(s) base URL first")
        return self.ctx.manager.make_client(url, stop_event=threading.Event(), max_retries=1)

    def _busy_call(self, fn):
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            return fn()
        except (HarvestError, StopRequested) as exc:
            QMessageBox.warning(self, "OAI-PMH", str(exc))
        except Exception as exc:
            QMessageBox.warning(self, "OAI-PMH", f"{type(exc).__name__}: {exc}")
        finally:
            QApplication.restoreOverrideCursor()
        return None

    def _identify(self):
        info = self._busy_call(lambda: self._client().identify())
        if info:
            if not self.name.text().strip() and info.get("repositoryName"):
                self.name.setText(info["repositoryName"])
            self.info.setText("\n".join(f"{k}: {v}" for k, v in info.items() if v))

    def _load_sets(self):
        def work():
            client = self._client()
            return client.list_metadata_formats(), client.list_sets()

        res = self._busy_call(work)
        if not res:
            return
        formats, sets = res
        current_prefix, current_set = self.prefix.currentText(), self.set_spec.currentText()
        known = [self.prefix.itemText(i) for i in range(self.prefix.count())]
        for f in formats:
            if f not in known:
                self.prefix.addItem(f)
        self.prefix.setCurrentText(current_prefix)
        self.set_spec.clear()
        self.set_spec.addItem("")
        for spec, name in sets:
            self.set_spec.addItem(spec)
            self.set_spec.setItemData(self.set_spec.count() - 1, name, Qt.ToolTipRole)
        self.set_spec.setCurrentText(current_set)
        self.info.setText(f"Formats: {', '.join(formats)}\n{len(sets)} sets loaded (hover for set names).")

    def _accept(self):
        if not self.name.text().strip():
            QMessageBox.warning(self, "Endpoint", "Please enter a name.")
            return
        if not self.url.text().strip().startswith(("http://", "https://")):
            QMessageBox.warning(self, "Endpoint", "Please enter a valid http(s) base URL.")
            return
        if not self.prefix.currentText().strip():
            QMessageBox.warning(self, "Endpoint", "Please enter a metadataPrefix.")
            return
        prefix = self.prefix.currentText().strip()
        if not self.mapping.text().strip() and prefix not in self.ctx.settings.mapping_files():
            QMessageBox.warning(
                self, "Endpoint",
                f"There is no mapping for metadataPrefix '{prefix}'. Harvesting works, but processing needs a "
                "mapping file: choose one or add it to settings.yaml.",
            )
        self.accept()

    def result_endpoint(self) -> Endpoint:
        return Endpoint(
            id=self.endpoint.id if self.endpoint else "",
            name=self.name.text().strip(),
            url=self.url.text().strip(),
            metadata_prefix=self.prefix.currentText().strip(),
            set_spec=self.set_spec.currentText().strip(),
            enabled=self.enabled.isChecked(),
            mapping=self.mapping.text().strip(),
        )
