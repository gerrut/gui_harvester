"""Field compliance checks, configured per publication type (config/compliance.yaml).

For every publication and every applicable rule one row is written to the
compliance_results table with a severity: ok | info | warning | error.
"""
from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from .config import Settings, load_yaml

log = logging.getLogger("harvester.compliance")

SEVERITY_RANK = {"ok": 0, "info": 1, "warning": 2, "error": 3}
BATCH = 500


@dataclass
class Rule:
    field: str
    level: str = "recommended"
    not_empty: bool = False
    pattern: re.Pattern | None = None
    pattern_name: str = ""
    enum: frozenset | None = None
    enum_name: str = ""
    min_occurs: int | None = None
    max_occurs: int | None = None
    split: bool = True
    ignore_case: bool = False

    def describe(self) -> str:
        parts = [self.level]
        if self.not_empty:
            parts.append("not empty")
        if self.pattern is not None:
            parts.append(f"format {self.pattern_name}")
        if self.enum is not None:
            parts.append(f"list {self.enum_name}")
        if self.min_occurs is not None:
            parts.append(f"min {self.min_occurs}")
        if self.max_occurs is not None:
            parts.append(f"max {self.max_occurs}")
        return ", ".join(parts)


class ComplianceConfig:
    def __init__(self, data: dict):
        data = data or {}
        self.type_field = data.get("type_field", "publication_type")
        self.separator = data.get("separator", "; ")
        self.severity = {"required": "error", "recommended": "warning", "optional": "info"}
        self.severity.update(data.get("severity") or {})
        self.patterns = data.get("patterns") or {}
        self.enums = data.get("enums") or {}
        rules = data.get("rules") or {}
        self.default = self._parse_rules(rules.get("*") or {}, "*")
        self.types = {str(t): self._parse_rules(r or {}, str(t)) for t, r in rules.items() if t != "*"}

    @classmethod
    def load(cls, path: Path | str) -> "ComplianceConfig":
        return cls(load_yaml(path) or {})

    def _parse_rules(self, rules: dict, ptype: str) -> dict[str, Rule | None]:
        parsed: dict[str, Rule | None] = {}
        for fname, spec in rules.items():
            if spec is None:
                parsed[fname] = None
                continue
            level = spec.get("level", "recommended")
            if level not in self.severity:
                raise ValueError(f"compliance rule {ptype}/{fname}: unknown level '{level}'")
            ignore_case = bool(spec.get("ignore_case", False))
            pattern = pattern_name = None
            if spec.get("pattern"):
                pattern_name = str(spec["pattern"])
                regex = self.patterns.get(pattern_name, pattern_name)
                try:
                    pattern = re.compile(regex, re.IGNORECASE if ignore_case else 0)
                except re.error as exc:
                    raise ValueError(f"compliance rule {ptype}/{fname}: invalid pattern: {exc}") from exc
            enum = enum_name = None
            if spec.get("enum") is not None:
                values = spec["enum"]
                if isinstance(values, str):
                    enum_name = values
                    if values not in self.enums:
                        raise ValueError(f"compliance rule {ptype}/{fname}: unknown enum '{values}'")
                    values = self.enums[values]
                else:
                    enum_name = "values"
                enum = frozenset(str(v).lower() if ignore_case else str(v) for v in values)
            parsed[fname] = Rule(
                field=fname,
                level=level,
                not_empty=bool(spec.get("not_empty", False)),
                pattern=pattern,
                pattern_name=pattern_name or "",
                enum=enum,
                enum_name=enum_name or "",
                min_occurs=spec.get("min_occurs"),
                max_occurs=spec.get("max_occurs"),
                split=bool(spec.get("split", True)),
                ignore_case=ignore_case,
            )
        return parsed

    def rules_for(self, ptype: str | None) -> dict[str, Rule]:
        merged: dict[str, Rule | None] = dict(self.default)
        merged.update(self.types.get(ptype or "", {}))
        return {f: r for f, r in merged.items() if r is not None}

    def all_fields(self) -> list[str]:
        names = set(self.default)
        for rules in self.types.values():
            names.update(rules)
        return sorted(names)


class ComplianceChecker:
    def __init__(self, config: ComplianceConfig):
        self.config = config
        self.sep = config.separator

    @classmethod
    def from_settings(cls, settings: Settings) -> "ComplianceChecker":
        return cls(ComplianceConfig.load(settings.compliance_rules_file))

    # ----------------------------------------------------------- evaluation
    def _split(self, raw, rule: Rule) -> list[str]:
        if raw is None or str(raw).strip() == "":
            return []
        raw = str(raw)
        if not rule.split:
            return [raw.strip()]
        # split on the exact separator ("; "): values such as SICI DOIs can contain a bare ";"
        return [v.strip() for v in raw.split(self.sep) if v.strip()]

    @staticmethod
    def _value_issues(rule: Rule, values: list[str]) -> list[str]:
        issues: list[str] = []
        n = len(values)
        if n == 0:
            if rule.not_empty:
                issues.append("empty")
            elif rule.min_occurs:
                issues.append(f"occurs 0x (min {rule.min_occurs})")
            return issues
        if rule.pattern is not None:
            bad = [v for v in values if not rule.pattern.search(v)]
            if bad:
                issues.append(f"format {rule.pattern_name}: " + ", ".join(b[:60] for b in bad[:3]))
        if rule.enum is not None:
            bad = [v for v in values if (v.lower() if rule.ignore_case else v) not in rule.enum]
            if bad:
                issues.append("not in list: " + ", ".join(b[:60] for b in bad[:3]))
        if rule.max_occurs is not None and n > rule.max_occurs:
            issues.append(f"occurs {n}x (max {rule.max_occurs})")
        if rule.min_occurs is not None and n < rule.min_occurs:
            issues.append(f"occurs {n}x (min {rule.min_occurs})")
        return issues

    def check_field(self, rule: Rule, pub: dict, authors: list[dict], files: list[dict]) -> tuple[str, str, str, int]:
        """Returns (severity, issues, value, occurrences)."""
        name = rule.field
        if name in ("authors", "files"):
            rows = authors if name == "authors" else files
            n = len(rows)
            issues = []
            if n == 0 and rule.not_empty:
                issues.append("empty")
            elif rule.min_occurs is not None and n < rule.min_occurs:
                issues.append(f"{n} {name} (min {rule.min_occurs})")
            if rule.max_occurs is not None and n > rule.max_occurs:
                issues.append(f"{n} {name} (max {rule.max_occurs})")
            value = str(n)
        elif "." in name:
            entity, col = name.split(".", 1)
            rows = authors if entity == "authors" else files if entity == "files" else []
            # Without linked authors/files there is nothing to check here; the
            # number of authors/files is checked by the "authors"/"files" rule.
            issues, shown = [], []
            for i, row in enumerate(rows, 1):
                values = self._split(row.get(col), rule)
                shown.extend(values)
                label = row.get("full_name") or row.get("file_name") or f"#{i}"
                issues.extend(f"{entity} {label}: {issue}" for issue in self._value_issues(rule, values))
            n = sum(1 for row in rows if row.get(col))
            value = self.sep.join(shown)
        else:
            values = self._split(pub.get(name), rule)
            issues = self._value_issues(rule, values)
            n = len(values)
            value = pub.get(name) or ""
        severity = self.config.severity[rule.level] if issues else "ok"
        return severity, "; ".join(issues)[:2000], str(value)[:1000], n

    def check_publication(self, pub: dict, authors: list[dict], files: list[dict]) -> list[tuple]:
        rules = self.config.rules_for(pub.get(self.config.type_field))
        out = []
        for rule in rules.values():
            severity, issues, value, n = self.check_field(rule, pub, authors, files)
            out.append((pub["id"], rule.field, severity, rule.level, issues or None, value or None, n))
        return out

    # ------------------------------------------------------------ database
    def run(
        self,
        conn: psycopg.Connection,
        publication_ids=None,
        endpoint_ids=None,
        stop_event: threading.Event | None = None,
        progress=None,
    ) -> int:
        with conn.cursor() as cur:
            if publication_ids is not None:
                ids = sorted(publication_ids)
            elif endpoint_ids:
                ids = [r[0] for r in cur.execute("SELECT id FROM publications WHERE endpoint_id = ANY(%s) ORDER BY id", (list(endpoint_ids),))]
            else:
                ids = [r[0] for r in cur.execute("SELECT id FROM publications ORDER BY id")]
        total, done = len(ids), 0
        log.debug("compliance check of %d publications", total)
        insert = (
            "INSERT INTO compliance_results (publication_id, field, severity, rule_level, issues, value, occurrences, checked_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, now()) ON CONFLICT (publication_id, field) DO UPDATE SET "
            "severity = EXCLUDED.severity, rule_level = EXCLUDED.rule_level, issues = EXCLUDED.issues, "
            "value = EXCLUDED.value, occurrences = EXCLUDED.occurrences, checked_at = now()"
        )
        for start in range(0, total, BATCH):
            if stop_event is not None and stop_event.is_set():
                log.info("compliance check stopped")
                break
            chunk = ids[start:start + BATCH]
            with conn.cursor(row_factory=dict_row) as cur:
                pubs = cur.execute("SELECT * FROM publications WHERE id = ANY(%s)", (chunk,)).fetchall()
                authors: dict[int, list] = {}
                for row in cur.execute(
                    "SELECT pa.*, a.* FROM publication_authors pa JOIN authors a ON a.id = pa.author_id "
                    "WHERE pa.publication_id = ANY(%s) ORDER BY pa.publication_id, pa.position",
                    (chunk,),
                ):
                    authors.setdefault(row["publication_id"], []).append(row)
                files: dict[int, list] = {}
                for row in cur.execute(
                    "SELECT pf.*, f.* FROM publication_files pf JOIN files f ON f.id = pf.file_id "
                    "WHERE pf.publication_id = ANY(%s) ORDER BY pf.publication_id, pf.position",
                    (chunk,),
                ):
                    files.setdefault(row["publication_id"], []).append(row)
            results = []
            for pub in pubs:
                results.extend(self.check_publication(pub, authors.get(pub["id"], []), files.get(pub["id"], [])))
            try:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute("DELETE FROM compliance_results WHERE publication_id = ANY(%s)", (chunk,))
                        if results:
                            cur.executemany(insert, results)
            except psycopg.errors.ForeignKeyViolation:
                log.warning("publications were deleted during the compliance check, batch skipped")
            done += len(chunk)
            if progress:
                progress(done, total)
        log.debug("compliance check finished (%d publications)", done)
        return done
