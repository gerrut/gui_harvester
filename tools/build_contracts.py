#!/usr/bin/env python3
"""Build ODCS v3.1.0 data contracts from the harvester configuration.

    .venv/bin/python tools/build_contracts.py

Writes to contracts/:

* harvester-database-v1.odcs.yaml       the generic PostgreSQL database: every table and
  column, what it must contain (quality rules from config/compliance.yaml, as SQL checks
  plus the exact rule for the harvester), and how each column is filled from each
  metadata format (lineage plus the executable mapping from config/mapping_*.yaml)
* harvester-input-<format>-v1.odcs.yaml  one per metadata format: the source fields
  (XPath) the database is filled from

The contracts follow the Open Data Contract Standard (ODCS) v3.1.0, as used by the DURF
data mesh architecture (https://github.com/durf-project/durf-data-mesh-architecture).
ODCS has no executable mapping language and no conditional (per publication type)
rules, so two customProperties carry those exactly:

* harvesterMappings (on a column)  the XPath/transform per metadataPrefix
* harvesterRule (on a quality check) the compliance rule as the harvester applies it

For now config/mapping_*.yaml and config/compliance.yaml remain the source; run this
script after changing them. (Next step: the harvester reads the contracts directly.)
"""
from __future__ import annotations

import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from harvester.config import load_settings, load_yaml  # noqa: E402
from harvester.mapping import Mapping  # noqa: E402

VERSION = "0.1.0"
OUT = ROOT / "contracts"
DB_ID = "harvester-database-v1"
SEP = "; "
SEVERITY = {"required": "error", "recommended": "warning", "optional": "info"}
FORMATS = {  # metadataPrefix -> (contract id, human name, description)
    "nl_didl": ("harvester-input-nl-didl-v1", "NL-DIDL / MODS",
                "MPEG-21 DIDL container with MODS descriptive metadata, as agreed for Dutch repositories "
                "(EduStandaard DIDL-MODS). To be replaced by the DURF Dutch application profile of the "
                "OpenAIRE Guidelines for CRIS Managers (durf-cris-publications-v1)."),
    "oai_dc": ("harvester-input-oai-dc-v1", "Simple Dublin Core (oai_dc)",
               "Unqualified Dublin Core, the mandatory minimum format of OAI-PMH."),
}


# ----------------------------------------------------------------- helpers
def cp(prop: str, value, description: str | None = None) -> dict:
    d = {"property": prop, "value": value}
    if description:
        d["description"] = description
    return d


def sql_str(s: str) -> str:
    return "'" + str(s).replace("'", "''") + "'"


def sql_array(values) -> str:
    return "ARRAY[" + ", ".join(sql_str(v) for v in values) + "]::text[]"


def as_list(v):
    return [] if v is None else (list(v) if isinstance(v, (list, tuple)) else [v])


def xpath_join(context: str, xp: str) -> str:
    return xp if xp.startswith(("ancestor::", "/", "string(", "local-name(")) or xp in (".",) else f"{context}/{xp}"


# ------------------------------------------------------ fixed DB columns
FIXED = {
    "publications": [
        ("id", "bigint", "integer", True, "Internal id (generated).", {"primaryKey": True, "primaryKeyPosition": 1}),
        ("oai_identifier", "text", "string", True, "OAI-PMH identifier of the record (oai:header/oai:identifier).",
         {"unique": True, "source": "header/identifier"}),
        ("endpoint_id", "text", "string", True, "The endpoint (repository) the record was harvested from, as "
                                                "configured in the harvester.", {}),
        ("datestamp", "text", "string", False, "OAI-PMH datestamp of the record.", {"source": "header/datestamp"}),
        ("set_spec", "text", "string", False, "OAI-PMH setSpecs of the record, joined with '; '.",
         {"source": "header/setSpec"}),
        ("metadata_prefix", "text", "string", False, "metadataPrefix the record was harvested in.", {}),
        ("first_harvested", "timestamp with time zone", "timestamp", True, "When the record was first stored.", {}),
        ("last_updated", "timestamp with time zone", "timestamp", True, "When the record was last stored.", {}),
        ("work_key", "text", "string", False, "Key for copies of the same record within a repository: the first "
                                              "of URN:NBN, handle and DOI (see harvester/dedup.py).", {}),
        ("doi_key", "text", "string", False, "Normalised DOI (lower case, no resolver prefix).", {}),
        ("duplicate_of", "bigint", "integer", False, "Id of the original when this record is a copy of the same "
                                                     "publication in the same repository; copies are not counted.",
         {"fk": "publications.id"}),
        ("cross_duplicate_of", "bigint", "integer", False, "Id of the same publication (same DOI) in another "
                                                           "repository.", {"fk": "publications.id"}),
    ],
    "authors": [
        ("id", "bigint", "integer", True, "Internal id (generated).", {"primaryKey": True, "primaryKeyPosition": 1}),
        ("author_key", "text", "string", True, "Identity of the author: ORCID, DAI, ISNI and full name together "
                                               "(an author is only reused when all are identical).", {"unique": True}),
    ],
    "publication_authors": [
        ("publication_id", "bigint", "integer", True, "The publication.",
         {"primaryKey": True, "primaryKeyPosition": 1, "fk": "publications.id"}),
        ("author_id", "bigint", "integer", True, "The author.", {"fk": "authors.id"}),
        ("position", "integer", "integer", True, "Author order, from 1.", {"primaryKey": True, "primaryKeyPosition": 2}),
    ],
    "files": [
        ("id", "bigint", "integer", True, "Internal id (generated).", {"primaryKey": True, "primaryKeyPosition": 1}),
        ("file_key", "text", "string", True, "Identity of the file (its URL).", {"unique": True}),
    ],
    "publication_files": [
        ("publication_id", "bigint", "integer", True, "The publication.",
         {"primaryKey": True, "primaryKeyPosition": 1, "fk": "publications.id"}),
        ("file_id", "bigint", "integer", True, "The file.", {"fk": "files.id"}),
        ("position", "integer", "integer", True, "File order, from 1.", {"primaryKey": True, "primaryKeyPosition": 2}),
    ],
}
TABLE_DESCRIPTIONS = {
    "publications": "One row per harvested OAI-PMH record (unique oai_identifier). Repeating values are joined "
                    "with '; '. Records announced as deleted are removed.",
    "authors": "One row per unique author.",
    "publication_authors": "Authors of a publication, in author order, with the role and affiliation in that "
                           "publication.",
    "files": "One row per unique file (by URL).",
    "publication_files": "Files of a publication, in order.",
}


# ------------------------------------------------------------ input contracts
def field_property(name: str, spec, context_xpath: str, mode_default="join") -> dict:
    spec = {"xpath": spec} if isinstance(spec, str) else dict(spec)
    xps = as_list(spec.get("xpath"))
    repeating = spec.get("mode", mode_default) == "join"
    prop = {"name": name, "logicalType": "array" if repeating else "string"}
    if repeating:
        prop["items"] = {"logicalType": "string"}
    if xps:
        prop["physicalName"] = xpath_join(context_xpath, xps[0])
        prop["physicalType"] = "xpath"
    desc = []
    if spec.get("compose"):
        desc.append(f"Composed from {', '.join(spec['compose'].get('fields', []))}"
                    f" (separator {spec['compose'].get('sep', ' ')!r}).")
    if len(xps) > 1:
        desc.append("Fallback XPaths, first one with a value wins: " + " | ".join(
            xpath_join(context_xpath, x) for x in xps[1:]))
    if "value" in spec:
        desc.append(f"Constant value {spec['value']!r}.")
    if desc:
        prop["description"] = " ".join(desc)
    return prop


def input_contract(prefix: str, raw: dict) -> dict:
    cid, title, about = FORMATS[prefix]
    contexts = {"record": "oai:record", "header": "oai:header", "metadata": "oai:metadata/*",
                **(raw.get("contexts") or {})}
    default_ctx = raw.get("default_context", "record")

    def ctx_path(name):
        return contexts.get(name, name) if name != "record" else "."

    props = [
        {"name": "oai_identifier", "physicalName": "oai:header/oai:identifier", "physicalType": "xpath",
         "logicalType": "string", "required": True, "unique": True, "description": "OAI-PMH identifier."},
        {"name": "datestamp", "physicalName": "oai:header/oai:datestamp", "physicalType": "xpath",
         "logicalType": "string", "required": True},
        {"name": "set_spec", "physicalName": "oai:header/oai:setSpec", "physicalType": "xpath",
         "logicalType": "array", "items": {"logicalType": "string"}},
        {"name": "status", "physicalName": "oai:header/@status", "physicalType": "xpath", "logicalType": "string",
         "description": "'deleted' when the record was withdrawn; the publication is then removed."},
    ]
    for name, spec in (raw.get("publication") or {}).items():
        ctx = (spec.get("context") if isinstance(spec, dict) else None) or default_ctx
        props.append(field_property(name, spec, ctx_path(ctx)))
    for entity in ("authors", "files"):
        ent = raw.get(entity)
        if not ent:
            continue
        item_props = [field_property(n, s, ".", "join") for n, s in (ent.get("fields") or {}).items()]
        for p in item_props:  # relative to the item element
            if p.get("physicalName", "").startswith("./"):
                p["physicalName"] = p["physicalName"][2:]
        props.append({
            "name": entity, "logicalType": "array", "physicalType": "xpath",
            "physicalName": xpath_join(ctx_path(ent.get("context", "record")), ent["items"]),
            "description": f"One item per {entity[:-1]}; the fields below are relative to the item element.",
            "items": {"logicalType": "object", "properties": item_props},
        })
    return {
        "apiVersion": "v3.1.0", "kind": "DataContract", "id": cid,
        "name": f"Harvester input: {title} records over OAI-PMH", "version": VERSION, "status": "draft",
        "domain": "institutional-research-output", "dataProduct": f"oai_pmh_{prefix}",
        "tags": ["harvester", "oai-pmh", prefix],
        "description": {
            "purpose": f"Describes the {title} records the harvester reads: which source field (XPath, relative to "
                       f"the oai:record element) each value comes from. {about}",
            "usage": f"Input of {DB_ID}: its columns refer to these properties in transformSourceObjects.",
            "limitations": "Generated by tools/build_contracts.py from config/mapping_" + prefix + ".yaml. Lists "
                           "only the fields the harvester uses, not the whole format.",
        },
        "customProperties": [
            cp("oaiPmhMetadataPrefix", prefix),
            cp("namespaces", raw.get("namespaces") or {}, "XML namespace prefixes used in the XPaths."),
            cp("contexts", contexts, "Named starting points (XPath from oai:record) the fields are relative to."),
        ],
        "servers": [{"server": "example", "type": "api",
                     "location": f"https://repository.example/oai?verb=ListRecords&metadataPrefix={prefix}",
                     "description": "Placeholder: one OAI-PMH endpoint per repository (config/endpoints.yaml)."}],
        "schema": [{"name": "record", "physicalName": "oai:record", "physicalType": "xml-element",
                    "logicalType": "object",
                    "description": "Grain: one OAI-PMH record.", "properties": props}],
    }


# --------------------------------------------------------- compliance → SQL
def rule_dict(spec: dict) -> dict:
    keys = ("level", "not_empty", "pattern", "enum", "min_occurs", "max_occurs", "split", "ignore_case")
    return {k: spec[k] for k in keys if k in spec}


def fail_condition(column_ref: str, spec: dict, patterns: dict, enums: dict) -> str:
    """SQL condition that is true when the value(s) in column_ref break the rule (as harvester/compliance.py)."""
    split = spec.get("split", True)
    vals = (f"unnest(string_to_array({column_ref}, {sql_str(SEP)}))" if split else f"unnest(ARRAY[{column_ref}])")
    cnt = f"(SELECT count(*) FROM {vals} AS v(x) WHERE btrim(x) <> '')"
    conds = []
    if spec.get("not_empty") or spec.get("min_occurs"):
        conds.append(f"{cnt} = 0")
    if spec.get("pattern"):
        regex = patterns.get(spec["pattern"], spec["pattern"])
        op = "!~*" if spec.get("ignore_case") else "!~"
        conds.append(f"EXISTS (SELECT 1 FROM {vals} AS v(x) WHERE btrim(x) <> '' AND btrim(x) {op} {sql_str(regex)})")
    if spec.get("enum") is not None:
        values = enums.get(spec["enum"], spec["enum"]) if isinstance(spec["enum"], str) else spec["enum"]
        if spec.get("ignore_case"):
            conds.append(f"EXISTS (SELECT 1 FROM {vals} AS v(x) WHERE btrim(x) <> '' AND lower(btrim(x)) <> ALL("
                         f"{sql_array(str(v).lower() for v in values)}))")
        else:
            conds.append(f"EXISTS (SELECT 1 FROM {vals} AS v(x) WHERE btrim(x) <> '' AND btrim(x) <> ALL("
                         f"{sql_array(values)}))")
    if spec.get("max_occurs") is not None:
        conds.append(f"{cnt} > {int(spec['max_occurs'])}")
    if spec.get("min_occurs"):
        conds.append(f"({cnt} > 0 AND {cnt} < {int(spec['min_occurs'])})")
    return " OR ".join(f"({c})" for c in conds) if conds else "false"


def describe(field: str, spec: dict, scope: str, patterns: dict) -> str:
    parts = []
    if spec.get("not_empty"):
        parts.append("must not be empty")
    if spec.get("pattern"):
        parts.append(f"every value must match {spec['pattern']}")
    if spec.get("enum") is not None:
        parts.append(f"every value must be in the list {spec['enum'] if isinstance(spec['enum'], str) else 'given'}")
    if spec.get("min_occurs"):
        parts.append(f"at least {spec['min_occurs']}")
    if spec.get("max_occurs") is not None:
        parts.append(f"at most {spec['max_occurs']} value(s)")
    what = "; ".join(parts) or "no checks"
    return f"{field} ({spec.get('level', 'recommended')}, {scope}): {what}."


def quality_entry(qid: str, field: str, spec: dict, types: list[str], except_types: list[str],
                  table_info: dict, patterns: dict, enums: dict) -> dict | None:
    if types:
        type_cond = f"p.publication_type = {sql_str(types[0])}"
        scope = f"publication type {types[0]}"
    elif except_types:
        type_cond = f"coalesce(p.publication_type, '') <> ALL({sql_array(except_types)})"
        scope = "all publication types except " + ", ".join(except_types)
    else:
        type_cond, scope = "true", "all publication types"
    if field in ("authors", "files"):
        link = "publication_authors" if field == "authors" else "publication_files"
        n = f"(SELECT count(*) FROM {link} l WHERE l.publication_id = p.id)"
        conds = []
        if spec.get("not_empty"):
            conds.append(f"{n} = 0")
        elif spec.get("min_occurs") is not None:
            conds.append(f"{n} < {int(spec['min_occurs'])}")
        if spec.get("max_occurs") is not None:
            conds.append(f"{n} > {int(spec['max_occurs'])}")
        fail = " OR ".join(f"({c})" for c in conds) or "false"
    elif "." in field:
        entity, col = field.split(".", 1)
        link, table, alias, fk = (("publication_authors", "authors", "a", "author_id") if entity == "authors"
                                  else ("publication_files", "files", "f", "file_id"))
        ref = f"l.{col}" if col in table_info.get(link, set()) else f"{alias}.{col}"
        row_fail = fail_condition(ref, spec, patterns, enums)
        fail = (f"EXISTS (SELECT 1 FROM {link} l JOIN {table} {alias} ON {alias}.id = l.{fk} "
                f"WHERE l.publication_id = p.id AND ({row_fail}))")
    else:
        fail = fail_condition(f"p.{field}", spec, patterns, enums)
    if fail == "false":
        return None
    level = spec.get("level", "recommended")
    dims = "completeness" if (spec.get("not_empty") or spec.get("min_occurs")) and not (
        spec.get("pattern") or spec.get("enum")) else "conformity"
    query = (f"SELECT count(*) FROM publications p WHERE p.duplicate_of IS NULL AND {type_cond} AND ({fail})")
    rule = {"field": field, **rule_dict(spec),
            "appliesTo": ({"publicationTypes": types} if types else
                          {"publicationTypesExcept": except_types} if except_types else "all")}
    return {
        "id": qid, "name": f"{field}: {scope}", "type": "sql", "dimension": dims,
        "severity": SEVERITY.get(level, "warning"), "unit": "rows",
        "description": describe(field, spec, scope, patterns) + " Counts unique publications that break the rule.",
        "query": query, "mustBe": 0,
        "customProperties": [cp("harvesterRule", rule, "The rule as the harvester applies it per publication "
                                                       "(Compliance tab).")],
    }


# ----------------------------------------------------------- DB contract
def db_contract(mappings: dict[str, dict], compliance: dict) -> dict:
    patterns, enums = compliance.get("patterns") or {}, compliance.get("enums") or {}
    rules = compliance.get("rules") or {}
    default_rules = rules.get("*") or {}
    type_rules = {t: r or {} for t, r in rules.items() if t != "*"}

    # columns per table, with the mapping per format
    mapped: dict[str, dict[str, dict]] = {t: {} for t in FIXED}
    entity_cfg: dict[str, dict] = {"authors": {}, "files": {}}
    for prefix, raw in mappings.items():
        m = Mapping(raw, f"config/mapping_{prefix}.yaml")  # validates the mapping
        for col, spec in (raw.get("publication") or {}).items():
            mapped["publications"].setdefault(col, {})[prefix] = spec
        mapped["publications"].setdefault("publication_type", {})
        for entity, link in (("authors", "publication_authors"), ("files", "publication_files")):
            ent = raw.get(entity)
            if not ent:
                continue
            spec_obj = getattr(m, entity)
            entity_cfg[entity][prefix] = {k: ent[k] for k in ("context", "items", "vars", "key", "key_mode",
                                                             "link_fields") if k in ent}
            for col, spec in (ent.get("fields") or {}).items():
                table = link if col in spec_obj.link_columns else entity
                mapped[table].setdefault(col, {})[prefix] = spec
    table_info = {t: set(cols) for t, cols in mapped.items()}

    # quality checks per field
    quality_for: dict[tuple[str, str], list] = {}
    counter = {}

    def add(table, col, entry):
        if entry:
            quality_for.setdefault((table, col), []).append(entry)

    def target(field):
        if field in ("authors", "files"):
            return ("publications", None)
        if "." in field:
            entity, col = field.split(".", 1)
            link = "publication_authors" if entity == "authors" else "publication_files"
            return (link if col in table_info[link] else entity, col)
        return ("publications", field)

    def qid(field, scope):
        base = f"{field.replace('.', '_')}_{scope}"
        counter[base] = counter.get(base, 0) + 1
        return base if counter[base] == 1 else f"{base}_{counter[base]}"

    for field, spec in default_rules.items():
        if spec is None:
            continue
        except_types = sorted(t for t, r in type_rules.items() if field in r)
        add(*target(field), quality_entry(qid(field, "all"), field, spec, [], except_types, table_info,
                                          patterns, enums))
    for ptype, r in type_rules.items():
        for field, spec in r.items():
            if spec is None:
                continue
            add(*target(field), quality_entry(qid(field, ptype), field, spec, [ptype], [], table_info,
                                              patterns, enums))

    objects = []
    for table in ("publications", "authors", "publication_authors", "files", "publication_files"):
        props = []
        for name, ptype, ltype, required, desc, extra in FIXED[table]:
            p = {"name": name, "physicalName": name, "physicalType": ptype, "logicalType": ltype,
                 "required": required, "description": desc}
            for k in ("primaryKey", "primaryKeyPosition", "unique"):
                if k in extra:
                    p[k] = extra[k]
            if extra.get("fk"):
                p["relationships"] = [{"type": "foreignKey", "to": extra["fk"]}]
            if extra.get("source"):
                p["transformSourceObjects"] = [f"{FORMATS[f][0]}.record.{extra['source'].split('/')[-1]}"
                                               .replace("identifier", "oai_identifier").replace("setSpec", "set_spec")
                                               for f in mappings]
            props.append(p)
        for col in sorted(mapped[table]):
            per_format = mapped[table][col]
            p = {"name": col, "physicalName": col, "physicalType": "text", "logicalType": "string",
                 "required": False}
            if col == "publication_type":
                p["description"] = ("Publication type; info:eu-repo/semantics prefix removed (e.g. article). "
                                    "Decides which quality rules apply.")
            if per_format:
                p["transformSourceObjects"] = [f"{FORMATS[f][0]}.record."
                                               f"{col if table == 'publications' else (('authors' if 'author' in table else 'files') + '.' + col)}"
                                               for f in per_format]
                p["transformDescription"] = (
                    "Values of the source field, whitespace normalised; repeating values joined with '; '. "
                    "Exact XPath and transforms per format in customProperties.harvesterMappings.")
                p["customProperties"] = [cp("harvesterMappings",
                                            {f: ({"xpath": s} if isinstance(s, str) else s)
                                             for f, s in per_format.items()},
                                            "Executable mapping per metadataPrefix (harvester/mapping.py).")]
            if (table, col) in quality_for:
                p["quality"] = quality_for[(table, col)]
            props.append(p)
        obj = {"name": table, "physicalName": table, "physicalType": "table", "logicalType": "object",
               "description": TABLE_DESCRIPTIONS[table], "properties": props}
        if table == "publications" and (("publications", None) in quality_for):
            obj["quality"] = quality_for[("publications", None)]
        if table in entity_cfg and entity_cfg[table]:
            obj["customProperties"] = [cp("harvesterEntity", entity_cfg[table],
                                          "How rows are found in each format and when two are the same.")]
        objects.append(obj)

    settings = load_settings()
    db = settings.database
    return {
        "apiVersion": "v3.1.0", "kind": "DataContract", "id": DB_ID,
        "name": "Harvester database: Dutch research publications harvested over OAI-PMH",
        "version": VERSION, "status": "draft", "domain": "institutional-research-output",
        "dataProduct": "harvested_publications", "tags": ["harvester", "durf", "postgres"],
        "description": {
            "purpose": "The generic database the OAI-PMH harvester fills from several metadata formats, with one "
                       "structure for all repositories. For every column the contract says what it must contain, "
                       "how that is checked, and how it is filled from each format.",
            "usage": "Quality rules are SQL checks that each must return 0 (runnable with datacontract-cli against "
                     "the postgres server). The harvester applies the same rules per publication from "
                     "customProperties.harvesterRule (Compliance tab). Rules marked severity error/warning/info "
                     "are required/recommended/optional.",
            "limitations": "Draft, generated by tools/build_contracts.py from config/mapping_*.yaml and "
                           "config/compliance.yaml. Repeating values are text joined with '; ', not arrays; "
                           "publication types are info:eu-repo terms, not yet COAR URIs. Derived tables "
                           "(compliance_results, doi_prefixes) are not part of the contract.",
            "authoritativeDefinitions": [
                {"type": "businessDefinition",
                 "url": "https://github.com/durf-project/durf-data-mesh-architecture",
                 "description": "DURF data mesh architecture: data products and ODCS data contracts."},
            ],
        },
        "customProperties": [
            cp("inputContracts", [FORMATS[f][0] for f in mappings], "One input contract per metadata format."),
            cp("separator", SEP, "Separator of repeating values in text columns."),
            cp("complianceVocabularies", {"patterns": patterns, "enums": enums},
               "Named patterns and value lists the rules refer to."),
            cp("complianceSeverity", SEVERITY),
        ],
        "servers": [{"server": "local", "type": "postgres", "environment": "dev",
                     "host": db.get("host", "localhost"), "port": int(db.get("port", 5432)),
                     "database": db.get("dbname", "oai_harvest"), "schema": "public"}],
        "schema": objects,
    }


class _Dumper(yaml.SafeDumper):
    pass


def _str(dumper, s):
    style = "|" if "\n" in s else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", s, style=style)


_Dumper.add_representer(str, _str)


def write(path: Path, data: dict) -> None:
    header = ("# Generated by tools/build_contracts.py. Do not edit by hand: change config/mapping_*.yaml or\n"
              "# config/compliance.yaml and run the script again.\n")
    path.write_text(header + yaml.dump(data, Dumper=_Dumper, sort_keys=False, allow_unicode=True, width=120))


def main() -> None:
    settings = load_settings()
    mappings = {}
    for prefix, path in settings.mapping_files().items():
        if prefix not in FORMATS:
            print(f"skipped {prefix}: add it to FORMATS in this script")
            continue
        mappings[prefix] = load_yaml(path)
    compliance = load_yaml(settings.compliance_rules_file)
    OUT.mkdir(exist_ok=True)
    for prefix, raw in mappings.items():
        p = OUT / f"{FORMATS[prefix][0]}.odcs.yaml"
        write(p, input_contract(prefix, raw))
        print(f"wrote {p.relative_to(ROOT)}")
    p = OUT / f"{DB_ID}.odcs.yaml"
    write(p, db_contract(mappings, compliance))
    print(f"wrote {p.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
