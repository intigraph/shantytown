"""Opt-in, endpoint-bound credentials for routed Seeds reads."""
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit
from urllib.request import build_opener, HTTPRedirectHandler


def split():
    # Partial configuration must never silently select an anonymous read.
    return "ST_SEEDS_READER_URL" in os.environ or "ST_SEEDS_READER_TOKEN_FILE" in os.environ


def headers(server):
    if not split():
        return {}
    endpoint = os.environ.get("ST_SEEDS_READER_URL", "").rstrip("/")
    parsed = urlsplit(endpoint)
    if (endpoint != server.rstrip("/") or parsed.scheme not in ("http", "https")
            or not parsed.hostname or parsed.username is not None or parsed.query or parsed.fragment):
        raise ValueError("Seeds reader endpoint mismatch")
    path = os.environ.get("ST_SEEDS_READER_TOKEN_FILE")
    if not path:
        raise ValueError("Seeds reader credential missing")
    token = Path(path).read_text(encoding="utf-8").rstrip("\r\n")
    if not re.fullmatch(r"[!-~]+", token):
        raise ValueError("invalid Seeds reader credential")
    return {"Authorization": "Bearer " + token}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, hdrs, newurl):
        raise ValueError("Seeds reader redirect refused")


def open_query(request, *, timeout):
    return build_opener(_NoRedirect()).open(request, timeout=timeout)


def check(result):
    if (not isinstance(result, dict) or result.get("error") or result.get("errors")
            or result.get("partial", False) is not False
            or result.get("has_more", False) is not False
            or result.get("refused", False) is not False
            or result.get("unknown", False) is not False
            or result.get("truncated", False) is not False
            or result.get("complete", True) is not True
            or result.get("state", "COMPLETE") not in ("COMPLETE", "OK")
            or result.get("status", "ok") not in ("ok", "OK", "complete")):
        raise ValueError("Seeds query completeness UNKNOWN")


def rank_rows(server, params, *, timeout, limit):
    """Render the bounded v2 carrier locally because /ask runs on one store."""
    from ._deadline_http import post
    from .query_identity import read_headers
    from .seeds_plate import SEEDS, _iri, _validate_query

    template = Path(__file__).with_name("seeds_rank.rq").read_text(encoding="utf-8")
    values = {"board": _iri(params["board"]), "namespace": SEEDS}
    for key in ("now", "owner", "directive_label", *(f"id{i:02}" for i in range(64))):
        default = "operator-directive" if key == "directive_label" else ""
        values[key] = json.dumps(params.get(key, default), ensure_ascii=False)
    query = re.sub(r"\{(\w+)\}", lambda match: values[match[1]], template)
    raw = post(server.rstrip("/") + "/query", json.dumps({"query": query}),
               {"Content-Type": "application/json", "X-Quipu-Client": "st",
                **read_headers(), **headers(server)}, timeout=timeout, max_bytes=512 * 1024, strict=True)
    result = json.loads(raw)
    check(result)
    rows = _validate_query(result, query)["rows"]
    if len(rows) >= limit:
        raise ValueError("rank query budget reached")
    return rows
