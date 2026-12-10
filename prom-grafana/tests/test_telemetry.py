"""Unit tests for Unified Telemetry Contract & Official/Fallback Templates."""

import ast
import json
import sys
import unittest
from pathlib import Path

TEST_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TEST_DIR.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from monitoring_core.dashboard_builder import build_master_universal_dashboard, build_project_dashboard
from monitoring_core.project_builder.adapters import LANGUAGE_TEMPLATES
from monitoring_core.telemetry_contract import (
    HTTP_DURATION_BUCKETS_METRIC,
    HTTP_DURATION_HISTOGRAM,
    HTTP_ERRORS_COUNTER,
    HTTP_REQUESTS_COUNTER,
    detect_contract_from_metrics,
)
from monitoring_core.telemetry_templates import (
    get_go_monitoring_file_content,
    get_node_monitoring_file_content,
    get_python_monitoring_file_content,
)


class TestTelemetryTemplates(unittest.TestCase):

    def test_python_telemetry_template_uses_official_prometheus_client_and_safe_fallback(self):
        code = get_python_monitoring_file_content()
        ast.parse(code)
        self.assertIn("from prometheus_client import", code)
        self.assertIn("make_asgi_app", code)
        self.assertIn(HTTP_REQUESTS_COUNTER, code)
        self.assertIn(HTTP_DURATION_HISTOGRAM, code)
        self.assertIn(HTTP_ERRORS_COUNTER, code)
        self.assertNotIn("ru_maxrss", code)
        self.assertNotIn('status="200"}} 1', code)

    def test_node_telemetry_template_uses_prom_client_and_safe_fallback(self):
        code = get_node_monitoring_file_content()
        self.assertIn("require('prom-client')", code)
        self.assertIn("collectDefaultMetrics", code)
        self.assertIn(HTTP_REQUESTS_COUNTER, code)
        self.assertIn(HTTP_DURATION_HISTOGRAM, code)
        self.assertIn(HTTP_ERRORS_COUNTER, code)
        self.assertNotIn('status="200"}} 1', code)

    def test_go_telemetry_template_uses_client_golang_and_real_middleware(self):
        code = get_go_monitoring_file_content()
        self.assertIn("github.com/prometheus/client_golang/prometheus", code)
        self.assertIn("promhttp.HandlerFor", code)
        self.assertIn("TelemetryMiddleware", code)
        self.assertIn(HTTP_REQUESTS_COUNTER, code)
        self.assertIn(HTTP_DURATION_HISTOGRAM, code)
        self.assertIn(HTTP_ERRORS_COUNTER, code)
        self.assertNotIn("uptime*0.05", code)
        self.assertNotIn("/api/habits", code)
        self.assertNotIn("reqs = 1", code)

    def test_single_metric_contract_across_templates_alerts_and_dashboards(self):
        alert_rules = (PROJECT_ROOT / "prometheus" / "alert_rules.yml").read_text(encoding="utf-8")
        self.assertIn(HTTP_REQUESTS_COUNTER, alert_rules)
        self.assertIn(HTTP_DURATION_BUCKETS_METRIC, alert_rules)
        self.assertNotIn(" rate(http_requests_total", alert_rules)

        master_dash = json.dumps(build_master_universal_dashboard())
        self.assertIn(HTTP_REQUESTS_COUNTER, master_dash)
        self.assertIn(HTTP_DURATION_BUCKETS_METRIC, master_dash)
        self.assertIn("$project", master_dash)
        self.assertIn("$environment", master_dash)
        self.assertNotIn("expense_tracker_http_requests_total", master_dash)

        proj_dash = json.dumps(build_project_dashboard(
            {"project_id": "demo", "project_name": "Demo", "databases": []},
            metrics_target="host.docker.internal:8000",
        ))
        self.assertIn(HTTP_REQUESTS_COUNTER, proj_dash)
        self.assertIn(HTTP_DURATION_BUCKETS_METRIC, proj_dash)
        self.assertIn("$project", proj_dash)
        self.assertIn("$environment", proj_dash)

        for key in ("python", "python_flask", "javascript", "typescript", "go", "rust"):
            self.assertIn(HTTP_REQUESTS_COUNTER, LANGUAGE_TEMPLATES[key][1])

    def test_contract_detection_from_metrics(self):
        self.assertEqual(detect_contract_from_metrics({"app_http_requests_total", "up"}), "umb")
        self.assertEqual(detect_contract_from_metrics({"http_server_requests_seconds_count"}), "micrometer")
        self.assertEqual(detect_contract_from_metrics({"http_server_request_duration_seconds_count"}), "otel_http")
        self.assertEqual(detect_contract_from_metrics({"flask_http_request_total"}), "flask_exporter")
        self.assertEqual(detect_contract_from_metrics({"up", "process_cpu_seconds_total"}), "none")


if __name__ == "__main__":
    unittest.main()
