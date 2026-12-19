"""A localhost Quipu stand-in that the REAL `shuttle export` and `shuttle verify` talk to.

`shuttle verify` failed on a real job run with "needs exactly one exported
start time": no exported start existed. The CLI was never at fault, so the
proof that a job run exports and verifies has to run the unmodified CLI over
HTTP, not a re-implementation of its checks. This serves exactly the surface
those two commands use, backed by rdflib named graphs, on 127.0.0.1 only, so
a test can never write to a deployment.

Strictness mirrors what the real store enforces: `/knot` into a graph that
was never created is refused, as Quipu's strict `graph` lane does.
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from rdflib import Dataset, Graph, URIRef


class OfflineQuipu:
    def __init__(self):
        self.ds = Dataset()
        self.kinds: dict[str, str] = {}
        self.datasets: dict[str, list[str]] = {}
        self.lock = threading.Lock()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._server.shutdown()
        self._server.server_close()

    def load(self, graph: str, turtle: str) -> None:
        """Seed a graph directly, as a human loads the identity graph."""
        with self.lock:
            self.kinds.setdefault(graph, "identity")
            self.ds.graph(URIRef(graph)).parse(data=turtle, format="turtle")

    def _scope(self, body: dict) -> Graph:
        g = Graph()
        if body.get("graph"):
            names = self.datasets.get(body["graph"], [body["graph"]])
        else:
            names = [n for n, k in self.kinds.items() if k in (body.get("include_kinds") or [])]
        for name in names:
            for triple in self.ds.graph(URIRef(name)):
                g.add(triple)
        return g

    def handle(self, method: str, path: str, body: dict) -> tuple[int, dict]:
        with self.lock:
            if method == "GET" and path.split("?")[0] == "/graphs":
                return 200, {"graphs": [{"iri": n, "labels": {"kind": k}}
                                        for n, k in self.kinds.items()]}
            if path == "/graph/create":
                self.kinds.setdefault(body["graph"], "operational")
                return 200, {}
            if path == "/graph/label":
                self.kinds[body["graph"]] = body.get("kind", "operational")
                return 200, {}
            if path == "/datasets":
                name = body["name"]
                if body["action"] == "show":
                    return 200, {"members": self.datasets.get(name, [])}
                if body["action"] == "create":
                    self.datasets[name] = list(body["members"])
                else:
                    self.datasets.pop(name, None)
                return 200, {}
            if path == "/knot":
                if body.get("graph") not in self.kinds:
                    return 400, {"error": "unknown graph"}
                self.ds.graph(URIRef(body["graph"])).parse(data=body["turtle"], format="turtle")
                return 200, {"conforms": True}
            if path == "/query":
                result = self._scope(body).query(body["query"])
                rows = [{str(k): str(v) for k, v in row.asdict().items()} for row in result]
                return 200, {"rows": rows, "truncated": False}
        return 404, {}

    def _handler(self):
        store = self

        class Handler(BaseHTTPRequestHandler):
            def _reply(self, method):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}") if length else {}
                status, payload = store.handle(method, self.path, body)
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self._reply("GET")

            def do_POST(self):
                self._reply("POST")

            def log_message(self, *args):
                pass

        return Handler
