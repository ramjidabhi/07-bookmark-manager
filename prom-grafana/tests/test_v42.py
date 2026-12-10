"""v4.2 tests: multi-stack detection/injection, DB exporters, requirements stage, readiness fix, end-to-end `check`."""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

TEST_DIR = Path(__file__).resolve().parent
ROOT = TEST_DIR.parent
for p in (ROOT, TEST_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from mock_stack import MockStack
from monitoring_core import checker
from monitoring_core.db_exporters import plan_exporters, render_compose, remove_exporter_files
from monitoring_core.detector import detect_project as legacy_detect
from monitoring_core.injector import inject_code, revert_code
from monitoring_core.project_builder.detector import detect_project
from monitoring_core.project_builder.generator import apply_project, remove_project
from monitoring_core.requirements import build_requirements, default_metrics_path, expected_contract
from monitoring_core.verifier import build_readiness_report


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _prom_dir(base: Path) -> Path:
    prom = base / "platform" / "prometheus"
    (prom / "targets").mkdir(parents=True)
    (prom / "projects" / "rules").mkdir(parents=True)
    shutil.copy2(ROOT / "prometheus" / "prometheus.yml", prom / "prometheus.yml")
    (base / "platform" / "grafana" / "provisioning" / "dashboards").mkdir(parents=True)
    return prom


class _Tmp(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.base = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()


class TestPortAndPathDefaults(_Tmp):
    def test_spring_metrics_path_default(self):
        self.assertEqual(default_metrics_path("Java", ["Spring Boot"]), "/actuator/prometheus")
        self.assertEqual(default_metrics_path("Python", ["Flask"]), "/metrics")
        self.assertEqual(expected_contract("Java", ["Spring Boot"]), "micrometer")
        self.assertEqual(expected_contract("C#", ["ASP.NET Core"]), "prometheus_net")
        self.assertEqual(expected_contract("Go", ["net/http"]), "umb")

    def test_database_ports_are_never_chosen_as_app_port(self):
        proj = self.base / "flask-pg"
        _write(proj / "app.py", "from flask import Flask\napp = Flask(__name__)\nif __name__ == '__main__':\n    app.run(host='0.0.0.0', port=5001)\n")
        _write(proj / "requirements.txt", "flask\npsycopg2-binary\n")
        _write(proj / "docker-compose.yml", "services:\n  db:\n    image: postgres:16\n    ports:\n      - '5432:5432'\n  web:\n    build: .\n    ports:\n      - '5001:5001'\n")
        report = detect_project(proj)
        self.assertEqual(int(report["port_hints"][0]), 5001)
        self.assertNotIn(5432, [int(x) for x in report["port_hints"]])
        self.assertIn("postgresql", " ".join(report["databases"]).lower())


class TestCliDefaults(_Tmp):
    def test_requirements_json_uses_actuator_path_for_spring(self):
        import subprocess
        proj = self.base / "spring-cli"
        _write(proj / "pom.xml", "<project>\n<parent><artifactId>spring-boot-starter-parent</artifactId></parent>\n<dependencies>\n"
                                 "<dependency><artifactId>spring-boot-starter-web</artifactId></dependency>\n</dependencies>\n</project>\n")
        _write(proj / "src" / "main" / "resources" / "application.properties", "server.port=8091\n")
        out = subprocess.run([sys.executable, str(ROOT / "monitoring_cli.py"), "project", "requirements", str(proj), "--json", "--no-write"],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        data = json.loads(out.stdout[out.stdout.index("{"):])
        self.assertEqual(data["metrics"]["path"], "/actuator/prometheus")
        self.assertEqual(data["metrics"]["target"], "host.docker.internal:8091")
        self.assertFalse((proj / ".monitoring").exists(), "--no-write must not create files")


class TestInjectionPerStack(_Tmp):
    def _inject_revert(self, proj: Path, watched: list[str]):
        before = {n: (proj / n).read_text() for n in watched}
        files_before = sorted(str(p.relative_to(proj)) for p in proj.rglob("*") if p.is_file())
        info = legacy_detect(proj)
        self.assertTrue(inject_code(info), "injection should be supported")
        changed = [n for n in watched if (proj / n).read_text() != before[n]]
        self.assertTrue(changed, "an entry/config file must be modified")
        revert_code(info)
        for n in watched:
            self.assertEqual((proj / n).read_text(), before[n], f"{n} not restored byte-for-byte")
        self.assertEqual(sorted(str(p.relative_to(proj)) for p in proj.rglob("*") if p.is_file()), files_before)

    def test_django_injection_prepends_middleware_and_reverts(self):
        proj = self.base / "django-app"
        _write(proj / "manage.py", "import os\nos.environ.setdefault('DJANGO_SETTINGS_MODULE', 'shop.settings')\n")
        _write(proj / "shop" / "__init__.py", "")
        settings = _write(proj / "shop" / "settings.py", 'MIDDLEWARE = [\n    "django.middleware.common.CommonMiddleware",\n]\nROOT_URLCONF = "shop.urls"\n')
        _write(proj / "requirements.txt", "django\n")
        self._inject_revert(proj, ["shop/settings.py"])
        info = legacy_detect(proj)
        inject_code(info)
        text = settings.read_text()
        self.assertIn('MIDDLEWARE = ["monitoring.UmbMetricsMiddleware", *MIDDLEWARE]', text)

    def test_spring_injection_adds_actuator_and_reverts(self):
        proj = self.base / "spring-app"
        _write(proj / "pom.xml", '<project>\n  <modelVersion>4.0.0</modelVersion>\n  <parent>\n    <groupId>org.springframework.boot</groupId>\n'
               '    <artifactId>spring-boot-starter-parent</artifactId>\n    <version>3.3.0</version>\n  </parent>\n  <dependencies>\n'
               '    <dependency>\n      <groupId>org.springframework.boot</groupId>\n      <artifactId>spring-boot-starter-web</artifactId>\n    </dependency>\n'
               '  </dependencies>\n</project>\n')
        _write(proj / "src" / "main" / "resources" / "application.properties", "server.port=8081\n")
        self._inject_revert(proj, ["pom.xml", "src/main/resources/application.properties"])
        inject_code(legacy_detect(proj))
        self.assertIn("micrometer-registry-prometheus", (proj / "pom.xml").read_text())

    def test_dotnet_injection_and_revert(self):
        proj = self.base / "dotnet-app"
        _write(proj / "Program.cs", 'var builder = WebApplication.CreateBuilder(args);\nvar app = builder.Build();\napp.MapGet("/", () => "ok");\napp.Run("http://0.0.0.0:5050");\n')
        _write(proj / "Api.csproj", '<Project Sdk="Microsoft.NET.Sdk.Web"><PropertyGroup><TargetFramework>net8.0</TargetFramework></PropertyGroup>\n</Project>')
        self._inject_revert(proj, ["Program.cs", "Api.csproj"])
        inject_code(legacy_detect(proj))
        self.assertIn("MapMetrics", (proj / "Program.cs").read_text())
        self.assertIn("prometheus-net.AspNetCore", (proj / "Api.csproj").read_text())

    def test_revert_never_deletes_a_user_file_with_the_same_name(self):
        proj = self.base / "go-user"
        _write(proj / "main.go", 'package main\n\nimport "net/http"\n\nfunc main() {\n\thttp.ListenAndServe(":8080", nil)\n}\n')
        user_file = _write(proj / "umb_monitoring.go", "package main\n// my own file\n")
        revert_code(legacy_detect(proj))
        self.assertTrue(user_file.exists(), "a file we did not generate must survive revert")


class TestDatabaseExporters(_Tmp):
    def test_postgres_and_redis_exporters_have_no_secrets_and_use_env_interpolation(self):
        proj = self.base / "svc"
        _write(proj / "app.py", "import redis\nimport psycopg2\nfrom flask import Flask\napp = Flask(__name__)\n")
        _write(proj / "requirements.txt", "flask\nredis\npsycopg2-binary\n")
        report = detect_project(proj)
        plan = plan_exporters(report, proj)
        engines = {e["engine"] for e in plan["exporters"]}
        self.assertTrue({"postgresql", "redis"} <= engines, engines)
        compose = render_compose(plan, report["project_id"])
        self.assertIn("${", compose)
        self.assertNotRegex(compose, r"(?im)^\s*\w*password\w*:\s*(?!\"\$\{)\S")
        self.assertIn("universal-monitoring-network", compose)

    def test_no_db_no_exporters(self):
        proj = self.base / "plain"
        _write(proj / "app.py", "from flask import Flask\napp = Flask(__name__)\n")
        _write(proj / "requirements.txt", "flask\n")
        self.assertEqual(plan_exporters(detect_project(proj), proj)["exporters"], [])


class TestReadinessIsHonest(unittest.TestCase):
    def _metrics_ok(self):
        return {"reachable": True, "valid": True, "contract": "umb", "has_process_metrics": True, "url": "x", "metric_names": []}

    def test_not_ready_when_prometheus_unreachable(self):
        with patch("monitoring_core.verifier.verify_metrics_endpoint", return_value=self._metrics_ok()), \
             patch("monitoring_core.verifier.get_prometheus_targets_for_project", return_value={"reachable": False, "targets": [], "up_count": 0, "total_count": 0}), \
             patch("monitoring_core.verifier.check_grafana_health", return_value={"healthy": True, "dashboard_status": "loaded"}):
            report = build_readiness_report(project_id="p", metrics_target="host.docker.internal:1", check_live=True)
        self.assertNotEqual(report["overall_status"], "READY")
        self.assertEqual(report["panels"]["application_status"]["state"], "Target unreachable")

    def test_not_ready_when_grafana_down(self):
        up = {"reachable": True, "targets": [{"labels": {"component": "application"}, "health": "up"}], "up_count": 1, "total_count": 1}
        with patch("monitoring_core.verifier.verify_metrics_endpoint", return_value=self._metrics_ok()), \
             patch("monitoring_core.verifier.get_prometheus_targets_for_project", return_value=up), \
             patch("monitoring_core.verifier.query_prometheus_samples", return_value={"has_samples": True}), \
             patch("monitoring_core.verifier.check_grafana_health", return_value={"healthy": False, "dashboard_status": "unchecked"}):
            report = build_readiness_report(project_id="p", metrics_target="host.docker.internal:1", check_live=True)
        self.assertEqual(report["overall_status"], "PARTIAL")

    def test_ready_only_when_everything_is_up(self):
        up = {"reachable": True, "targets": [{"labels": {"component": "application"}, "health": "up"}], "up_count": 1, "total_count": 1}
        with patch("monitoring_core.verifier.verify_metrics_endpoint", return_value=self._metrics_ok()), \
             patch("monitoring_core.verifier.get_prometheus_targets_for_project", return_value=up), \
             patch("monitoring_core.verifier.query_prometheus_samples", return_value={"has_samples": True}), \
             patch("monitoring_core.verifier.check_grafana_health", return_value={"healthy": True, "dashboard_status": "loaded"}):
            report = build_readiness_report(project_id="p", metrics_target="host.docker.internal:1", check_live=True)
        self.assertEqual(report["overall_status"], "READY")


class TestPromQLHelpers(unittest.TestCase):
    def test_metric_names_extraction(self):
        expr = 'sum by (route) (rate(app_http_requests_total{project_id="$project", status=~"5.."}[$__rate_interval])) / on() group_left() up'
        self.assertEqual(sorted(checker.metric_names_in_expr(checker.substitute_variables(expr, "p"))), ["app_http_requests_total", "up"])

    def test_histogram_family_matches_bucket_names(self):
        fams = checker._family_names(["app_http_request_duration_seconds_bucket", "app_http_request_duration_seconds_sum"])
        self.assertIn("app_http_request_duration_seconds", fams)

    def test_balanced(self):
        self.assertIsNone(checker.balanced_promql('rate(x{a="}"}[5m])'))
        self.assertIsNotNone(checker.balanced_promql("rate(x[5m]"))
        self.assertIsNotNone(checker.balanced_promql('x{a="b}'))


class TestCheckEndToEnd(_Tmp):
    """Runs `run_check` against a real local HTTP app plus mock Prometheus/Grafana servers."""

    def _app_server(self, with_http_metrics=True):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        body = "# TYPE process_resident_memory_bytes gauge\nprocess_resident_memory_bytes 1000\n"
        if with_http_metrics:
            body += ('# TYPE app_http_requests_total counter\napp_http_requests_total{method="GET",route="/",status="200"} 3\n'
                     '# TYPE app_http_request_duration_seconds histogram\napp_http_request_duration_seconds_bucket{le="+Inf",route="/"} 3\n'
                     "app_http_request_duration_seconds_sum 0.1\napp_http_request_duration_seconds_count 3\n"
                     '# TYPE app_http_errors_total counter\napp_http_errors_total{route="/"} 0\n')

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.path == "/metrics":
                    data = body.encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; version=0.0.4")
                else:
                    data = b"ok"
                    self.send_response(200)
                self.end_headers()
                self.wfile.write(data)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv.server_address[1]

    def _setup(self, *, stack_kwargs=None, with_http_metrics=True, password="pw", write_env=True):
        port = self._app_server(with_http_metrics)
        proj = self.base / "flask-pg"
        _write(proj / "app.py", "from flask import Flask\napp = Flask(__name__)\nif __name__ == '__main__':\n    app.run(port=%d)\n" % port)
        _write(proj / "requirements.txt", "flask\n")
        prom = _prom_dir(self.base)
        platform = prom.parent
        if write_env:
            _write(platform / ".env", f"GRAFANA_ADMIN_USER=admin\nGRAFANA_ADMIN_PASSWORD={password}\n")
        report = detect_project(proj)
        with patch("monitoring_core.project_builder.generator._try_promtool", return_value=(None, "skipped")):
            apply_project(report=report, project=proj, prometheus_dir=prom, metrics_target=f"host.docker.internal:{port}",
                          metrics_path="/metrics", environment="development", prometheus_container="x", reload_prometheus=False,
                          overwrite=True, verify_live=False, allow_pending=True)
        dash = json.loads((platform / "grafana" / "provisioning" / "dashboards" / f"{report['project_id']}-umb.dashboard.json").read_text())
        stack = MockStack(app_metrics_url=f"http://127.0.0.1:{port}/metrics", project_id=report["project_id"], dashboard=dash,
                          dashboard_uid=f"umb-{report['project_id'][:36]}", grafana_password=password, **(stack_kwargs or {})).start()
        self.addCleanup(stack.stop)
        return proj, prom, report, stack, port

    def _run(self, proj, prom, report, stack, **kw):
        return checker.run_check(project=proj, report=report, prometheus_dir=prom, prometheus_url=stack.prometheus_url,
                                 grafana_url=stack.grafana_url, platform_root=prom.parent, wait_sec=0.0, **kw)

    @staticmethod
    def _status(result, name):
        return next(c["status"] for c in result["checks"] if c["name"] == name)

    def test_healthy_pipeline_has_no_failures(self):
        proj, prom, report, stack, _ = self._setup()
        result = self._run(proj, prom, report, stack, traffic=5)
        self.assertEqual(result["mode"], "live")
        self.assertNotEqual(result["overall"], "FAIL", checker.format_check(result))
        for name in ("prometheus_ready", "grafana_ready", "grafana_datasource", "dashboard_loaded", "dashboard_static",
                     "app_metrics", "http_contract", "prometheus_target", "grafana_to_prometheus"):
            self.assertEqual(self._status(result, name), "pass", name)
        http_panels = [p for p in result["panels"] if "HTTP requests" in p["panel"]]
        self.assertTrue(http_panels and all(p["status"] == "pass" for p in http_panels))

    def test_app_without_http_metrics_warns_instead_of_pretending(self):
        proj, prom, report, stack, _ = self._setup(with_http_metrics=False)
        result = self._run(proj, prom, report, stack)
        self.assertEqual(self._status(result, "http_contract"), "warn")
        http_panels = [p for p in result["panels"] if "HTTP requests" in p["panel"]]
        self.assertTrue(http_panels and all(p["status"] == "warn" for p in http_panels))

    def test_target_down_fails(self):
        proj, prom, report, stack, _ = self._setup(stack_kwargs={"target_up": False})
        result = self._run(proj, prom, report, stack)
        self.assertEqual(self._status(result, "prometheus_target"), "fail")
        self.assertEqual(result["overall"], "FAIL")

    def test_target_not_registered_fails(self):
        proj, prom, report, stack, _ = self._setup(stack_kwargs={"register_target": False})
        self.assertEqual(self._status(self._run(proj, prom, report, stack), "prometheus_target"), "fail")

    def test_broken_datasource_fails(self):
        proj, prom, report, stack, _ = self._setup(stack_kwargs={"datasource_ok": False})
        self.assertEqual(self._status(self._run(proj, prom, report, stack), "grafana_datasource"), "fail")

    def test_wrong_datasource_uid_in_dashboard_fails_static_check(self):
        proj, prom, report, stack, _ = self._setup()
        stack.dashboard = None  # force the file to be used
        f = prom.parent / "grafana" / "provisioning" / "dashboards" / f"{report['project_id']}-umb.dashboard.json"
        f.write_text(f.read_text().replace('"uid": "prometheus"', '"uid": "other-ds"'))
        self.assertEqual(self._status(self._run(proj, prom, report, stack), "dashboard_static"), "fail")

    def test_missing_grafana_password_is_warned_not_crashed(self):
        proj, prom, report, stack, _ = self._setup(write_env=False)
        with patch.dict("os.environ", {}, clear=False):
            for k in ("GRAFANA_ADMIN_USER", "GRAFANA_ADMIN_PASSWORD"):
                __import__("os").environ.pop(k, None)
            result = self._run(proj, prom, report, stack)
        self.assertEqual(self._status(result, "grafana_login"), "warn")

    def test_offline_mode_still_validates_files_and_metrics(self):
        proj, prom, report, stack, port = self._setup()
        result = checker.run_check(project=proj, report=report, prometheus_dir=prom, prometheus_url="http://127.0.0.1:1",
                                   grafana_url="http://127.0.0.1:1", platform_root=prom.parent)
        self.assertEqual(result["mode"], "offline")
        self.assertEqual(self._status(result, "prometheus_ready"), "fail")
        self.assertEqual(self._status(result, "app_metrics"), "pass")
        self.assertEqual(result["overall"], "FAIL")  # stack down must never report success


class TestRemoveCleansEverything(_Tmp):
    def test_remove_deletes_exporter_and_requirement_files(self):
        proj = self.base / "svc"
        _write(proj / "app.py", "import redis\nfrom flask import Flask\napp = Flask(__name__)\n")
        _write(proj / "requirements.txt", "flask\nredis\n")
        prom = _prom_dir(self.base)
        report = detect_project(proj)
        with patch("monitoring_core.project_builder.generator._try_promtool", return_value=(None, "skipped")):
            apply_project(report=report, project=proj, prometheus_dir=prom, metrics_target="host.docker.internal:5000",
                          metrics_path="/metrics", environment="development", prometheus_container="x",
                          reload_prometheus=False, overwrite=True, verify_live=False, allow_pending=True)
        self.assertTrue((prom / "exporters").exists())
        remove_project(project=proj, project_id=report["project_id"], prometheus_dir=prom)
        self.assertEqual(list((prom / "exporters").glob(f"{report['project_id']}*")) if (prom / "exporters").exists() else [], [])
        self.assertFalse((prom / "targets" / f"{report['project_id']}.json").exists())


if __name__ == "__main__":
    unittest.main()
