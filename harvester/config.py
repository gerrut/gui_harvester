"""Loading and saving of the configuration files."""
from __future__ import annotations

import copy
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import yaml

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT / "config"
SETTINGS_FILE = CONFIG_DIR / "settings.yaml"
ENDPOINTS_FILE = CONFIG_DIR / "endpoints.yaml"

DEFAULT_SETTINGS: dict = {
    "data_dir": "data",
    "database": {"host": "localhost", "port": 5432, "dbname": "oai_harvest", "user": "postgres", "password": ""},
    "harvest": {
        "max_threads": 4,
        "rate_limit": {"max_requests": 3, "window_seconds": 15},
        "max_retries": 5,
        "retry_backoff_seconds": 10,
        "retry_backoff_max_seconds": 300,
        "timeout_seconds": 120,
        "user_agent": "OAI-PMH-Harvester/1.0",
        "process_during_harvest": True,
        "keep_awake": True,
    },
    "processing": {"separator": "; ", "mappings": {"nl_didl": "config/mapping_nl_didl.yaml"}},
    "compliance": {"rules_file": "config/compliance.yaml"},
}


def load_yaml(path: Path | str):
    path = Path(path)
    if not path.exists():
        return None
    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def save_yaml(path: Path | str, data) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        yaml.safe_dump(data, fh, sort_keys=False, allow_unicode=True)
    os.replace(tmp, path)


def _deep_merge(base: dict, override: dict) -> dict:
    result = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def resolve_path(p: str | Path) -> Path:
    p = Path(p).expanduser()
    return p if p.is_absolute() else ROOT / p


class Settings:
    def __init__(self, data: dict):
        self.data = data

    @property
    def data_dir(self) -> Path:
        return resolve_path(self.data["data_dir"])

    @property
    def database(self) -> dict:
        return self.data["database"]

    @property
    def harvest(self) -> dict:
        return self.data["harvest"]

    @property
    def processing(self) -> dict:
        return self.data["processing"]

    @property
    def separator(self) -> str:
        return self.processing.get("separator", "; ")

    @property
    def compliance_rules_file(self) -> Path:
        return resolve_path(self.data["compliance"]["rules_file"])

    def mapping_files(self) -> dict[str, Path]:
        return {prefix: resolve_path(p) for prefix, p in (self.processing.get("mappings") or {}).items()}

    def mapping_file(self, metadata_prefix: str, override: str = "") -> Path:
        if override:
            return resolve_path(override)
        files = self.mapping_files()
        if metadata_prefix not in files:
            raise ValueError(
                f"No mapping configured for metadataPrefix '{metadata_prefix}' "
                f"(add it under processing.mappings in settings.yaml)"
            )
        return files[metadata_prefix]

    def endpoint_dir(self, endpoint_id: str) -> Path:
        return self.data_dir / endpoint_id


def load_settings(path: Path | str = SETTINGS_FILE) -> Settings:
    return Settings(_deep_merge(DEFAULT_SETTINGS, load_yaml(path) or {}))


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or "endpoint"


@dataclass
class Endpoint:
    id: str
    name: str
    url: str
    metadata_prefix: str = "nl_didl"
    set_spec: str = ""
    enabled: bool = True
    mapping: str = ""

    @classmethod
    def from_dict(cls, d: dict) -> "Endpoint":
        return cls(
            id=str(d.get("id") or slugify(d["name"])),
            name=str(d["name"]),
            url=str(d["url"]).strip(),
            metadata_prefix=str(d.get("metadataPrefix") or d.get("metadata_prefix") or "nl_didl"),
            set_spec=str(d.get("set") or ""),
            enabled=bool(d.get("enabled", True)),
            mapping=str(d.get("mapping") or ""),
        )

    def to_dict(self) -> dict:
        d = {
            "id": self.id,
            "name": self.name,
            "url": self.url,
            "metadataPrefix": self.metadata_prefix,
            "set": self.set_spec,
            "enabled": self.enabled,
        }
        if self.mapping:
            d["mapping"] = self.mapping
        return d

    @property
    def host(self) -> str:
        return urlparse(self.url).netloc.lower() or self.url


class EndpointStore:
    """The list of endpoints, persisted in config/endpoints.yaml."""

    def __init__(self, path: Path | str = ENDPOINTS_FILE):
        self.path = Path(path)
        self._lock = threading.RLock()
        self.endpoints: list[Endpoint] = []
        self.load()

    def load(self) -> None:
        with self._lock:
            data = load_yaml(self.path) or {}
            self.endpoints = [Endpoint.from_dict(d) for d in (data.get("endpoints") or [])]

    def save(self) -> None:
        with self._lock:
            save_yaml(self.path, {"endpoints": [e.to_dict() for e in self.endpoints]})

    def get(self, endpoint_id: str) -> Endpoint | None:
        with self._lock:
            return next((e for e in self.endpoints if e.id == endpoint_id), None)

    def unique_id(self, name: str) -> str:
        base = slugify(name)
        candidate, n = base, 2
        while self.get(candidate):
            candidate = f"{base}_{n}"
            n += 1
        return candidate

    def add(self, ep: Endpoint) -> Endpoint:
        with self._lock:
            if not ep.id or self.get(ep.id):
                ep.id = self.unique_id(ep.name)
            self.endpoints.append(ep)
            self.save()
            return ep

    def update(self, ep: Endpoint) -> None:
        with self._lock:
            for i, e in enumerate(self.endpoints):
                if e.id == ep.id:
                    self.endpoints[i] = ep
                    break
            else:
                raise KeyError(ep.id)
            self.save()

    def remove(self, endpoint_id: str) -> None:
        with self._lock:
            self.endpoints = [e for e in self.endpoints if e.id != endpoint_id]
            self.save()
