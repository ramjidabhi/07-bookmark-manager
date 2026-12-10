"""Tiny in-process stand-ins for Prometheus and Grafana, used to test `project check` without Docker.

They are deliberately simple: the fake Prometheus 'evaluates' a query by checking whether any metric name
used in it exists in the app's real /metrics output (so a dashboard that references a metric the app never
exposes fails exactly as it would against the real thing). This verifies our wiring and logic, NOT PromQL
semantics: that still needs a real Prometheus.
"""
from __future__ import annotations

import json
import threading
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional

from monitoring_core.checker import metric_names_in_expr, _family_names


class MockStack:
    def __init__(self, *, app_metrics_url: str, project_id: str, dashboard: Optional[Dict[str, Any]] = None,
                 dashboard_uid: str = "", target_up: bool = True, datasource_ok: bool = True,
                 grafana_password: str = "pw", register_target: bool = True,
                 prom_port: int = 0, graf_port: int = 0):
        self.prom_port, self.graf_port = prom_port, graf_port
        self.app_metrics_url = app_metrics_url
        self.project_id = project_id
        self.dashboard = dashboard
        self.dashboard_uid = dashboard_uid
        self.target_up = target_up
        self.datasource_ok = datasource_ok
        self.grafana_password = grafana_password
        self.register_target = register_target
        self.prom_server: Optional[ThreadingHTTPServer] = None
        self.graf_server: Optional[ThreadingHTTPServer] = None

    # ------------------------------------------------------------------ helpers
    def _app_names(self) -> list:
        try:
            with urllib.request.urlopen(self.app_metrics_url, timeout=2) as r:
                text = r.read().decode()
        except Exception:
            return []
        names = []
        for line in text.splitlines():
            if line and not line.startswith("#"):
                names.append(line.split("{")[0].split(" ")[0])
        return names

    def _evaluate(self, expr: str) -> Dict[str, Any]:
        names = _family_names(self._app_names()) | {"up"}
        used = metric_names_in_expr(expr)
        if "(" in expr and expr.count("(") != expr.count(")"):
            return {"status": "error", "errorType": "bad_data", "error": "parse error"}
        if used and all(n in names for n in used):
            return {"status": "success", "data": {"resultType": "vector", "result": [{"metric": {}, "value": [0, "1"]}]}}
        return {"status": "success", "data": {"resultType": "vector", "result": []}}

    # ------------------------------------------------------------------ servers
    def start(self) -> "MockStack":
        stack = self

        class Prom(BaseHTTPRequestHandler):
            def log_message(self, *a):  # silence
                pass

            def _send(self, code, payload):
                body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                url = urllib.parse.urlparse(self.path)
                if url.path == "/-/ready":
                    return self._send(200, b"Prometheus Server is Ready.")
                if url.path == "/api/v1/targets":
                    targets = []
                    if stack.register_target:
                        targets = [{"labels": {"project_id": stack.project_id, "component": "application", "job": "file-sd-native"},
                                    "health": "up" if stack.target_up else "down",
                                    "lastError": "" if stack.target_up else "connection refused"}]
                    return self._send(200, {"status": "success", "data": {"activeTargets": targets}})
                if url.path == "/api/v1/query":
                    q = urllib.parse.parse_qs(url.query).get("query", [""])[0]
                    return self._send(200, stack._evaluate(q))
                self._send(404, {"status": "error"})

        class Graf(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, payload):
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(payload).encode())

            def _authed(self) -> bool:
                import base64
                header = self.headers.get("Authorization", "")
                if not header.startswith("Basic "):
                    return False
                return base64.b64decode(header[6:]).decode() == f"admin:{stack.grafana_password}"

            def do_GET(self):
                path = urllib.parse.urlparse(self.path).path
                if path == "/api/health":
                    return self._send(200, {"database": "ok", "version": "12.2.0-mock"})
                if not self._authed():
                    return self._send(401, {"message": "Unauthorized"})
                if path == "/api/datasources/uid/prometheus/health":
                    if stack.datasource_ok:
                        return self._send(200, {"status": "OK", "message": "Successfully queried the Prometheus API."})
                    return self._send(400, {"status": "ERROR", "message": "connection refused"})
                if path == f"/api/dashboards/uid/{stack.dashboard_uid}" and stack.dashboard:
                    return self._send(200, {"dashboard": stack.dashboard, "meta": {}})
                self._send(404, {"message": "not found"})

            def do_POST(self):
                if not self._authed():
                    return self._send(401, {"message": "Unauthorized"})
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length) or b"{}")
                if urllib.parse.urlparse(self.path).path == "/api/ds/query":
                    expr = body["queries"][0]["expr"]
                    res = stack._evaluate(expr)
                    if res["status"] != "success":
                        return self._send(200, {"results": {"A": {"error": res["error"]}}})
                    return self._send(200, {"results": {"A": {"status": 200, "frames": []}}})
                self._send(404, {})

        self.prom_server = ThreadingHTTPServer(("127.0.0.1", self.prom_port), Prom)
        self.graf_server = ThreadingHTTPServer(("127.0.0.1", self.graf_port), Graf)
        for srv in (self.prom_server, self.graf_server):
            threading.Thread(target=srv.serve_forever, daemon=True).start()
        return self

    @property
    def prometheus_url(self) -> str:
        return f"http://127.0.0.1:{self.prom_server.server_address[1]}"

    @property
    def grafana_url(self) -> str:
        return f"http://127.0.0.1:{self.graf_server.server_address[1]}"

    def stop(self) -> None:
        for srv in (self.prom_server, self.graf_server):
            if srv:
                srv.shutdown()
                srv.server_close()
