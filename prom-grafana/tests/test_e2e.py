"""End-to-End Lifecycle & Live HTTP Exposition Verification Tests."""

import http.server
import json
import os
import socketserver
import sys
import tempfile
import threading
import unittest
from pathlib import Path

TEST_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TEST_DIR.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from monitoring_core.detector import detect_project
from monitoring_core.infra import (
    generate_bundle,
    register_prometheus_safe,
    revert_bundle,
    unregister_prometheus_safe,
)
from monitoring_core.injector import inject_code, revert_code
from monitoring_core.project_builder.detector import detect_project as pb_detect_project
from monitoring_core.project_builder.generator import apply_project, remove_project


class _MockMetricsHandler(http.server.BaseHTTPRequestHandler):
    mode = "prom"

    def do_GET(self):
        if self.path == "/metrics":
            if self.mode == "html":
                body = b"<!DOCTYPE html><html><body>SPA Fallback</body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(body)
                return
            body = (
                "# HELP app_http_requests_total HTTP requests\n"
                "# TYPE app_http_requests_total counter\n"
                'app_http_requests_total{method="GET",route="/api/health",status_code="200"} 12\n'
                "# HELP app_http_request_duration_seconds HTTP latency\n"
                "# TYPE app_http_request_duration_seconds histogram\n"
                'app_http_request_duration_seconds_bucket{method="GET",route="/api/health",le="0.05"} 12\n'
                'app_http_request_duration_seconds_bucket{method="GET",route="/api/health",le="+Inf"} 12\n'
                'app_http_request_duration_seconds_sum{method="GET",route="/api/health"} 0.12\n'
                'app_http_request_duration_seconds_count{method="GET",route="/api/health"} 12\n'
                "process_resident_memory_bytes 24576000\n"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4")
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        if self.path == "/-/reload":
            self.send_response(200)
            self.end_headers()
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, format, *args):
        return


class TestE2EWorkflow(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_path = Path(self.temp_dir.name)
        self.prom_dir = self.base_path / "prometheus"
        (self.prom_dir / "targets").mkdir(parents=True)
        self.prom_file = self.prom_dir / "prometheus.yml"
        self.initial_prom = (
            "global:\n  scrape_interval: 10s\nrule_files:\n  - alert_rules.yml\n"
            "scrape_configs:\n"
            "  - job_name: prometheus\n    static_configs:\n      - targets: ['localhost:9090']\n"
            "  - job_name: file-sd-native\n    file_sd_configs:\n      - files: ['/etc/prometheus/targets/*.json']\n"
        )
        self.prom_file.write_text(self.initial_prom, encoding="utf-8")
        self.previous_prometheus_config = os.environ.get("PROMETHEUS_CONFIG")
        os.environ["PROMETHEUS_CONFIG"] = str(self.prom_file)

    def tearDown(self):
        if self.previous_prometheus_config is None:
            os.environ.pop("PROMETHEUS_CONFIG", None)
        else:
            os.environ["PROMETHEUS_CONFIG"] = self.previous_prometheus_config
        self.temp_dir.cleanup()

    def test_full_lifecycle_flask_app_file_sd_and_safe_revert(self):
        proj = self.base_path / "01-sample-flask-app"
        proj.mkdir()
        (proj / "requirements.txt").write_text("flask==2.3.0\n")
        entry_file = proj / "app.py"
        entry_file.write_text("""from flask import Flask

app = Flask(__name__)

@app.route('/api/items')
def items():
    return {'items': []}

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000)
""")

        info = detect_project(proj)
        self.assertEqual(info["language"], "Python")
        self.assertEqual(info["framework"], "Flask")
        self.assertEqual(info["port"], 5000)
        self.assertEqual(info["short_name"], "sample-flask-app")

        self.assertTrue(inject_code(info))
        self.assertTrue((proj / "monitoring.py").is_file())
        self.assertIn("# BEGIN auto-monitoring", entry_file.read_text())

        self.assertTrue(register_prometheus_safe(info, self.base_path, reload_prometheus=False))
        self.assertEqual(self.prom_file.read_text(), self.initial_prom)
        self.assertTrue((self.prom_dir / "targets" / "sample-flask-app.json").is_file())

        generate_bundle(info, proj)
        self.assertTrue((proj / "monitoring").is_dir())

        self.assertTrue(revert_code(info))
        self.assertFalse((proj / "monitoring.py").exists())
        self.assertNotIn("# BEGIN auto-monitoring", entry_file.read_text())

        self.assertTrue(unregister_prometheus_safe(info, self.base_path, reload_prometheus=False))
        self.assertFalse((self.prom_dir / "targets" / "sample-flask-app.json").exists())

        self.assertTrue(revert_bundle(info))
        self.assertFalse((proj / "monitoring").exists())

    def test_live_http_verification_and_reload_import_work_end_to_end(self):
        proj = self.base_path / "live-verified-api"
        proj.mkdir()
        (proj / "requirements.txt").write_text("fastapi\nprometheus-client\n")
        (proj / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n")

        with socketserver.TCPServer(("127.0.0.1", 0), _MockMetricsHandler) as srv:
            port = srv.server_address[1]
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                report = pb_detect_project(proj)

                _MockMetricsHandler.mode = "html"
                with self.assertRaises(RuntimeError):
                    apply_project(
                        report=report,
                        project=proj,
                        prometheus_dir=self.prom_dir,
                        metrics_target=f"127.0.0.1:{port}",
                        metrics_path="/metrics",
                        environment="test",
                        prometheus_container="not-a-real-prometheus",
                        reload_prometheus=True,
                        verify_live=True,
                        allow_pending=False,
                    )

                _MockMetricsHandler.mode = "prom"
                res = apply_project(
                    report=report,
                    project=proj,
                    prometheus_dir=self.prom_dir,
                    metrics_target=f"127.0.0.1:{port}",
                    metrics_path="/metrics",
                    environment="test",
                    prometheus_container="not-a-real-prometheus",
                    reload_prometheus=True,
                    verify_live=True,
                )
                readiness = json.loads((proj / ".monitoring" / "readiness.json").read_text(encoding="utf-8"))
                self.assertEqual(readiness["detected_contract"], "umb")
                self.assertEqual(readiness["panels"]["http_requests"]["state"], "Available")
                self.assertEqual(res["readiness"]["detected_contract"], "umb")

                remove_project(project=proj, project_id="live-verified-api", prometheus_dir=self.prom_dir)
            finally:
                srv.shutdown()


if __name__ == "__main__":
    unittest.main()
