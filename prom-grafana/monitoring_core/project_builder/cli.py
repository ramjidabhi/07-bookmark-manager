#!/usr/bin/env python3
"""Universal Auto-Monitoring Platform — Project CLI (Prometheus + Grafana Core)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ..registry import reconcile_prometheus_dir
from ..checker import format_check, run_check
from ..requirements import build_requirements, default_metrics_path, platform_prerequisite_status, write_requirements_bundle
from ..verifier import build_readiness_report
from .detector import detect_project
from .generator import apply_project, build_plan, remove_project


def _default_prometheus_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "prometheus"


def _resolve_default_project(project_arg: Path | None) -> Path:
    if project_arg is not None:
        return project_arg.expanduser().resolve()
    platform_root = Path(__file__).resolve().parents[2]
    cwd = Path.cwd().resolve()
    if cwd == platform_root or platform_root in cwd.parents:
        return platform_root.parent
    return cwd


def print_report(report: dict) -> None:
    print("\n========== PROJECT ANALYSIS ==========")
    for key in ("project_name", "project_id", "languages", "frameworks", "databases", "instrumentation"):
        print(f"{key.replace('_', ' ').title():<22}: {report.get(key)}")
    print(f"{'Confidence':<22}: {report.get('confidence')} ({report.get('confidence_score', '?')}/100)")
    print(f"{'Port Confidence':<22}: {report.get('port_confidence')} (hints: {report.get('port_hints') or 'none'})")
    print(f"{'Override File':<22}: {'.monitoring.yml loaded' if report.get('override_file_used') else 'none'}")
    print(f"{'Evidence Files':<22}: {report.get('evidence')}")
    if report.get("evidence_details"):
        print("Evidence Details:")
        for item in report["evidence_details"][:12]:
            print(f"  - [{item['category']}] {item['value']} <- {item['source']} ({item['signal']})")


def print_readiness(readiness: dict) -> None:
    print("\n========== MONITORING READINESS REPORT ==========")
    print(f"Overall Status   : {readiness.get('overall_status')}")
    print(f"Detected Contract: {readiness.get('detected_contract')}")
    prom = readiness.get("prometheus_targets", {})
    print(f"Prometheus Target: {prom.get('up', 0)}/{prom.get('total', 0)} UP")
    graf = readiness.get("grafana", {})
    print(f"Grafana Health   : {'healthy' if graf.get('healthy') else 'unreachable'} ({graf.get('dashboard_status')})")
    print("Panel Readiness:")
    for panel_name, info in (readiness.get("panels") or {}).items():
        print(f"  - {panel_name:<22}: [{info['state']}] {info['reason']}")


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="monitoring_cli.py project",
        description="Prometheus + Grafana automatic detection, target registration & dashboard generator.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    scan = sub.add_parser("scan", help="Detect languages, frameworks, databases, ports, and confidence.")
    scan.add_argument("project", nargs="?", type=Path, default=None)
    scan.add_argument("--project-id")
    scan.add_argument("--json", action="store_true")

    plan = sub.add_parser("plan", help="Preview generated files and warnings; makes no changes.")
    plan.add_argument("project", nargs="?", type=Path, default=None)
    plan.add_argument("--project-id")
    plan.add_argument("--auto", action="store_true", help="Auto-fill metrics-target from detected port.")
    plan.add_argument("--port", type=int, default=None)
    plan.add_argument("--metrics-target")
    plan.add_argument("--metrics-path", default=None, help="Default: /actuator/prometheus for Spring Boot, else /metrics.")
    plan.add_argument("--environment", default="development")

    apply = sub.add_parser("apply", help="Create monitoring bundle, File-SD target, alert rules & Grafana dashboard.")
    apply.add_argument("project", nargs="?", type=Path, default=None)
    apply.add_argument("--prometheus-dir", type=Path, default=_default_prometheus_dir())
    apply.add_argument("--project-id")
    apply.add_argument("--auto", action="store_true", help="Auto-fill metrics-target from detected port.")
    apply.add_argument("--port", type=int, default=None)
    apply.add_argument("--metrics-target")
    apply.add_argument("--metrics-path", default=None, help="Default: /actuator/prometheus for Spring Boot, else /metrics.")
    apply.add_argument("--environment", default="development")
    apply.add_argument("--prometheus-container", default="universal-prometheus")
    apply.add_argument("--reload", action="store_true")
    apply.add_argument("--overwrite", action="store_true")
    apply.add_argument("--inject", action="store_true", help="Opt-in: inject monitoring hook into supported Flask/FastAPI/Express source.")
    apply.add_argument("--rebuild-app", action="store_true", help="Rebuild/restart project docker-compose app after --inject so running containers expose /metrics.")
    apply.add_argument("--generate-patch", action="store_true")
    apply.add_argument("--allow-pending", action="store_true")
    apply.add_argument("--skip-live-check", action="store_true")
    apply.add_argument("--allow-port-reuse", action="store_true")
    apply.add_argument("--hide-unavailable-panels", action="store_true")
    apply.add_argument("--wait-scrape-sec", type=float, default=0.0)
    apply.add_argument("--yes", action="store_true")

    verify = sub.add_parser("verify", help="Verify live /metrics, Prometheus targets, PromQL samples, and Grafana.")
    verify.add_argument("project", nargs="?", type=Path, default=None)
    verify.add_argument("--project-id")
    verify.add_argument("--metrics-target")
    verify.add_argument("--metrics-path", default=None)
    verify.add_argument("--json", action="store_true")

    reqs = sub.add_parser("requirements", help="Stage 1: scan the project and write the Prometheus/Grafana requirements (nothing else is changed).")
    reqs.add_argument("project", nargs="?", type=Path, default=None)
    reqs.add_argument("--project-id")
    reqs.add_argument("--port", type=int, default=None)
    reqs.add_argument("--metrics-target")
    reqs.add_argument("--metrics-path", default=None)
    reqs.add_argument("--json", action="store_true")
    reqs.add_argument("--no-write", action="store_true", help="Print only; do not write .monitoring/requirements/.")

    check = sub.add_parser("check", help="Stage 3: prove metrics flow app -> Prometheus -> Grafana dashboard (live PromQL per panel).")
    check.add_argument("project", nargs="?", type=Path, default=None)
    check.add_argument("--project-id")
    check.add_argument("--prometheus-dir", type=Path, default=_default_prometheus_dir())
    check.add_argument("--prometheus-url", default="http://127.0.0.1:9090")
    check.add_argument("--grafana-url", default="http://127.0.0.1:3000")
    check.add_argument("--metrics-target")
    check.add_argument("--metrics-path", default=None)
    check.add_argument("--traffic", type=int, default=0, metavar="N", help="Send N harmless GET requests to the app first so request/latency series exist.")
    check.add_argument("--wait-sec", type=float, default=25.0, help="With --traffic: seconds to wait for Prometheus to scrape the new samples.")
    check.add_argument("--json", action="store_true")

    setup = sub.add_parser("setup", help="One shot: requirements -> inject -> apply -> reload -> check.")
    setup.add_argument("project", nargs="?", type=Path, default=None)
    setup.add_argument("--prometheus-dir", type=Path, default=_default_prometheus_dir())
    setup.add_argument("--project-id")
    setup.add_argument("--port", type=int, default=None)
    setup.add_argument("--metrics-target")
    setup.add_argument("--metrics-path", default=None)
    setup.add_argument("--environment", default="development")
    setup.add_argument("--no-inject", action="store_true", help="Do not modify application source (templates are still generated).")
    setup.add_argument("--rebuild-app", action="store_true", help="Rebuild the project's docker compose app after injection.")
    setup.add_argument("--start-exporters", action="store_true", help="Also start the generated database exporters (needs prometheus/exporters/<id>.env).")
    setup.add_argument("--traffic", type=int, default=20, metavar="N")
    setup.add_argument("--allow-port-reuse", action="store_true")
    setup.add_argument("--yes", action="store_true")
    setup.add_argument("--json", action="store_true")

    reconcile = sub.add_parser("reconcile", help="Audit (and optionally archive) duplicate static jobs and port collisions.")
    reconcile.add_argument("--prometheus-dir", type=Path, default=_default_prometheus_dir())
    reconcile.add_argument("--archive-duplicates", action="store_true")

    remove = sub.add_parser("remove", help="Remove only this project's generated monitoring files and registry entry.")
    remove.add_argument("project", nargs="?", type=Path, default=None)
    remove.add_argument("--prometheus-dir", type=Path, default=_default_prometheus_dir())
    remove.add_argument("--project-id")

    args = parser.parse_args()

    if args.command == "reconcile":
        res = reconcile_prometheus_dir(args.prometheus_dir.expanduser().resolve(), archive_static_duplicates=args.archive_duplicates)
        print(json.dumps(res, indent=2))
        return 0

    project = _resolve_default_project(getattr(args, "project", None))
    if not project.exists() or not project.is_dir():
        print(f"ERROR: Project directory not found: {project}", file=sys.stderr)
        return 2

    report = detect_project(project, getattr(args, "project_id", None))

    def _manifest_monitoring() -> dict:
        manifest_path = project / ".monitoring" / "manifest.json"
        if manifest_path.is_file():
            try:
                return json.loads(manifest_path.read_text(encoding="utf-8")).get("monitoring", {}) or {}
            except (OSError, ValueError):
                return {}
        return {}

    def _resolve_path(explicit: str | None, manifest_value: str | None = None) -> str:
        """explicit --metrics-path > manifest > per-stack default (Spring -> /actuator/prometheus)."""
        if explicit:
            return explicit
        if manifest_value:
            return manifest_value
        from ..detector import detect_project as legacy_detect
        legacy_info = legacy_detect(project)
        stack_default = default_metrics_path(legacy_info.get("language", ""), report.get("frameworks", []))
        if stack_default != "/metrics":
            return stack_default
        return legacy_info.get("metrics_path") or stack_default

    def _auto_fill_target() -> tuple[str | None, str]:
        m_target = getattr(args, "metrics_target", None)
        m_path = _resolve_path(getattr(args, "metrics_path", None))
        if getattr(args, "auto", False) and not m_target:
            from ..detector import detect_project as legacy_detect
            legacy_info = legacy_detect(project, port_override=getattr(args, "port", None))
            chosen_port = getattr(args, "port", None) or (
                report["port_hints"][0] if report.get("port_hints") else (
                    legacy_info.get("port") if legacy_info.get("confidence") != "LOW" else None
                )
            )
            if not chosen_port and report.get("framework_default_port"):
                chosen_port = report["framework_default_port"]
                print(
                    f"WARNING: No listen port found in the project; using the {'/'.join(report['frameworks'])} "
                    f"default {chosen_port}. If your app listens elsewhere pass --port N (or set `port:` in .monitoring.yml).",
                    file=sys.stderr,
                )
            if not chosen_port:
                raise ValueError(
                    "Cannot auto-select a port: nothing in the project states one and this framework has no safe default "
                    "(3000 is reserved for Grafana). Pass --port N or --metrics-target host.docker.internal:N."
                )
            m_target = f"host.docker.internal:{chosen_port}"
        return m_target, m_path

    if args.command == "requirements":
        try:
            m_target, m_path = _auto_fill_target()
        except ValueError:
            m_target, m_path = getattr(args, "metrics_target", None), _resolve_path(getattr(args, "metrics_path", None))
        from ..detector import detect_project as legacy_detect
        legacy_info = legacy_detect(project, port_override=getattr(args, "port", None))
        if not m_target:
            port = args.port or (report.get("port_hints") or [None])[0] or report.get("framework_default_port")
            m_target = f"host.docker.internal:{port}" if port else None
        req = build_requirements(report, legacy_info=legacy_info, project=project, metrics_target=m_target, metrics_path=m_path)
        written = [] if args.no_write else write_requirements_bundle(project, req)
        if args.json:
            print(json.dumps(req, indent=2))
            return 0
        print_report(report)
        print("\n========== STAGE 1: MONITORING REQUIREMENTS ==========")
        print(f"Scrape target      : {m_target or 'unknown (pass --port N)'}  path {req['metrics']['path']}")
        print(f"Automatic injection: {req['application_instrumentation']['injection']['mode'].upper()} - {req['application_instrumentation']['injection']['how']}")
        for pkg in req["application_instrumentation"]["packages"]:
            print(f"  package [{pkg['ecosystem']}] {pkg['package']} ({'required' if pkg['required'] else 'optional'})")
        for ex in req["database_monitoring"]["exporters"]:
            print(f"  database exporter: {ex['label']} -> {ex['image']} ({ex['target']})")
        for note in req["database_monitoring"]["notes"]:
            print(f"  NOTE: {note}")
        print("This machine:")
        for item in platform_prerequisite_status():
            print(f"  [{'OK' if item['ok'] else 'MISSING'}] {item['name']}: {item['detail']}")
        for path in written:
            print(f"Wrote {path}")
        return 0

    if args.command == "check":
        mon = _manifest_monitoring()
        result = run_check(
            project=project,
            report=report,
            prometheus_dir=args.prometheus_dir.expanduser().resolve(),
            prometheus_url=args.prometheus_url,
            grafana_url=args.grafana_url,
            metrics_target=args.metrics_target or mon.get("metrics_target"),
            metrics_path=_resolve_path(args.metrics_path, mon.get("metrics_path")),
            traffic=args.traffic,
            wait_sec=args.wait_sec,
        )
        print(json.dumps(result, indent=2)) if args.json else print(format_check(result))
        return 1 if result["overall"] == "FAIL" else 0

    if args.command == "setup":
        args.auto = True
        prom_dir = args.prometheus_dir.expanduser().resolve()
        try:
            m_target, m_path = _auto_fill_target()
            from ..detector import detect_project as legacy_detect
            req = build_requirements(report, legacy_info=legacy_detect(project, port_override=args.port), project=project,
                                     metrics_target=m_target, metrics_path=m_path)
            write_requirements_bundle(project, req)
            print("\n[1/4] Requirements written to " + str(project / ".monitoring" / "requirements"))
            print(f"      Automatic injection for this stack: {req['application_instrumentation']['injection']['mode'].upper()}")
            result = apply_project(
                report=report, project=project, prometheus_dir=prom_dir,
                metrics_target=m_target, metrics_path=m_path, environment=args.environment,
                prometheus_container="universal-prometheus", reload_prometheus=True, overwrite=True,
                verify_live=True, allow_pending=True, allow_port_reuse=args.allow_port_reuse, yes=args.yes,
                auto_inject=not args.no_inject, rebuild_app=args.rebuild_app, wait_scrape_sec=0.0,
                start_exporters=args.start_exporters,
            )
        except (ValueError, FileExistsError, FileNotFoundError, RuntimeError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        print("[2/4] Instrumentation: " + ("source injected (undo with: monitoring_cli.py --revert <project>)" if not args.no_inject else "skipped (--no-inject)"))
        print("[3/4] Prometheus target + Grafana dashboard generated")
        for message in result["messages"]:
            print(f"      - {message}")
        for warning in result["warnings"]:
            print(f"      WARNING: {warning}")
        print("[4/4] End-to-end check")
        check_result = run_check(
            project=project, report=report, prometheus_dir=prom_dir, metrics_target=m_target, metrics_path=m_path,
            traffic=args.traffic,
        )
        print(json.dumps(check_result, indent=2)) if args.json else print(format_check(check_result))
        if check_result["overall"] == "FAIL":
            print("\nNext: fix the [FAIL] lines above (restart/rebuild your app after injection), then run:\n"
                  f"  python monitoring_cli.py project check \"{project}\" --traffic 20")
        return 1 if check_result["overall"] == "FAIL" else 0

    if args.command == "scan":
        print(json.dumps(report, indent=2)) if args.json else print_report(report)
        return 0

    if args.command == "plan":
        try:
            m_target, m_path = _auto_fill_target()
            plan_data = build_plan(report, metrics_target=m_target, metrics_path=m_path, environment=args.environment)
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        print_report(report)
        print("\n========== DRY-RUN PLAN (NO FILES WRITTEN) ==========")
        for item in plan_data["outputs"]:
            print(f"- {item}")
        for warning in plan_data["warnings"]:
            print(f"WARNING: {warning}")
        for note in plan_data["notes"]:
            print(f"INFO: {note}")
        return 0

    if args.command == "verify":
        mon = _manifest_monitoring()
        port_hint = (report.get("port_hints") or [None])[0]
        m_target = args.metrics_target or mon.get("metrics_target") or (f"host.docker.internal:{port_hint}" if port_hint else None)
        m_path = _resolve_path(args.metrics_path, mon.get("metrics_path"))
        readiness = build_readiness_report(
            project_id=report["project_id"],
            metrics_target=m_target,
            metrics_path=m_path,
            dashboard_uid=mon.get("dashboard_uid") or f"umb-{report['project_id'][:36]}",
            check_live=True,
        )
        print(json.dumps(readiness, indent=2)) if args.json else print_readiness(readiness)
        return 0 if readiness["overall_status"] == "READY" else 1

    if args.command == "apply":
        try:
            m_target, m_path = _auto_fill_target()
            result = apply_project(
                report=report,
                project=project,
                prometheus_dir=args.prometheus_dir.expanduser().resolve(),
                metrics_target=m_target,
                metrics_path=m_path,
                environment=args.environment,
                prometheus_container=args.prometheus_container,
                reload_prometheus=args.reload,
                overwrite=args.overwrite,
                verify_live=not args.skip_live_check,
                allow_pending=args.allow_pending,
                allow_port_reuse=args.allow_port_reuse,
                yes=args.yes,
                auto_inject=args.inject,
                rebuild_app=args.rebuild_app,
                generate_patch=args.generate_patch,
                hide_unavailable_panels=args.hide_unavailable_panels,
                wait_scrape_sec=args.wait_scrape_sec,
            )
        except (ValueError, FileExistsError, FileNotFoundError, RuntimeError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        print_report(report)
        print("\n========== APPLIED ==========")
        for message in result["messages"]:
            print(f"- {message}")
        for warning in result["warnings"]:
            print(f"WARNING: {warning}")
        print_readiness(result["readiness"])
        print(f"\nProject monitoring bundle: {result['bundle_dir']}")
        return 0

    if args.command == "remove":
        try:
            messages = remove_project(
                project=project,
                project_id=report["project_id"],
                prometheus_dir=args.prometheus_dir.expanduser().resolve(),
            )
        except (ValueError, FileNotFoundError, RuntimeError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        print("\n========== REMOVED GENERATED PROJECT FILES ==========")
        for message in messages:
            print(f"- {message}")
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
