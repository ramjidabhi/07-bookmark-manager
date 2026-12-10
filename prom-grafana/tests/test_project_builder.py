"""Unit and Integration Tests for Project Builder, Verifier, Registry, Dashboards & Release Packager."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from monitoring_core.project_builder.adapters import instrumentation_assets
from monitoring_core.project_builder.detector import detect_project
from monitoring_core.project_builder.generator import (
    _ensure_rule_glob,
    _rules_yaml,
    _try_reload,
    apply_project,
    remove_project,
    validate_target,
)
from monitoring_core.verifier import validate_prometheus_config


class DetectorTests(unittest.TestCase):
    def test_detects_python_fastapi_sqlite_and_docker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "demo-api"
            root.mkdir()
            (root / "requirements.txt").write_text("fastapi\nprometheus-client\n", encoding="utf-8")
            (root / "main.py").write_text("import sqlite3\napp = FastAPI()\n", encoding="utf-8")
            (root / "Dockerfile").write_text("FROM python:3.12\nEXPOSE 8001\n", encoding="utf-8")
            (root / ".env").write_text("PASSWORD=do-not-read\n", encoding="utf-8")
            report = detect_project(root)
            self.assertIn("python", report["languages"])
            self.assertIn("FastAPI", report["frameworks"])
            self.assertTrue(report["deployment"]["dockerfile"])
            self.assertEqual(report["instrumentation"], "dependency-detected")
            self.assertEqual(report["confidence"], "HIGH")
            self.assertNotIn("do-not-read", json.dumps(report))

    def test_port_hints_prioritize_compose_app_port_over_mongo_or_k8s_ports(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "money-tracker"
            root.mkdir()
            (root / "package.json").write_text(json.dumps({"dependencies": {"express": "^4", "mongoose": "^8"}}), encoding="utf-8")
            (root / "docker-compose.yml").write_text(
                "\ufeffservices:\n  app:\n    ports:\n      - \"8002:8002\"\n  mongodb:\n    image: mongo:8\n    ports:\n      - \"27017:27017\"\n",
                encoding="utf-8",
            )
            k8s = root / "k8s"
            k8s.mkdir()
            (k8s / "values.yaml").write_text("service:\n  port: 80\n", encoding="utf-8")
            report = detect_project(root)
            self.assertEqual(report["port_hints"][0], "8002")
            self.assertNotIn("27017", report["port_hints"])

    def test_scan_excludes_embedded_monitoring_stack_and_backup_copies(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "01-task-tracker"
            root.mkdir()
            (root / "requirements.txt").write_text("fastapi\n", encoding="utf-8")
            (root / "main.py").write_text("import sqlite3\nfrom fastapi import FastAPI\n", encoding="utf-8")
            (root / "docker-compose.yml").write_text("services:\n  task-tracker:\n    build: .\n", encoding="utf-8")

            stack = root / "prom-grafana" / "monitoring_core"
            stack.mkdir(parents=True)
            (stack / "telemetry_templates.py").write_text("from flask import Flask\nconst express = require('express')\n", encoding="utf-8")
            (root / "prom-grafana-backup-20261129").mkdir()
            (root / "prom-grafana-backup-20261129" / "docker-compose.yml").write_text("services:\n  prometheus:\n  grafana:\n", encoding="utf-8")

            report = detect_project(root)
            self.assertEqual(report["languages"], ["python"])
            self.assertEqual(report["frameworks"], ["FastAPI"])
            self.assertEqual(report["deployment"]["compose_files"], ["docker-compose.yml"])
            self.assertEqual(report["deployment"]["docker_services"], ["task-tracker"])


class GeneratorTests(unittest.TestCase):
    def test_target_validation(self):
        self.assertEqual(validate_target("host.docker.internal:8001"), "host.docker.internal:8001")
        with self.assertRaises(ValueError):
            validate_target("http://user:password@host:8001/metrics")
        with self.assertRaises(ValueError):
            validate_target("host:99999")

    def test_rule_glob_added_once(self):
        source = "global:\n  scrape_interval: 10s\nrule_files:\n- alert_rules.yml\n"
        changed, did_change = _ensure_rule_glob(source, "projects/rules/*.yml")
        self.assertTrue(did_change)
        self.assertIn("- projects/rules/*.yml", changed)
        unchanged, did_change_again = _ensure_rule_glob(changed, "projects/rules/*.yml")
        self.assertFalse(did_change_again)
        self.assertEqual(changed, unchanged)

    def test_alerts_are_project_scoped_and_valid_yaml(self):
        import yaml
        report = {"project_id": "sample-api", "project_name": "Sample API"}
        rules = _rules_yaml(report, True)
        self.assertIn('up{project_id="sample-api",component="application"} == 0', rules)
        self.assertIn("groups", yaml.safe_load(rules))

    def test_try_reload_does_not_nameerror(self):
        ok, msg = _try_reload("http://127.0.0.1:59999/-/reload")
        self.assertFalse(ok)
        self.assertIn("Prometheus reload was not confirmed", msg)

    def test_apply_and_remove_project_bundle_and_registry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "sample-service"
            project.mkdir()
            (project / "requirements.txt").write_text("prometheus-client\n", encoding="utf-8")
            prom = root / "prometheus"
            (prom / "targets").mkdir(parents=True)
            grafana_dashboards = root / "grafana" / "provisioning" / "dashboards"
            grafana_dashboards.mkdir(parents=True)
            (prom / "prometheus.yml").write_text(
                "global:\n  scrape_interval: 10s\nrule_files:\n- alert_rules.yml\n"
                "scrape_configs:\n- job_name: file-sd-native\n  file_sd_configs:\n"
                "  - files:\n    - /etc/prometheus/targets/*.json\n",
                encoding="utf-8",
            )
            report = detect_project(project)
            apply_project(
                report=report, project=project, prometheus_dir=prom,
                metrics_target="host.docker.internal:8001", metrics_path="/custom/metrics",
                environment="test", prometheus_container="umb-test-container-that-does-not-exist",
                reload_prometheus=False, overwrite=False,
            )
            self.assertTrue((prom / "targets" / "sample-service.json").is_file())
            self.assertTrue((prom / "projects" / "registry.json").is_file())
            provisioned_dashboard = grafana_dashboards / "sample-service-umb.dashboard.json"
            self.assertTrue(provisioned_dashboard.is_file())
            dashboard_data = json.loads(provisioned_dashboard.read_text(encoding="utf-8"))
            self.assertEqual([v["name"] for v in dashboard_data["templating"]["list"]], ["project", "environment"])
            target = json.loads((prom / "targets" / "sample-service.json").read_text(encoding="utf-8"))
            self.assertEqual(target[0]["labels"]["__metrics_path__"], "/custom/metrics")
            self.assertIn("projects/rules/*.yml", (prom / "prometheus.yml").read_text(encoding="utf-8"))

            # Port conflict test
            project2 = root / "other-service"
            project2.mkdir()
            (project2 / "requirements.txt").write_text("fastapi\n", encoding="utf-8")
            (project2 / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")
            report2 = detect_project(project2)
            with self.assertRaises(ValueError):
                apply_project(
                    report=report2, project=project2, prometheus_dir=prom,
                    metrics_target="host.docker.internal:8001", metrics_path="/metrics",
                    environment="test", prometheus_container="umb-test-container-that-does-not-exist",
                    reload_prometheus=False,
                )

            extra = project / ".monitoring" / "notes.txt"
            extra.write_text("keep me", encoding="utf-8")
            remove_project(project=project, project_id="sample-service", prometheus_dir=prom)
            self.assertFalse((prom / "targets" / "sample-service.json").exists())
            self.assertFalse(provisioned_dashboard.exists())
            self.assertTrue(extra.exists())


class PromtoolAndVerificationTests(unittest.TestCase):
    def test_promtool_handles_permission_error_and_modern_docker_error_as_not_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            prom_dir = Path(tmp)
            with mock.patch("monitoring_core.verifier.shutil.which", return_value="/usr/bin/docker"):
                with mock.patch("monitoring_core.verifier.subprocess.run", side_effect=PermissionError("denied")):
                    res_perm = validate_prometheus_config(prom_dir, "universal-prometheus")
                    self.assertIsNone(res_perm["ok"])
                    self.assertEqual(res_perm["status"], "not_run")

                proc_conn = subprocess.CompletedProcess(
                    args=[], returncode=1, stdout="",
                    stderr="failed to connect to the docker API at npipe:////./pipe/dockerDesktopLinuxEngine",
                )
                with mock.patch("monitoring_core.verifier.subprocess.run", return_value=proc_conn):
                    res_conn = validate_prometheus_config(prom_dir, "universal-prometheus")
                    self.assertIsNone(res_conn["ok"])
                    self.assertEqual(res_conn["status"], "not_run")

    def test_promtool_checks_rules_separately_and_rolls_back_on_rule_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "rule-fail-app"
            project.mkdir()
            (project / "requirements.txt").write_text("fastapi\n", encoding="utf-8")
            (project / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")
            prom = root / "prometheus"
            (prom / "targets").mkdir(parents=True)
            (prom / "prometheus.yml").write_text(
                "rule_files:\n  - alert_rules.yml\n  - projects/rules/*.yml\n"
                "scrape_configs:\n- job_name: file-sd-native\n  file_sd_configs:\n  - files: ['/etc/prometheus/targets/*.json']\n",
                encoding="utf-8",
            )

            def fake_run(cmd, **_kwargs):
                if "check" in cmd and "config" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, stdout="SUCCESS", stderr="")
                if "test" in cmd and "-f" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                if "check" in cmd and "rules" in cmd:
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="FAILED: invalid rule expr")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            report = detect_project(project)
            with mock.patch("monitoring_core.verifier.shutil.which", return_value="/usr/bin/docker"):
                with mock.patch("monitoring_core.verifier.subprocess.run", side_effect=fake_run):
                    with self.assertRaises(RuntimeError):
                        apply_project(
                            report=report, project=project, prometheus_dir=prom,
                            metrics_target="host.docker.internal:8011", metrics_path="/metrics",
                            environment="test", prometheus_container="universal-prometheus", reload_prometheus=False,
                        )
            self.assertFalse((prom / "targets" / "rule-fail-app.json").exists())
            self.assertFalse((prom / "projects" / "rules" / "rule-fail-app.yml").exists())


class CombinedPlatformIntegrationTests(unittest.TestCase):
    def test_docker_compose_contains_only_prometheus_and_grafana(self):
        import yaml
        compose_path = Path(__file__).resolve().parents[1] / "docker-compose.yml"
        compose = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
        self.assertEqual(sorted(compose["services"].keys()), ["grafana", "prometheus"])
        self.assertEqual(compose["services"]["prometheus"]["image"], "prom/prometheus:v3.5.0")
        self.assertEqual(compose["services"]["grafana"]["image"], "grafana/grafana:12.2.0")


class UniversalFeatureTests(unittest.TestCase):
    def test_instrumentation_templates_generated_for_detected_languages(self):
        assets = instrumentation_assets(
            ["python", "javascript", "java", "csharp", "go", "php", "dart"],
            ["FastAPI", "Express", "Spring Boot", "ASP.NET Core"],
        )
        self.assertIn("python.fastapi.example.py", assets)
        self.assertIn("node.express.example.js", assets)
        self.assertIn("spring-boot.application.properties.example", assets)
        self.assertIn("aspnetcore.metrics.example.cs", assets)
        self.assertTrue(any(name.startswith("dart.") for name in assets))
        compile(assets["python.fastapi.example.py"], "python.fastapi.example.py", "exec")

    def test_release_packager_excludes_venv_secrets_and_bak(self):
        import zipfile
        from scripts.build_release import build_release_zip
        with tempfile.TemporaryDirectory() as tmp:
            zip_path = build_release_zip(Path(tmp))
            self.assertTrue(zip_path.is_file())
            with zipfile.ZipFile(zip_path) as zf:
                names = zf.namelist()
                self.assertFalse(any("/.venv/" in n for n in names))
                self.assertFalse(any("__pycache__" in n for n in names))
                self.assertFalse(any(n.endswith(".bak") for n in names))
                self.assertIn("prom-grafana/monitoring_cli.py", names)

    def test_grafana_health_retries_on_transient_boot_disconnect(self):
        import http.client
        from unittest.mock import patch
        from monitoring_core.verifier import check_grafana_health

        class _FakeResp:
            status = 200
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self):
                return b'{"database":"ok","version":"12.2.0"}'

        calls = {"n": 0}
        def fake_urlopen(req, timeout=3.0):
            calls["n"] += 1
            if calls["n"] == 1:
                raise http.client.RemoteDisconnected("booting")
            return _FakeResp()

        with patch("monitoring_core.verifier.urllib.request.urlopen", side_effect=fake_urlopen):
            res = check_grafana_health("http://127.0.0.1:3000", wait_sec=2.0)
        self.assertTrue(res["healthy"])
        self.assertEqual(res["version"], "12.2.0")
        self.assertEqual(calls["n"], 2)

    def test_parse_exposition_detects_umb_contract_from_type_headers_without_samples(self):
        from monitoring_core.verifier import parse_prometheus_exposition

        payload = (
            "# HELP process_resident_memory_bytes Resident memory\n"
            "# TYPE process_resident_memory_bytes gauge\n"
            "process_resident_memory_bytes 42000000\n"
            "# HELP app_http_requests_total Total HTTP requests.\n"
            "# TYPE app_http_requests_total counter\n"
        )
        parsed = parse_prometheus_exposition(payload)
        self.assertTrue(parsed["valid"])
        self.assertEqual(parsed["contract"], "umb")
        self.assertTrue(parsed["has_process_metrics"])

    def test_injected_monitoring_js_detected_and_rebuild_app_invokes_compose(self):
        from unittest.mock import MagicMock, patch
        from monitoring_core.project_builder.detector import detect_project
        from monitoring_core.project_builder.generator import apply_project

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "node-app"
            proj.mkdir()
            (proj / "package.json").write_text('{"name": "node-app", "dependencies": {"express": "^4.18.0"}}', encoding="utf-8")
            (proj / "server.js").write_text(
                "const express = require('express');\nconst app = express();\napp.listen(8002);\n",
                encoding="utf-8",
            )
            (proj / "docker-compose.yml").write_text("services:\n  app:\n    build: .\n    ports:\n      - '8002:8002'\n", encoding="utf-8")

            prom_dir = root / "prom"
            (prom_dir / "targets").mkdir(parents=True)
            (prom_dir / "prometheus.yml").write_text(
                "global:\n  scrape_interval: 15s\nrule_files:\n  - alert_rules.yml\nscrape_configs:\n  - job_name: file-sd-native\n    file_sd_configs:\n      - files: ['/etc/prometheus/targets/*.json']\n",
                encoding="utf-8",
            )
            (root / "grafana" / "provisioning" / "dashboards").mkdir(parents=True)

            report = detect_project(proj)
            mock_proc = MagicMock(returncode=0, stdout="", stderr="")
            with patch("monitoring_core.project_builder.generator.subprocess.run", return_value=mock_proc) as run_mock, \
                 patch("monitoring_core.project_builder.generator.verify_metrics_endpoint", side_effect=[
                     {"reachable": False, "valid": False, "url": "http://127.0.0.1:8002/metrics", "error": "booting"},
                     {"reachable": True, "valid": True, "url": "http://127.0.0.1:8002/metrics", "contract": "umb"},
                 ]), \
                 patch("monitoring_core.project_builder.generator.time.sleep", return_value=None), \
                 patch("monitoring_core.project_builder.generator._try_promtool", return_value=(None, "not_run")), \
                 patch("monitoring_core.project_builder.generator.build_readiness_report", return_value={"overall_status": "READY", "detected_contract": "umb", "prometheus_target": {"reachable": True, "up_count": 1, "total_count": 1}, "grafana": {"healthy": True, "dashboard_status": "loaded"}, "panels": {}}):
                res = apply_project(
                    report=report,
                    project=proj,
                    prometheus_dir=prom_dir,
                    metrics_target="host.docker.internal:8002",
                    metrics_path="/metrics",
                    environment="development",
                    prometheus_container="universal-prometheus",
                    reload_prometheus=False,
                    auto_inject=True,
                    rebuild_app=True,
                    verify_live=True,
                    allow_pending=True,
                )
            compose_calls = [c[0][0] for c in run_mock.call_args_list if "up" in c[0][0]]
            self.assertEqual(len(compose_calls), 1)
            self.assertEqual(compose_calls[0], ["docker", "compose", "-f", str(proj / "docker-compose.yml"), "up", "-d", "--build"])
            self.assertTrue(any("Rebuilt and restarted" in m for m in res["messages"]))
            report_after = detect_project(proj)
            self.assertEqual(report_after["instrumentation"], "dependency-detected")


if __name__ == "__main__":
    unittest.main()
