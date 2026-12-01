"""Configurable XML -> database mapping (see config/mapping_nl_didl.yaml)."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlparse

from lxml import etree

from .config import load_yaml
from .oai import OAI_NS

IDENT = re.compile(r"^[a-z_][a-z0-9_]*$")
RESERVED_PUBLICATION = {
    "id", "oai_identifier", "endpoint_id", "datestamp", "set_spec", "metadata_prefix",
    "first_harvested", "last_updated",
}
RESERVED_ENTITY = {"id", "author_key", "file_key", "publication_id", "author_id", "file_id", "position"}
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _as_list(value) -> list:
    if value is None:
        return []
    return list(value) if isinstance(value, (list, tuple)) else [value]


def _clean(s: str) -> str:
    return " ".join(_CONTROL.sub(" ", s).split())


def _to_strings(result) -> list[str]:
    items = result if isinstance(result, list) else [result]
    out: list[str] = []
    for it in items:
        if isinstance(it, etree._Element):
            s = "".join(it.itertext())
        elif isinstance(it, bool):
            s = "true" if it else ""
        elif isinstance(it, float):
            s = "" if it != it else (str(int(it)) if it.is_integer() else str(it))
        else:
            s = str(it)
        s = _clean(s)
        if s:
            out.append(s)
    return out


def _make_transform(t):
    if isinstance(t, str):
        name, arg = t, None
    elif isinstance(t, dict) and len(t) == 1:
        name, arg = next(iter(t.items()))
    else:
        raise ValueError(f"invalid transform: {t!r}")
    if name == "strip":
        return str.strip
    if name == "lower":
        return str.lower
    if name == "upper":
        return str.upper
    if name == "basename":
        return lambda s: unquote(urlparse(s).path.rstrip("/").rsplit("/", 1)[-1]) or s
    if name == "strip_prefix":
        prefixes = [str(p) for p in _as_list(arg)]

        def strip_prefix(s: str) -> str:
            for p in prefixes:
                if s.startswith(p):
                    return s[len(p):]
            return s

        return strip_prefix
    if name == "map":
        table = {str(k): ("" if v is None else str(v)) for k, v in (arg or {}).items()}
        return lambda s: table.get(s, s)
    if name == "regex":
        pattern = re.compile(arg)

        def regex(s: str) -> str:
            m = pattern.search(s)
            if not m:
                return s
            return m.group(1) if pattern.groups else m.group(0)

        return regex
    if name == "replace":
        pat, repl = arg
        compiled = re.compile(pat)
        return lambda s: compiled.sub(repl, s)
    if name == "truncate":
        n = int(arg)
        return lambda s: s[:n]
    raise ValueError(f"unknown transform: {name}")


class FieldSpec:
    def __init__(self, name: str, spec, namespaces: dict, default_context: str | None):
        if isinstance(spec, str):
            spec = {"xpath": spec}
        if not isinstance(spec, dict):
            raise ValueError(f"field {name}: invalid definition")
        self.name = name
        self.context = spec.get("context") or default_context
        try:
            self.xpaths = [etree.XPath(x, namespaces=namespaces) for x in _as_list(spec.get("xpath"))]
        except etree.XPathSyntaxError as exc:
            raise ValueError(f"field {name}: invalid xpath: {exc}") from exc
        self.value = spec.get("value")
        self.compose = spec.get("compose")
        self.mode = spec.get("mode", "join")
        if self.mode not in ("join", "first"):
            raise ValueError(f"field {name}: mode must be 'join' or 'first'")
        self.separator = spec.get("separator")
        self.transforms = [_make_transform(t) for t in _as_list(spec.get("transform"))]
        if not self.xpaths and self.value is None and not self.compose:
            raise ValueError(f"field {name}: needs xpath, value or compose")

    def evaluate(self, node, variables: dict) -> list[str]:
        if self.value is not None:
            return [str(self.value)]
        if node is None:
            return []
        for xp in self.xpaths:
            values = []
            for v in _to_strings(xp(node, **variables)):
                for t in self.transforms:
                    v = t(v)
                v = _clean(v)
                if v and v not in values:
                    values.append(v)
            if values:
                return values
        return []

    def finalize(self, values: list[str], separator: str) -> str | None:
        if not values:
            return None
        if self.mode == "first":
            return values[0]
        return (self.separator or separator).join(values)


def _evaluate_fields(fields: dict[str, FieldSpec], node_for, variables: dict) -> dict[str, list[str]]:
    values: dict[str, list[str]] = {}
    for name, f in fields.items():
        if not f.compose:
            values[name] = f.evaluate(node_for(f), variables)
    for name, f in fields.items():
        if f.compose:
            parts = [values[p][0] for p in f.compose.get("fields", []) if values.get(p)]
            if parts:
                values[name] = [f.compose.get("sep", " ").join(parts)]
            else:
                values[name] = f.evaluate(node_for(f), variables)
    return values


@dataclass
class EntityRow:
    key: str
    attrs: dict = field(default_factory=dict)  # columns of the entity table
    link: dict = field(default_factory=dict)  # columns of the cross table


class EntitySpec:
    def __init__(self, name: str, spec: dict, namespaces: dict):
        self.name = name
        self.context = spec.get("context", "record")
        self.items = etree.XPath(spec["items"], namespaces=namespaces)
        self.vars = {k: etree.XPath(v, namespaces=namespaces) for k, v in (spec.get("vars") or {}).items()}
        self.fields = {n: FieldSpec(n, s, namespaces, None) for n, s in (spec.get("fields") or {}).items()}
        self.key_fields = _as_list(spec.get("key")) or list(self.fields)[:1]
        # key_mode "first": the first non-empty key field identifies the entity
        # key_mode "all":   all key fields together (empty ones included) identify the entity
        self.key_mode = spec.get("key_mode", "first")
        if self.key_mode not in ("first", "all"):
            raise ValueError(f"{name}: key_mode must be 'first' or 'all'")
        self.link_fields = set(_as_list(spec.get("link_fields")))
        for n in list(self.fields) + list(self.link_fields):
            if not IDENT.match(n) or n in RESERVED_ENTITY:
                raise ValueError(f"{name}: invalid or reserved column name '{n}'")
        for k in self.key_fields:
            if k not in self.fields:
                raise ValueError(f"{name}: key field '{k}' is not defined")

    @property
    def attr_columns(self) -> list[str]:
        return [n for n in self.fields if n not in self.link_fields]

    @property
    def link_columns(self) -> list[str]:
        return [n for n in self.fields if n in self.link_fields]

    def extract(self, ctx_node, separator: str) -> list[EntityRow]:
        rows: list[EntityRow] = []
        if ctx_node is None:
            return rows
        for item in self.items(ctx_node):
            if not isinstance(item, etree._Element):
                continue
            variables = {}
            for k, xp in self.vars.items():
                vals = _to_strings(xp(item))
                variables[k] = vals[0] if vals else ""
            values = _evaluate_fields(self.fields, lambda f: item, variables)
            final = {n: f.finalize(values.get(n, []), separator) for n, f in self.fields.items()}
            key = None
            if self.key_mode == "all":
                if any(final.get(kf) for kf in self.key_fields):
                    key = "|".join(f"{kf}={(final.get(kf) or '').lower()}" for kf in self.key_fields)[:1000]
            else:
                for kf in self.key_fields:
                    if final.get(kf):
                        key = f"{kf}:{final[kf].lower()}"[:1000]
                        break
            if key is None:
                continue
            rows.append(
                EntityRow(
                    key=key,
                    attrs={n: final[n] for n in self.attr_columns},
                    link={n: final[n] for n in self.link_columns},
                )
            )
        return rows


class Mapping:
    def __init__(self, cfg: dict, source: str = ""):
        self.source = source
        self.name = cfg.get("name") or Path(source).stem
        self.separator = cfg.get("separator", "; ")
        self.namespaces = dict(cfg.get("namespaces") or {})
        self.namespaces.setdefault("oai", OAI_NS)
        contexts = {"header": "oai:header", "metadata": "oai:metadata/*"}
        contexts.update(cfg.get("contexts") or {})
        self.contexts = {n: etree.XPath(x, namespaces=self.namespaces) for n, x in contexts.items()}
        self.default_context = cfg.get("default_context", "record")
        self.publication = {
            n: FieldSpec(n, s, self.namespaces, self.default_context)
            for n, s in (cfg.get("publication") or {}).items()
        }
        for n in self.publication:
            if not IDENT.match(n) or n in RESERVED_PUBLICATION:
                raise ValueError(f"publication: invalid or reserved column name '{n}'")
            ctx = self.publication[n].context
            if ctx != "record" and ctx not in self.contexts:
                raise ValueError(f"publication.{n}: unknown context '{ctx}'")
        self.authors = EntitySpec("authors", cfg["authors"], self.namespaces) if cfg.get("authors") else None
        self.files = EntitySpec("files", cfg["files"], self.namespaces) if cfg.get("files") else None

    @classmethod
    def load(cls, path: Path | str) -> "Mapping":
        cfg = load_yaml(path)
        if not cfg:
            raise ValueError(f"mapping file {path} is empty or missing")
        return cls(cfg, str(path))

    @property
    def publication_columns(self) -> list[str]:
        cols = list(self.publication)
        if "publication_type" not in cols:
            cols.append("publication_type")
        return cols

    def _contexts_for(self, record) -> dict:
        ctx = {"record": record}
        for name, xp in self.contexts.items():
            res = xp(record)
            ctx[name] = res[0] if isinstance(res, list) and res and isinstance(res[0], etree._Element) else None
        return ctx

    def extract(self, record) -> tuple[dict, list[EntityRow], list[EntityRow]]:
        """Extract (publication columns, authors, files) from an oai:record element."""
        ctx = self._contexts_for(record)
        values = _evaluate_fields(self.publication, lambda f: ctx.get(f.context), {})
        pub = {n: f.finalize(values.get(n, []), self.separator) for n, f in self.publication.items()}
        pub.setdefault("publication_type", None)
        authors = self.authors.extract(ctx.get(self.authors.context), self.separator) if self.authors else []
        files = self.files.extract(ctx.get(self.files.context), self.separator) if self.files else []
        return pub, authors, files
