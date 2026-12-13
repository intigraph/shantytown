"""Validation for the opt-in RDF term representation of board reads."""
import os
import re

FORMAT = "rdf-terms-v2"
MEDIA = "application/vnd.quipu.rdf-terms.v2+json"
CONTRACT = "quipu.query/rdf-terms-v2"
LANG = "http://www.w3.org/1999/02/22-rdf-syntax-ns#langString"
LIMIT = 1024 * 1024


def enabled():
    mode = os.environ.get("ST_SEEDS_TYPED_CELLS", "0")
    if mode not in ("0", FORMAT):
        raise ValueError("unknown typed cell contract")
    return mode == FORMAT


def _iri(value):
    return isinstance(value, str) and re.fullmatch(
        r'[A-Za-z][A-Za-z0-9+.\-]*:[^\s<>"{}|^`\\\x00-\x1f]*', value)


def _valid(cell):
    if cell is None:  # Explicit UNBOUND
        return True
    if not isinstance(cell, dict) or not isinstance(cell.get("value"), str):
        return False
    kind, value = cell.get("type"), cell["value"]
    if kind == "uri":
        return len(cell) == 2 and _iri(value)
    if kind == "bnode":
        return len(cell) == 2 and re.fullmatch(r"[\w][\w.\-]*", value) and not value.endswith(".")
    if kind != "literal" or not _iri(cell.get("datatype")):
        return False
    if cell["datatype"] == LANG:
        lang = cell.get("xml:lang")
        return (len(cell) == 4 and isinstance(lang, str)
                and re.fullmatch(r"[A-Za-z]{1,8}(?:-[A-Za-z0-9]{1,8})*", lang))
    return len(cell) == 3


def validate(result):
    """Only complete SELECT answers can feed the item and context readers."""
    if (not isinstance(result, dict) or result.get("contract") != CONTRACT
            or result.get("result_kind") != "select" or len(result) != 6
            or result.get("truncated") is not False):
        raise ValueError("typed projection contract mismatch")
    columns, rows = result.get("columns"), result.get("rows")
    if (not isinstance(columns, list) or not all(isinstance(c, str) and c for c in columns)
            or len(set(columns)) != len(columns) or not isinstance(rows, list)
            or type(result.get("count")) is not int or result["count"] != len(rows)
            or len(rows) > 10_000):
        raise ValueError("incomplete typed projection")
    names = set(columns)
    for row in rows:
        if not isinstance(row, dict) or set(row) != names or not all(map(_valid, row.values())):
            raise ValueError("malformed typed projection row")
    return result


def item_row(row):
    """Keep the existing item decoder's predicate-specific type checks."""
    if (set(row) != {"graph", "s", "p", "value"}
            or any(not row[k] or row[k]["type"] != "uri" for k in ("graph", "s", "p"))
            or not row["value"] or row["value"]["type"] not in ("literal", "uri")):
        raise ValueError("unbound or unsupported item term")
    obj = row["value"]
    kind = "iri" if obj["type"] == "uri" else obj["datatype"]
    return dict(graph=row["graph"]["value"], s=row["s"]["value"],
                p=row["p"]["value"], o=obj["value"], kind=kind)
