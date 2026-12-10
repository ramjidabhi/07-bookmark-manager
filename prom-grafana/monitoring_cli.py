#!/usr/bin/env python3
"""Universal Auto-Monitoring Platform CLI — Prometheus + Grafana Core (v4.2.0)."""
from __future__ import annotations

import argparse
import json
import socket
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional, Set

try:
    import yaml
    HAS_YAML = True
except ImportError:
    yaml = None
    HAS_YAML = False

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from monitoring_core.colors import Colors, error, header, log, success, warn
from monitoring_core.detector import detect_project
from monitoring_core.infra import (
    get_central_prometheus_paths,
    revert_bundle,
    unregister_prometheus_safe,
)
from monitoring_core.injector import inject_code, revert_code
from monitoring_core.project_builder.detector import detect_project as pb_detect_project
from monitoring_core.project_builder.generator import (
    apply_project,
    build_plan,
    remove_project,
)
from monitoring_core.registry import audit_prometheus_duplicates, reconcile_prometheus_dir
from monitoring_core.verifier import build_readiness_report, validate_prometheus_config

INFRA_FOLDERS: Set[str] = {
    "prom-grafana", "monitoring_core", "grafana", "prometheus",
    "__pycache__", ".git", ".idea", ".vscode", "node_modules", "venv", ".venv", "dist", "scripts",
}


def load_monitor_ignore(workspace_dir: Path) -> Set[str]:
    ignored = set(INFRA_FOLDERS)
    ignore_file = workspace_dir / ".monitorignore"
    if ignore_file.is_file():
        try:
            for line in ignore_file.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#"):
                    ignored.add(line)
        except Exception:
            pass
    return ignored


def is_valid_project_dir(path: Path) -> bool:
    if not path.is_dir() or path.name.startswith("."):
        return False
    indicators = [
        path / "package.json", path / "backend/package.json",
        path / "requirements.txt", path / "backend/requirements.txt",
        path / "go.mod", path / "backend/go.mod",
        path / "pom.xml", path / "build.gradle",
        path / "Cargo.toml", path / "composer.json",
        path / "docker-compose.yml", path / "compose.yml", path / "Dockerfile",
        path / "server.js", path / "app.py",
    ]
    return any(ind.exists() for ind in indicators)


def _resolve_prometheus_dir() -> Path:
    prom_files = get_central_prometheus_paths(BASE_DIR)
    if prom_files:
        return prom_files[0].parent
    return BASE_DIR / "prometheus"


def print_advisory_report(info: Dict[str, Any], pb_report: Optional[Dict[str, Any]] = None) -> None:
    header("🔍 UNIVERSAL AUTO-MONITORING PLATFORM — PROJECT ANALYSIS")
    langs = ", ".join(pb_report["languages"]) if pb_report else info["language"]
    fws = ", ".join(pb_report["frameworks"]) if pb_report else info["framework"]
    conf = pb_report.get("confidence", info.get("confidence", "MEDIUM")) if pb_report else info.get("confidence", "MEDIUM")
    score = pb_report.get("confidence_score", "?") if pb_report else "?"
    print(f"  {Colors.BOLD}Project Name:{Colors.ENDC}   {Colors.CYAN}{info['name']}{Colors.ENDC}")
    print(f"  {Colors.BOLD}Languages:{Colors.ENDC}      {langs}")
    print(f"  {Colors.BOLD}Frameworks:{Colors.ENDC}     {fws}")
    print(f"  {Colors.BOLD}Port Candidate:{Colors.ENDC} {Colors.GREEN}{info['port']}{Colors.ENDC}")
    print(f"  {Colors.BOLD}Confidence:{Colors.ENDC}     {conf} ({score}/100)")
    if info.get("evidence"):
        print(f"  {Colors.BOLD}Evidence:{Colors.ENDC}       {'; '.join(info['evidence'][:5])}")
    print(f"{Colors.HEADER}{'=' * 70}{Colors.ENDC}\n")


def rebuild_docker_container(project_dir: Path) -> bool:
    if not HAS_YAML or yaml is None:
        return False
    for name in ["docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"]:
        compose_file = project_dir / name
        if not compose_file.is_file():
            continue
        try:
            data = yaml.safe_load(compose_file.read_text(encoding="utf-8-sig")) or {}
            services = data.get("services", {}) if isinstance(data, dict) else {}
            candidates = [s for s in ("app", "backend", "api", "server", "web") if s in services]
            if not candidates:
                return False
            svc = candidates[0]
            ps = subprocess.run(["docker", "compose", "ps", "-q", svc], cwd=str(project_dir), capture_output=True, timeout=5, check=False)
            if ps.returncode == 0 and ps.stdout.strip():
                log(f"Rebuilding Docker service '{svc}'...", Colors.CYAN, "🐳")
                up = subprocess.run(["docker", "compose", "up", "-d", "--build", svc], cwd=str(project_dir), capture_output=True, timeout=120, check=False)
                if up.returncode == 0:
                    success(f"Rebuilt & restarted Docker service '{svc}'!")
                    return True
        except Exception:
            pass
        break
    return False


def verify_monitoring(info: Dict[str, Any]) -> bool:
    header(f"🔍 LIVE VERIFICATION AUDIT: {info['name']}")
    pb_report = pb_detect_project(Path(info["path"]))
    pid = pb_report["project_id"]
    port = info["port"]
    manifest_file = Path(info["path"]) / ".monitoring" / "manifest.json"
    mon = {}
    if manifest_file.is_file():
        try:
            mon = json.loads(manifest_file.read_text(encoding="utf-8")).get("monitoring", {})
        except Exception:
            mon = {}

    readiness = build_readiness_report(
        project_id=pid,
        metrics_target=mon.get("metrics_target") or f"host.docker.internal:{port}",
        metrics_path=mon.get("metrics_path") or info.get("metrics_path", "/metrics"),
        dashboard_uid=mon.get("dashboard_uid") or f"umb-{pid[:36]}",
        check_live=True,
    )
    print(f"  Overall Readiness:  {Colors.GREEN if readiness['overall_status'] == 'READY' else Colors.YELLOW}{readiness['overall_status']}{Colors.ENDC}")
    print(f"  Detected Contract:  {readiness['detected_contract']}")
    for panel_name, p_info in readiness["panels"].items():
        st = p_info["state"]
        icon = "✅" if st == "Available" else ("⏳" if st == "Waiting for instrumentation" else "⚠️")
        print(f"  {icon} {panel_name:22s}: [{st}] {p_info['reason']}")
    print()
    return readiness["overall_status"] == "READY"


def diagnose_stack() -> bool:
    header("🛠️ PROMETHEUS & GRAFANA STACK DIAGNOSTICS")
    critical_ports = {9090: "Prometheus Web Server", 3000: "Grafana Dashboards"}
    all_open = True
    for port, name in critical_ports.items():
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(0.5)
        res = sock.connect_ex(("127.0.0.1", port))
        sock.close()
        if res == 0:
            success(f"Port {port:5d} is OPEN ({name})")
        else:
            warn(f"Port {port:5d} is CLOSED ({name})")
            all_open = False

    prom_dir = _resolve_prometheus_dir()
    audit = audit_prometheus_duplicates(prom_dir)
    if audit["static_app_jobs"] or audit["port_collisions"]:
        warn(f"Configuration drift detected in {prom_dir}: {audit}")
    else:
        success(f"Prometheus File-SD clean in {prom_dir}")

    if not (BASE_DIR / ".env").is_file():
        warn("No .env file found in prom-grafana/. Copy .env.example to .env.")

    try:
        with urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:9090/api/v1/targets"), timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            targets = data.get("data", {}).get("activeTargets", [])
            up_count = sum(1 for t in targets if t.get("health") == "up")
            print(f"  Prometheus Targets: {len(targets)} ({up_count} UP, {len(targets) - up_count} DOWN)")
    except Exception as exc:
        warn(f"Prometheus targets query failed: {exc}")
    print()
    return all_open


def run_ci_pipeline(_workspace_dir: Path) -> bool:
    header("🤖 RUNNING AUTOMATED CI/CD QUALITY GATE")
    import unittest
    loader = unittest.TestLoader()
    suite = loader.discover(start_dir=str(BASE_DIR / "tests"), pattern="test_*.py")
    test_result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not test_result.wasSuccessful():
        error("Test suite FAILED!")
        return False
    success(f"All {test_result.testsRun} tests passed cleanly!")
    prom_check = validate_prometheus_config(_resolve_prometheus_dir())
    if prom_check["ok"] is True:
        success(f"promtool passed: {prom_check['message']}")
    elif prom_check["ok"] is False:
        error(f"promtool failed: {prom_check['message']}")
        return False
    else:
        warn(f"promtool skipped: {prom_check['message']}")
    diagnose_stack()
    return True


def apply_monitoring(
    info: Dict[str, Any],
    *,
    force_upgrade: bool = False,
    dry_run: bool = False,
    auto_build: bool = False,
    inject: bool = False,
    allow_pending: bool = True,
    yes: bool = False,
) -> bool:
    project_path = Path(info["path"])
    pb_report = pb_detect_project(project_path)
    port = int(pb_report["port_hints"][0]) if pb_report.get("port_hints") else int(info["port"])
    metrics_target = f"host.docker.internal:{port}"
    metrics_path = info.get("metrics_path", "/metrics")

    if inject:
        if not inject_code(info, force_upgrade=force_upgrade, dry_run=dry_run):
            warn("Source injection skipped/unsupported for this stack; generating templates & registering target.")

    if dry_run:
        plan_data = build_plan(pb_report, metrics_target=metrics_target, metrics_path=metrics_path, environment="development")
        for out in plan_data["outputs"]:
            print(f"  - {out}")
        return True

    try:
        res = apply_project(
            report=pb_report,
            project=project_path,
            prometheus_dir=_resolve_prometheus_dir(),
            metrics_target=metrics_target,
            metrics_path=metrics_path,
            environment="development",
            prometheus_container="universal-prometheus",
            reload_prometheus=True,
            overwrite=True,
            verify_live=True,
            allow_pending=allow_pending,
            yes=yes,
        )
    except Exception as exc:
        error(f"Apply failed: {exc}")
        return False

    for msg in res["messages"]:
        success(msg)
    for w in res["warnings"]:
        warn(w)
    if auto_build:
        rebuild_docker_container(project_path)
    return True


def revert_monitoring(info: Dict[str, Any], dry_run: bool = False) -> bool:
    project_path = Path(info["path"])
    pb_report = pb_detect_project(project_path)
    if (project_path / ".monitoring" / "manifest.json").is_file() and not dry_run:
        try:
            for msg in remove_project(project=project_path, project_id=pb_report["project_id"], prometheus_dir=_resolve_prometheus_dir()):
                log(msg, Colors.GREEN, "✓")
        except Exception as exc:
            warn(f"Project bundle removal warning: {exc}")
    revert_code(info, dry_run=dry_run)
    unregister_prometheus_safe(info, BASE_DIR, dry_run=dry_run)
    revert_bundle(info, dry_run=dry_run)
    return True


def main():
    if len(sys.argv) > 1 and sys.argv[1].lower() == "project":
        original_argv = sys.argv[:]
        try:
            sys.argv = [original_argv[0], *original_argv[2:]]
            from monitoring_core.project_builder.cli import main as project_builder_main
            return project_builder_main()
        finally:
            sys.argv = original_argv

    parser = argparse.ArgumentParser(description="Universal Auto-Monitoring Platform — Prometheus + Grafana CLI (v4.2.0)")
    parser.add_argument("project_dir", nargs="?", default=None, help="Path to project directory (defaults to parent of prom-grafana or CWD)")
    parser.add_argument("--apply", action="store_true", help="Detect, register Prometheus target, and generate Grafana dashboard")
    parser.add_argument("--inject", "--legacy-inject", dest="inject", action="store_true", help="Opt-in: inject monitoring hook into supported Flask/FastAPI/Express source")
    parser.add_argument("--rebuild", action="store_true", help="Opt-in: rebuild matching Docker Compose app service after apply")
    parser.add_argument("--strict", action="store_true", help="Fail --apply if metrics endpoint is currently unreachable")
    parser.add_argument("--yes", action="store_true", help="Confirm LOW confidence detection")
    parser.add_argument("--verify", action="store_true", help="Verify live /metrics, Prometheus targets, PromQL, and Grafana")
    parser.add_argument("--diagnose", action="store_true", help="Check Prometheus/Grafana ports and File-SD cleanliness")
    parser.add_argument("--reconcile", action="store_true", help="Audit Prometheus configs for duplicate static jobs or port collisions")
    parser.add_argument("--archive-duplicates", action="store_true", help="Archive and remove static app jobs from prometheus.yml")
    parser.add_argument("--ci", action="store_true", help="Run automated tests, promtool, and diagnostics")
    parser.add_argument("--upgrade", action="store_true")
    parser.add_argument("--revert", "--rollback", dest="revert", action="store_true", help="Safely remove generated monitoring bundle and marker-only code hooks")
    parser.add_argument("--all", action="store_true", help="Process all projects in workspace")
    parser.add_argument("--workspace", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--exclude", help="Comma-separated project names to exclude")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    if args.reconcile:
        print(json.dumps(reconcile_prometheus_dir(_resolve_prometheus_dir(), archive_static_duplicates=args.archive_duplicates), indent=2))
        return 0
    if args.diagnose:
        return 0 if diagnose_stack() else 1

    workspace_dir = Path(args.workspace).resolve() if args.workspace else (BASE_DIR.parent if BASE_DIR.name == "prom-grafana" else BASE_DIR)
    if args.ci:
        return 0 if run_ci_pipeline(workspace_dir) else 1

    ignored = load_monitor_ignore(workspace_dir)
    if args.exclude:
        for ex in args.exclude.split(","):
            ignored.add(ex.strip())

    def _run_target(tdir: Path) -> bool:
        info = detect_project(tdir, port_override=args.port)
        pb_report = pb_detect_project(tdir)
        if args.revert:
            return revert_monitoring(info, dry_run=args.dry_run)
        if args.verify:
            return verify_monitoring(info)
        print_advisory_report(info, pb_report)
        if args.apply or args.upgrade:
            return apply_monitoring(
                info,
                force_upgrade=args.upgrade,
                dry_run=args.dry_run,
                auto_build=args.rebuild,
                inject=args.inject,
                allow_pending=not args.strict,
                yes=args.yes,
            )
        return True

    if args.all:
        projects = sorted([p for p in workspace_dir.iterdir() if p.is_dir() and p.name not in ignored and is_valid_project_dir(p)])
        return 0 if all(_run_target(p) for p in projects) else 1

    if args.project_dir is None:
        cwd = Path.cwd().resolve()
        target = BASE_DIR.parent if (cwd == BASE_DIR.resolve() or BASE_DIR.resolve() in cwd.parents) else cwd
    else:
        target = Path(args.project_dir).resolve()
    if not target.is_dir():
        error(f"Directory not found: {target}")
        return 1

    if args.json:
        print(json.dumps(pb_detect_project(target), indent=2))
        return 0

    return 0 if _run_target(target) else 1


if __name__ == "__main__":
    raise SystemExit(main())
