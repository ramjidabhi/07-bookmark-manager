"""File-SD Prometheus Registration & Lifecycle Engine (Prometheus + Grafana Core)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

from .colors import Colors, error, log, success, warn
from .dashboard_builder import build_master_universal_dashboard
from .registry import find_port_conflicts, remove_project_record, upsert_project_record


def get_central_prometheus_paths(base_dir: Path) -> List[Path]:
    """Find central prometheus.yml files with PROMETHEUS_CONFIG as strict single-file override."""
    found: List[Path] = []
    env_prom = os.getenv("PROMETHEUS_CONFIG")
    if env_prom:
        explicit = Path(env_prom).expanduser().resolve()
        return [explicit] if explicit.is_file() else []

    local_candidates = [
        base_dir / "prometheus" / "prometheus.yml",
        base_dir / "prom-grafana" / "prometheus" / "prometheus.yml",
        base_dir.parent / "prom-grafana" / "prometheus" / "prometheus.yml",
        Path.cwd() / "prometheus" / "prometheus.yml",
        Path.cwd() / "prom-grafana" / "prometheus" / "prometheus.yml",
    ]
    for c in local_candidates:
        if c.is_file() and c.resolve() not in [f.resolve() for f in found]:
            found.append(c.resolve())

    return found


def reload_prometheus_lifecycle(port: int = 9090, container_name: str = "universal-prometheus") -> bool:
    """Reload Prometheus dynamically via HTTP POST /-/reload (with container restart fallback)."""
    url = f"http://127.0.0.1:{port}/-/reload"
    try:
        req = urllib.request.Request(url, data=b"", method="POST")
        with urllib.request.urlopen(req, timeout=3) as resp:
            if resp.status == 200:
                log("Reloaded Prometheus configuration instantly via /-/reload", Colors.GREEN, "⚡")
                return True
    except (urllib.error.URLError, TimeoutError, OSError):
        pass

    try:
        res = subprocess.run(
            ["docker", "restart", container_name],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=8,
            check=False,
        )
        if res.returncode == 0:
            log(f"Restarted container '{container_name}' to apply targets", Colors.GREEN, "🔄")
            return True
    except (subprocess.SubprocessError, FileNotFoundError, PermissionError, OSError):
        pass

    return False


def register_prometheus_safe(
    info: Dict[str, Any],
    base_dir: Path,
    dry_run: bool = False,
    reload_prometheus: bool = True,
    allow_port_reuse: bool = False,
) -> bool:
    """Register project strictly via File-SD (targets/*.json), never mutating prometheus.yml."""
    prom_files = get_central_prometheus_paths(base_dir)
    if not prom_files:
        warn("No central prometheus.yml located. Set PROMETHEUS_CONFIG to specify path.")
        return False

    port = int(info.get("port", 8000))
    job_name = info.get("short_name", info.get("name", "app"))
    target_host = f"host.docker.internal:{port}"
    metrics_path = info.get("metrics_path") or ("/actuator/prometheus" if info.get("language") == "Java" else "/metrics")
    environment = info.get("environment", "development")

    if dry_run:
        log(f"[DRY-RUN] Would register File-SD target for '{job_name}' (port: {port}) without modifying prometheus.yml", Colors.CYAN)
        return True

    success_count = 0
    for prom_file in prom_files:
        prom_dir = prom_file.parent
        targets_dir = prom_dir / "targets"
        targets_dir.mkdir(parents=True, exist_ok=True)

        if not allow_port_reuse:
            conflicts = find_port_conflicts(prom_dir, job_name, [target_host])
            if conflicts:
                first = conflicts[0]
                error(
                    f"Port {first['port']} already registered to '{first['owner']}' ({first['source']}). "
                    "Refusing duplicate port registration."
                )
                return False

        native_target_file = targets_dir / f"{job_name}.json"
        native_sd_data = [
            {
                "targets": [target_host],
                "labels": {
                    "project_id": job_name,
                    "project_name": info.get("name", job_name),
                    "app": job_name,
                    "job": job_name,
                    "environment": environment,
                    "language": str(info.get("language", "unknown")).lower(),
                    "database": str(info.get("database", "none")).split()[0].lower(),
                    "component": "application",
                    "managed_by": "universal-monitoring-builder",
                    "__metrics_path__": metrics_path,
                },
            }
        ]
        native_target_file.write_text(json.dumps(native_sd_data, indent=2) + "\n", encoding="utf-8")

        upsert_project_record(
            prom_dir,
            project_id=job_name,
            project_name=info.get("name", job_name),
            project_path=str(info.get("path", "")),
            languages=[str(info.get("language", "unknown")).lower()],
            frameworks=[str(info.get("framework", "unknown"))],
            databases=[str(info.get("database", "none")).lower()],
            deployment_type="docker-compose" if info.get("is_containerized") else "host-process",
            metrics_target=target_host,
            metrics_path=metrics_path,
            health_url=None,
            db_exporter_targets={},
            monitoring_status="REGISTERED_VIA_FILE_SD",
            dashboard_uid="universal-app-dashboard",
            registration_owner="file-sd-cli",
        )
        log(f"Configured File-SD target for '{job_name}' in {prom_dir} (prometheus.yml untouched)", Colors.GREEN, "✓")
        success_count += 1

    if reload_prometheus:
        reload_prometheus_lifecycle()
    return success_count > 0


def unregister_prometheus_safe(
    info: Dict[str, Any],
    base_dir: Path,
    dry_run: bool = False,
    reload_prometheus: bool = True,
) -> bool:
    """Safely remove a project's File-SD target without rewriting prometheus.yml."""
    prom_files = get_central_prometheus_paths(base_dir)
    job_name = info.get("short_name", info.get("name", "app"))

    if dry_run:
        log(f"[DRY-RUN] Would remove File-SD target for '{job_name}'", Colors.CYAN)
        return True

    for prom_file in prom_files:
        prom_dir = prom_file.parent
        targets_dir = prom_dir / "targets"
        if targets_dir.is_dir():
            (targets_dir / f"{job_name}.json").unlink(missing_ok=True)
        remove_project_record(prom_dir, job_name)
        success(f"Removed '{job_name}' File-SD target and registry entry from {prom_dir}")

    if reload_prometheus:
        reload_prometheus_lifecycle()
    return True


def base_dir_find_dashboard(start_dir: Path) -> Optional[Path]:
    """Find the master universal-app-dashboard.json across directories."""
    candidates = [
        start_dir / "prom-grafana/grafana/provisioning/dashboards/universal-app-dashboard.json",
        start_dir.parent / "prom-grafana/grafana/provisioning/dashboards/universal-app-dashboard.json",
        start_dir / "grafana/provisioning/dashboards/universal-app-dashboard.json",
        start_dir.parent / "grafana/provisioning/dashboards/universal-app-dashboard.json",
    ]
    for p in candidates:
        if p.is_file():
            return p.resolve()
    return None


def generate_bundle(info: Dict[str, Any], output_dir: Path, dry_run: bool = False):
    """Generate standalone project monitoring/ bundle with explicit manifest."""
    bundle_dir = output_dir / "monitoring"

    if dry_run:
        log(f"[DRY-RUN] Would generate standalone monitoring/ bundle in {info['name']}/", Colors.CYAN)
        return

    os.makedirs(bundle_dir / "prometheus", exist_ok=True)
    os.makedirs(bundle_dir / "grafana/provisioning/datasources", exist_ok=True)
    os.makedirs(bundle_dir / "grafana/provisioning/dashboards", exist_ok=True)

    manifest_files: List[str] = [
        "prometheus/prometheus.yml",
        "grafana/provisioning/datasources/datasource.yml",
        "grafana/provisioning/dashboards/dashboard.yml",
        "grafana/provisioning/dashboards/universal-app-dashboard.json",
    ]

    metrics_path = "/actuator/prometheus" if info.get("language") == "Java" else "/metrics"
    short_name = info.get("short_name", "app")
    port = info.get("port", 8000)
    lang = info.get("language", "unknown").lower()

    prom_yml = f"""global:
  scrape_interval: 10s

scrape_configs:
  - job_name: 'prometheus'
    static_configs:
      - targets: ['localhost:9090']

  - job_name: '{short_name}'
    metrics_path: '{metrics_path}'
    static_configs:
      - targets: ['host.docker.internal:{port}']
        labels:
          project_id: '{short_name}'
          app: '{short_name}'
          environment: 'development'
          language: '{lang}'
"""
    (bundle_dir / "prometheus/prometheus.yml").write_text(prom_yml, encoding="utf-8")

    ds_yml = """apiVersion: 1
datasources:
  - name: Prometheus
    uid: prometheus
    type: prometheus
    access: proxy
    url: http://prometheus:9090
    isDefault: true
    editable: true
"""
    (bundle_dir / "grafana/provisioning/datasources/datasource.yml").write_text(ds_yml, encoding="utf-8")

    dash_yml = f"""apiVersion: 1
providers:
  - name: '{short_name}'
    orgId: 1
    folder: ''
    type: file
    disableDeletion: false
    updateIntervalSeconds: 10
    options:
      path: /etc/grafana/provisioning/dashboards
"""
    (bundle_dir / "grafana/provisioning/dashboards/dashboard.yml").write_text(dash_yml, encoding="utf-8")

    master_dash = base_dir_find_dashboard(output_dir)
    target_dash = bundle_dir / "grafana/provisioning/dashboards/universal-app-dashboard.json"
    if master_dash and master_dash.is_file():
        shutil.copy2(master_dash, target_dash)
    else:
        target_dash.write_text(json.dumps(build_master_universal_dashboard(), indent=2) + "\n", encoding="utf-8")

    manifest_data = {
        "generator": "Universal Monitoring Engine v4.1",
        "project": info.get("name", "app"),
        "files": manifest_files,
    }
    (bundle_dir / ".monitoring-manifest.json").write_text(json.dumps(manifest_data, indent=2), encoding="utf-8")
    success(f"Generated standalone monitoring/ bundle with manifest in {info.get('name', 'project')}/")


def revert_bundle(info: Dict[str, Any], dry_run: bool = False) -> bool:
    """Safely remove only files recorded in .monitoring-manifest.json."""
    project_path = info.get("path")
    if not project_path:
        return False
    mon = Path(project_path) / "monitoring"
    if not mon.is_dir():
        return False

    manifest_file = mon / ".monitoring-manifest.json"
    if not manifest_file.is_file():
        log("No .monitoring-manifest.json found; skipping folder removal to protect user files.", Colors.YELLOW, "🛡️")
        return False

    try:
        manifest_data = json.loads(manifest_file.read_text(encoding="utf-8"))
        created_files = manifest_data.get("files", [])
    except Exception:
        created_files = []

    if dry_run:
        log(f"[DRY-RUN] Would remove {len(created_files)} tool-generated files from monitoring/", Colors.CYAN)
        return True

    for rel_path in created_files:
        f = mon / rel_path
        if f.is_file():
            f.unlink(missing_ok=True)
    manifest_file.unlink(missing_ok=True)

    for root, _dirs, _files in os.walk(str(mon), topdown=False):
        p = Path(root)
        if p != mon:
            try:
                if not any(p.iterdir()):
                    p.rmdir()
            except OSError:
                pass

    if mon.is_dir() and not any(mon.iterdir()):
        try:
            mon.rmdir()
            success("Removed empty monitoring/ folder")
        except OSError:
            pass
    else:
        log("Preserved custom user files inside monitoring/ directory", Colors.GREEN, "✓")

    return True
