"""Unit tests for File-SD Infrastructure & Port Registry (Prometheus + Grafana Core)."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

TEST_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TEST_DIR.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from monitoring_core.infra import (
    generate_bundle,
    get_central_prometheus_paths,
    register_prometheus_safe,
    revert_bundle,
    unregister_prometheus_safe,
)


class TestInfra(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_path = Path(self.temp_dir.name)
        self.prom_dir = self.base_path / "prometheus"
        self.prom_dir.mkdir()
        self.prom_file = self.prom_dir / "prometheus.yml"

        self.initial_yaml = """# Keep comments intact
global:
  scrape_interval: 15s

scrape_configs:
  - job_name: prometheus
    static_configs:
      - targets: ['localhost:9090']
"""
        self.prom_file.write_text(self.initial_yaml, encoding="utf-8")
        self.previous_prometheus_config = os.environ.get("PROMETHEUS_CONFIG")
        os.environ["PROMETHEUS_CONFIG"] = str(self.prom_file)

    def tearDown(self):
        if self.previous_prometheus_config is None:
            os.environ.pop("PROMETHEUS_CONFIG", None)
        else:
            os.environ["PROMETHEUS_CONFIG"] = self.previous_prometheus_config
        self.temp_dir.cleanup()

    def test_explicit_prometheus_config_is_strict_override(self):
        ambient_dir = self.base_path / "ambient" / "prometheus"
        ambient_dir.mkdir(parents=True)
        ambient_file = ambient_dir / "prometheus.yml"
        ambient_file.write_text("scrape_configs: []\n", encoding="utf-8")

        paths = get_central_prometheus_paths(self.base_path)
        self.assertEqual(paths, [self.prom_file.resolve()])
        self.assertNotIn(ambient_file.resolve(), paths)

    def test_file_sd_only_registration_preserves_prometheus_yml_and_blocks_port_collisions(self):
        info = {
            "name": "02-test-node-app",
            "short_name": "test-node-app",
            "language": "Node.js",
            "database": "MongoDB",
            "port": 5002,
            "scrape_mode": "native",
        }

        self.assertTrue(register_prometheus_safe(info, self.base_path, reload_prometheus=False))
        self.assertEqual(self.prom_file.read_text(encoding="utf-8"), self.initial_yaml)

        target_file = self.prom_dir / "targets" / "test-node-app.json"
        self.assertTrue(target_file.is_file())
        target_data = json.loads(target_file.read_text(encoding="utf-8"))
        self.assertEqual(target_data[0]["labels"]["project_id"], "test-node-app")

        # Idempotent re-register
        self.assertTrue(register_prometheus_safe(info, self.base_path, reload_prometheus=False))

        # Colliding port 5002 for another project must be rejected
        colliding = dict(info, name="other-app", short_name="other-app")
        self.assertFalse(register_prometheus_safe(colliding, self.base_path, reload_prometheus=False))
        self.assertFalse((self.prom_dir / "targets" / "other-app.json").exists())

        self.assertTrue(unregister_prometheus_safe(info, self.base_path, reload_prometheus=False))
        self.assertFalse(target_file.exists())

    def test_bundle_generation_and_revert(self):
        proj_dir = self.base_path / "my-project"
        proj_dir.mkdir()
        info = {
            "name": "my-project",
            "short_name": "my-project",
            "path": proj_dir,
            "port": 8080,
            "language": "Go",
        }

        generate_bundle(info, proj_dir)
        mon_dir = proj_dir / "monitoring"
        self.assertTrue(mon_dir.is_dir())
        self.assertTrue((mon_dir / "prometheus/prometheus.yml").is_file())
        self.assertTrue((mon_dir / ".monitoring-manifest.json").is_file())

        self.assertTrue(revert_bundle(info))
        self.assertFalse(mon_dir.exists())


if __name__ == "__main__":
    unittest.main()
