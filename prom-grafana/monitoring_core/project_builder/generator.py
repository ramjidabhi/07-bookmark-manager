"""Per-project Prometheus + Grafana bundle generator, validator, and lifecycle manager."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from ..dashboard_builder import build_project_dashboard
from ..db_exporters import (
    db_dashboard_specs,
    exporter_files,
    plan_exporters,
    remove_exporter_files,
    write_exporter_files,
)
from ..detector import detect_project as legacy_detect_project
from ..injector import generate_instrumentation_patch, inject_code
from ..registry import (
    find_port_conflicts,
    remove_project_record,
    upsert_project_record,
)
from ..requirements import build_requirements, expected_contract, write_requirements_bundle
from ..telemetry_contract import (
    HTTP_DURATION_HISTOGRAM,
    HTTP_ERRORS_COUNTER,
    HTTP_REQUESTS_COUNTER,
    promql_for_contract,
)
from ..verifier import (
    build_readiness_report,
    validate_prometheus_config,
    verify_metrics_endpoint,
    wait_for_prometheus_scrape,
)
from .adapters import instrumentation_assets

METRICS_GUIDES = {
    "python": ("prometheus-client", "https://github.com/prometheus/client_python"),
    "javascript": ("prom-client", "https://github.com/siimon/prom-client"),
    "typescript": ("prom-client", "https://github.com/siimon/prom-client"),
    "java": ("Micrometer with micrometer-registry-prometheus", "https://docs.micrometer.io/micrometer/reference/implementations/prometheus.html"),
    "csharp": ("prometheus-net", "https://github.com/prometheus-net/prometheus-net"),
    "go": ("prometheus/client_golang", "https://github.com/prometheus/client_golang"),
    "php": ("PromPHP client library or OpenTelemetry PHP", "https://github.com/PromPHP/prometheus_client_php"),
    "ruby": ("prometheus-client", "https://github.com/prometheus/client_ruby"),
    "rust": ("prometheus crate", "https://github.com/tikv/rust-prometheus"),
    "kotlin": ("Micrometer with Prometheus registry", "https://github.com/micrometer-metrics/micrometer"),
}


def validate_environment(value: str) -> str:
    value = value.strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}", value):
        raise ValueError("--environment must be 1-32 letters/numbers/dot/underscore/hyphen.")
    return value


def validate_target(target: str | None) -> str | None:
    if not target:
        return None
    target = target.strip()
    if "://" in target or "/" in target or "@" in target or "?" in target or "#" in target:
        raise ValueError("--metrics-target must be host:port only (no URL scheme, path, query, or secrets).")
    if not re.fullmatch(r"(?:[A-Za-z0-9._-]+|\[[0-9A-Fa-f:]+\]):\d{1,5}", target):
        raise ValueError("Invalid --metrics-target. Use a reachable host:port, e.g. host.docker.internal:8002.")
    port = int(target.rsplit(":", 1)[1])
    if port < 1 or port > 65535:
        raise ValueError("Metrics target port must be between 1 and 65535.")
    return target


def validate_metrics_path(path: str) -> str:
    if (not path.startswith("/") or "?" in path or "#" in path or ".." in path
            or any(ch.isspace() for ch in path)):
        raise ValueError("--metrics-path must be a safe absolute path such as /metrics or /actuator/prometheus.")
    return path


def build_plan(
    report: dict,
    *,
    metrics_target: str | None,
    metrics_path: str,
    environment: str,
) -> dict:
    metrics_target = validate_target(metrics_target)
    metrics_path = validate_metrics_path(metrics_path)
    environment = validate_environment(environment)

    outputs = [
        f"{report['project_path']}/.monitoring/manifest.json",
        f"{report['project_path']}/.monitoring/readiness.json",
        f"{report['project_path']}/.monitoring/grafana/{report['project_id']}.dashboard.json",
        f"{report['project_path']}/.monitoring/instrumentation/README.md and detected-language templates",
        f"<prometheus-dir>/projects/registry.json",
        f"<prometheus-dir>/targets/{report['project_id']}.json (if --metrics-target is supplied)",
        f"<prometheus-dir>/projects/rules/{report['project_id']}.yml",
        f"<grafana-provisioning-dir>/dashboards/{report['project_id']}-umb.dashboard.json",
    ]
    warnings = []
    notes = [
        "Core Prometheus + Grafana workflow: detects stack, generates/provisions dashboard & alert rules, and registers File-SD target.",
        f"Detection confidence: {report.get('confidence', 'UNKNOWN')} ({report.get('confidence_score', '?')}/100), Port confidence: {report.get('port_confidence', 'UNKNOWN')}.",
        f"Unified contract: {HTTP_REQUESTS_COUNTER} + {HTTP_DURATION_HISTOGRAM} + {HTTP_ERRORS_COUNTER}.",
    ]
    if report.get("confidence") == "LOW":
        warnings.append("Overall detection confidence is LOW. Add `.monitoring.yml` or pass --yes.")
    if report.get("port_confidence") == "LOW" and not metrics_target:
        warnings.append("Port detection confidence is LOW. Supply --metrics-target or --port.")
    if not metrics_target:
        warnings.append("No --metrics-target supplied: no /metrics scrape target will be registered.")
    if report["instrumentation"] == "not-detected":
        warnings.append("No Prometheus instrumentation detected yet. Pass --inject (Flask/FastAPI/Express) or integrate the generated template.")

    return {
        "outputs": outputs,
        "warnings": warnings,
        "notes": notes,
        "environment": environment,
    }


def _json_write(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _yaml_quote(value: str) -> str:
    return json.dumps(str(value), ensure_ascii=False)


def _target_data(report: dict, environment: str, target: str, metrics_path: str) -> list[dict]:
    labels = {
        "project_id": report["project_id"],
        "project_name": report["project_name"],
        "app": report["project_id"],
        "environment": environment,
        "runtime": ",".join(report["languages"]),
        "database": ",".join(report["databases"]),
        "managed_by": "universal-monitoring-builder",
        "component": "application",
        "__metrics_path__": metrics_path,
    }
    return [{"targets": [target], "labels": labels}]


def _rules_yaml(report: dict, has_metrics: bool, contract: str = "umb") -> str:
    pid = report["project_id"]
    rules = []
    if has_metrics:
        rules.extend([
            (f"{pid.replace('-', '_')}_MetricsTargetDown", f'up{{project_id="{pid}",component="application"}} == 0',
             f"Metrics endpoint for {report['project_name']} is not scrapeable."),
            (f"{pid.replace('-', '_')}_MetricsTargetMissing", f'absent(up{{project_id="{pid}",component="application"}})',
             f"Prometheus has no metrics target for {report['project_name']}."),
        ])
        if contract != "none":
            q = promql_for_contract(contract, f'project_id="{pid}"')
            rules.append((
                f"{pid.replace('-', '_')}_High5xxRate",
                f"{q['error_rate_pct']} > 5 and {q['rps']} > 0",
                f"High 5xx error rate detected on {report['project_name']}.",
            ))
            rules.append((
                f"{pid.replace('-', '_')}_HighLatencyP95",
                f"{q['p95_latency']} > 1.0",
                f"P95 request latency exceeded 1.0s on {report['project_name']}.",
            ))
    if not rules:
        rules.append((f"{pid.replace('-', '_')}_NoTargetsConfigured", "vector(0)",
                      f"No metrics target configured for {report['project_name']}."))
    lines = [
        "# Generated by Universal Auto-Monitoring Platform.",
        "groups:",
        f"  - name: project-{pid}",
        "    rules:",
    ]
    for alert, expr, summary in rules:
        lines.extend([
            f"      - alert: {alert}",
            f"        expr: {expr}",
            "        for: 2m",
            "        labels:",
            "          severity: warning",
            f"          project_id: {_yaml_quote(pid)}",
            "        annotations:",
            f"          summary: {_yaml_quote(summary)}",
            f"          description: {_yaml_quote('Check target reachability, endpoint path, and application status.')}",
        ])
    return "\n".join(lines) + "\n"


def _instrumentation_readme(report: dict) -> str:
    lines = [
        "# Application instrumentation guide", "",
        f"Detected languages: {', '.join(report['languages'])}",
        "Detected frameworks: " + ", ".join(report["frameworks"]), "",
        "## Unified telemetry contract", "",
        "Expose `/metrics` returning Prometheus text exposition. Target labels (`project_id`, `app`, `environment`) are added by Prometheus File-SD:",
        f"- `{HTTP_REQUESTS_COUNTER}` — Counter (`method`, `route`, `status_code`)",
        f"- `{HTTP_DURATION_HISTOGRAM}` — Histogram (`method`, `route`)",
        f"- `{HTTP_ERRORS_COUNTER}` — Counter (`method`, `route`, `status_code`)",
        "",
        "Never use user IDs, raw URLs, SQL text, or request IDs as labels.",
        "",
        "## Language adapter recommendations", "",
    ]
    for lang in report["languages"]:
        info = METRICS_GUIDES.get(lang)
        if info:
            lines.append(f"- **{lang}:** {info[0]} — {info[1]}")
    return "\n".join(lines) + "\n"


def _bundle_readme(report: dict, metrics_target: str | None, metrics_path: str, environment: str) -> str:
    return f"""# Monitoring bundle: {report['project_name']}

- Project ID: `{report['project_id']}`
- Environment: `{environment}`
- Languages: {', '.join(report['languages'])}
- Frameworks: {', '.join(report['frameworks'])}
- Confidence: `{report.get('confidence', 'UNKNOWN')}` ({report.get('confidence_score', '?')}/100)
- Metrics target: `{metrics_target or 'not configured'}`{metrics_path if metrics_target else ''}

## Revert

Run `python monitoring_cli.py project remove "{report['project_path']}"` to remove generated registrations and `.monitoring/` files cleanly.
"""


def _ensure_rule_glob(config_text: str, glob: str) -> tuple[str, bool]:
    if glob in config_text:
        return config_text, False
    lines = config_text.splitlines(keepends=True)
    index = next((i for i, line in enumerate(lines) if re.match(r"^rule_files\s*:\s*(?:#.*)?$", line.rstrip("\r\n"))), None)
    if index is None:
        raise ValueError("Could not find a top-level 'rule_files:' section in prometheus.yml.")
    end = index + 1
    direct_items = []
    while end < len(lines):
        stripped = lines[end].strip()
        if not stripped or stripped.startswith("#"):
            end += 1
            continue
        if re.match(r"^\s*-\s+", lines[end]):
            direct_items.append(lines[end])
            end += 1
            continue
        break
    indent = re.match(r"^(\s*)-", direct_items[-1]).group(1) if direct_items else "  "
    newline = "\r\n" if "\r\n" in config_text else "\n"
    lines.insert(end, f"{indent}- {glob}{newline}")
    return "".join(lines), True


def _verify_existing_file_sd(config_text: str, *, require_metrics: bool) -> None:
    normalized = config_text.replace("\\", "/")
    if require_metrics and ("file-sd-native" not in config_text or "targets/*.json" not in normalized):
        raise ValueError("prometheus.yml does not contain `file-sd-native` watching `targets/*.json`.")


def _safe_write(path: Path, content: str, overwrite: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and not overwrite:
        raise FileExistsError(f"Refusing to overwrite existing file: {path}. Use --overwrite to regenerate.")
    path.write_text(content, encoding="utf-8")


def _try_promtool(
    container: str,
    prometheus_dir: Optional[Path] = None,
    rule_files: Optional[list[Path]] = None,
) -> tuple[bool | None, str]:
    res = validate_prometheus_config(prometheus_dir or Path("."), container=container, rule_files=rule_files)
    return res["ok"], res["message"]


def _try_reload(url: str = "http://127.0.0.1:9090/-/reload") -> tuple[bool, str]:
    request = urllib.request.Request(url, data=b"", method="POST")
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            return 200 <= response.status < 300, f"Prometheus reload HTTP {response.status}"
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return False, f"Prometheus reload was not confirmed: {exc}"


def _rebuild_compose_project(project: Path, report: dict) -> tuple[bool, str]:
    compose_files = report.get("deployment", {}).get("compose_files") or []
    if not compose_files:
        return False, "No project docker-compose file found to rebuild."
    compose_path = project / compose_files[0]
    if not compose_path.is_file():
        return False, f"Compose file not found: {compose_path}"
    try:
        proc = subprocess.run(
            ["docker", "compose", "-f", str(compose_path), "up", "-d", "--build"],
            cwd=project,
            capture_output=True,
            text=True,
            timeout=300,
        )
    except Exception as exc:
        return False, f"App container rebuild failed: {exc}"
    if proc.returncode == 0:
        return True, f"Rebuilt and restarted app containers via {compose_files[0]}"
    err = (proc.stderr or proc.stdout or "").strip()
    return False, f"App container rebuild failed ({compose_files[0]}): {err}"


def _start_exporters(prometheus_dir: Path, project_id: str) -> tuple[bool, str]:
    files = exporter_files(prometheus_dir, project_id)
    env_file = files["compose"].with_name(f"{project_id}.env")
    cmd = ["docker", "compose", "-p", f"umb-{project_id}-exporters"]
    if env_file.is_file():
        cmd += ["--env-file", str(env_file)]
    cmd += ["-f", str(files["compose"]), "up", "-d"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"Could not start database exporters: {exc}"
    if proc.returncode != 0:
        return False, f"Starting database exporters failed: {(proc.stderr or proc.stdout).strip()[:300]}"
    return True, "Database exporters started."


def apply_project(
    *,
    report: dict,
    project: Path,
    prometheus_dir: Path,
    metrics_target: str | None,
    metrics_path: str,
    environment: str,
    prometheus_container: str,
    reload_prometheus: bool,
    overwrite: bool = False,
    verify_live: bool = False,
    allow_pending: bool = False,
    allow_port_reuse: bool = False,
    yes: bool = False,
    auto_inject: bool = False,
    rebuild_app: bool = False,
    generate_patch: bool = False,
    hide_unavailable_panels: bool = False,
    wait_scrape_sec: float = 0.0,
    db_exporters: bool = True,
    start_exporters: bool = False,
) -> dict:
    metrics_target = validate_target(metrics_target)
    metrics_path = validate_metrics_path(metrics_path)
    environment = validate_environment(environment)

    if not metrics_target:
        raise ValueError("Configure --metrics-target (or pass --auto when port is detected).")

    if report.get("confidence") == "LOW" and not (yes or report.get("override_file_used") or metrics_target):
        raise ValueError("Detection confidence is LOW. Review `project scan` or pass --yes.")

    config_file = prometheus_dir / "prometheus.yml"
    if not config_file.is_file():
        raise FileNotFoundError(f"prometheus.yml not found under {prometheus_dir}")
    config_text = config_file.read_text(encoding="utf-8")
    _verify_existing_file_sd(config_text, require_metrics=bool(metrics_target))

    pid = report["project_id"]
    if not allow_port_reuse and metrics_target:
        conflicts = find_port_conflicts(prometheus_dir, pid, [metrics_target])
        if conflicts:
            first = conflicts[0]
            raise ValueError(
                f"Port conflict detected for '{first['candidate']}' (port {first['port']} already registered to "
                f"'{first['owner']}' in {first['source']}). Choose a unique port or pass --allow-port-reuse."
            )

    pre_warnings: list[str] = []
    pre_messages: list[str] = []
    injected_ok = False
    rebuilt_ok = False
    if auto_inject:
        legacy_info = legacy_detect_project(project)
        injected_ok = inject_code(legacy_info, force_upgrade=overwrite)
        if not injected_ok:
            pre_warnings.append("Automatic source injection is not supported for this framework; generated reference templates instead.")
        elif rebuild_app:
            rebuilt_ok, rebuild_msg = _rebuild_compose_project(project, report)
            if rebuilt_ok:
                pre_messages.append(rebuild_msg)
            else:
                pre_warnings.append(rebuild_msg)

    stack_info = legacy_detect_project(project)
    # Until the app is scraped live, assume the contract the injector will produce (Micrometer for Spring, ...).
    detected_contract = expected_contract(stack_info.get("language", ""), report.get("frameworks", []))
    monitoring_status = "UNVERIFIED"
    if verify_live and metrics_target:
        m_probe = verify_metrics_endpoint(metrics_target, metrics_path)
        if rebuilt_ok and (not m_probe.get("reachable") or not m_probe.get("valid")):
            deadline = time.time() + 10.0
            while time.time() < deadline:
                time.sleep(1.0)
                m_probe = verify_metrics_endpoint(metrics_target, metrics_path)
                if m_probe.get("reachable") and m_probe.get("valid"):
                    break
        if not m_probe.get("reachable") or not m_probe.get("valid"):
            msg = f"Metrics endpoint {m_probe.get('url')} failed verification: {m_probe.get('error')}"
            if injected_ok and not rebuild_app and report.get("deployment", {}).get("docker_compose"):
                msg += " (Containerized app detected: rebuild your app with 'docker compose up -d --build' or pass '--rebuild-app' so the container picks up the injected /metrics code.)"
            if not allow_pending:
                raise RuntimeError(f"{msg}. Pass --allow-pending to register while awaiting instrumentation.")
            pre_warnings.append(msg)
            monitoring_status = "PENDING"
        else:
            detected_contract = m_probe.get("contract") or detected_contract
            monitoring_status = "AVAILABLE" if detected_contract != "none" else "WAITING_FOR_INSTRUMENTATION"
    elif allow_pending:
        monitoring_status = "PENDING"

    bundle_dir = project / ".monitoring"
    central_targets = prometheus_dir / "targets" / f"{pid}.json"
    central_rules = prometheus_dir / "projects" / "rules" / f"{pid}.yml"
    bundle_target = bundle_dir / "prometheus" / "target.json"
    bundle_rules = bundle_dir / "prometheus" / "rules.yml"
    dashboard_file = bundle_dir / "grafana" / f"{pid}.dashboard.json"
    grafana_provisioning_dir = prometheus_dir.parent / "grafana" / "provisioning" / "dashboards"
    provisioned_dashboard_file = (grafana_provisioning_dir / f"{pid}-umb.dashboard.json") if grafana_provisioning_dir.is_dir() else None
    manifest_file = bundle_dir / "manifest.json"
    readiness_file = bundle_dir / "readiness.json"
    readme_file = bundle_dir / "README.md"

    template_files = [bundle_dir / "instrumentation" / "templates" / name for name in instrumentation_assets(report["languages"], report.get("frameworks", []))]
    managed_paths = [
        bundle_target, bundle_rules, dashboard_file, manifest_file, readiness_file,
        readme_file, bundle_dir / "instrumentation" / "README.md",
        central_targets, central_rules,
        *template_files,
    ]
    if provisioned_dashboard_file is not None:
        managed_paths.append(provisioned_dashboard_file)

    exporter_plan = plan_exporters(report, project) if db_exporters else {"exporters": [], "notes": []}
    exporter_paths = list(exporter_files(prometheus_dir, pid).values()) if exporter_plan["exporters"] else []
    requirements_dir = bundle_dir / "requirements"
    requirement_paths = [requirements_dir / "MONITORING-REQUIREMENTS.md", requirements_dir / "monitoring-requirements.json", requirements_dir / "requirements-monitoring.txt"]
    managed_paths.extend(exporter_paths)
    managed_paths.extend(requirement_paths)

    existing = [p for p in managed_paths if p.exists()]
    if existing and not overwrite:
        raise FileExistsError("Generated files already exist. Use --overwrite to regenerate.")

    if provisioned_dashboard_file is not None and provisioned_dashboard_file.is_file():
        try:
            existing_dashboard = json.loads(provisioned_dashboard_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"Existing Grafana dashboard is invalid JSON: {provisioned_dashboard_file}") from exc
        if "universal-monitoring-builder" not in existing_dashboard.get("tags", []) or existing_dashboard.get("uid") != f"umb-{pid[:36]}":
            raise FileExistsError(f"Grafana dashboard not owned by this project bundle: {provisioned_dashboard_file}")

    updated_config, config_changed = _ensure_rule_glob(config_text, "projects/rules/*.yml")
    _verify_existing_file_sd(updated_config, require_metrics=bool(metrics_target))

    readiness = build_readiness_report(
        project_id=pid,
        metrics_target=metrics_target,
        metrics_path=metrics_path,
        dashboard_uid=f"umb-{pid[:36]}",
        check_live=verify_live,
    )

    target_data = _target_data(report, environment, metrics_target, metrics_path)
    rules_text = _rules_yaml(report, True, contract=detected_contract)
    dashboard = build_project_dashboard(
        report,
        environment=environment,
        metrics_target=metrics_target,
        detected_contract=detected_contract,
        readiness=readiness,
        hide_unavailable_panels=hide_unavailable_panels,
        db_specs=db_dashboard_specs(report) if exporter_plan["exporters"] else None,
    )
    manifest = {
        "generator": "Universal Monitoring Builder",
        "generator_version": "4.2.0",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "project": report,
        "monitoring": {
            "environment": environment,
            "metrics_target": metrics_target,
            "metrics_path": metrics_path,
            "detected_contract": detected_contract,
            "monitoring_status": readiness["overall_status"] if verify_live else monitoring_status,
            "prometheus_file_sd_job": "file-sd-native",
            "grafana_provisioned_dashboard": str(provisioned_dashboard_file) if provisioned_dashboard_file else None,
            "dashboard_uid": f"umb-{pid[:36]}",
        },
        "safety": {"application_source_modified": bool(auto_inject), "env_files_read": False, "secrets_written": False},
    }

    snapshots: dict[Path, bytes | None] = {p: (p.read_bytes() if p.is_file() else None) for p in managed_paths}
    backup: Path | None = None
    try:
        _json_write(bundle_target, target_data)
        _json_write(central_targets, target_data)
        _safe_write(bundle_rules, rules_text, overwrite)
        _safe_write(central_rules, rules_text, overwrite)
        _json_write(dashboard_file, dashboard)
        if provisioned_dashboard_file is not None:
            _json_write(provisioned_dashboard_file, dashboard)
        _json_write(manifest_file, manifest)
        _json_write(readiness_file, readiness)
        _safe_write(readme_file, _bundle_readme(report, metrics_target, metrics_path, environment), overwrite)
        _safe_write(bundle_dir / "instrumentation" / "README.md", _instrumentation_readme(report), overwrite)
        for language_filename, language_content in instrumentation_assets(report["languages"], report.get("frameworks", [])).items():
            _safe_write(bundle_dir / "instrumentation" / "templates" / language_filename, language_content, overwrite)

        requirements = build_requirements(
            report, legacy_info=stack_info, project=project,
            metrics_target=metrics_target, metrics_path=metrics_path,
        )
        write_requirements_bundle(project, requirements)
        if exporter_plan["exporters"]:
            write_exporter_files(prometheus_dir, report, exporter_plan, environment)

        if generate_patch:
            legacy_info = legacy_detect_project(project)
            generate_instrumentation_patch(legacy_info, bundle_dir / "instrumentation" / "patches")

        if config_changed:
            backup = config_file.with_name(f"prometheus.yml.umb.{datetime.now().strftime('%Y%m%d-%H%M%S')}.bak")
            shutil.copy2(config_file, backup)
            config_file.write_text(updated_config, encoding="utf-8")

        ok, output = _try_promtool(prometheus_container, prometheus_dir=prometheus_dir, rule_files=[central_rules])
        warnings = list(pre_warnings)
        messages = [
            *pre_messages,
            f"Wrote project bundle: {bundle_dir}",
            f"Provisioned Grafana dashboard: {provisioned_dashboard_file}" if provisioned_dashboard_file else f"Generated Grafana dashboard: {dashboard_file}",
            f"Registered Prometheus File-SD target: {central_targets}",
            f"Registered Prometheus alert rules: {central_rules}",
            f"Generated {len(template_files)} instrumentation template(s)",
            f"Wrote monitoring requirements: {requirements_dir / 'MONITORING-REQUIREMENTS.md'}",
        ]
        if exporter_plan["exporters"]:
            ef = exporter_files(prometheus_dir, pid)
            messages.append(
                "Database exporters generated for: " + ", ".join(e["label"] for e in exporter_plan["exporters"])
                + f". Fill {ef['env_example'].with_suffix('')} (copy of the .env.example) then start them: "
                + f"docker compose -p umb-{pid}-exporters --env-file prometheus/exporters/{pid}.env -f prometheus/exporters/{pid}.compose.yml up -d"
            )
            if start_exporters:
                started, start_msg = _start_exporters(prometheus_dir, pid)
                (messages if started else warnings).append(start_msg)
        for note in exporter_plan["notes"]:
            warnings.append(note)
        if ok is True:
            messages.append(f"promtool validation passed: {output}")
        elif ok is False:
            raise RuntimeError(f"Prometheus validation failed; rolled back. Output: {output}")
        else:
            warnings.append(f"Promtool validation skipped: {output}")

        if reload_prometheus:
            if ok is False:
                warnings.append("Prometheus reload skipped because promtool validation failed.")
            else:
                reloaded, reload_message = _try_reload()
                if reloaded:
                    messages.append(reload_message)
                    if verify_live:
                        effective_wait = wait_scrape_sec if wait_scrape_sec > 0 else (18.0 if rebuilt_ok else 0.0)
                        if effective_wait > 0:
                            wait_for_prometheus_scrape(pid, timeout_sec=effective_wait)
                        readiness = build_readiness_report(
                            project_id=pid,
                            metrics_target=metrics_target,
                            metrics_path=metrics_path,
                            dashboard_uid=f"umb-{pid[:36]}",
                            check_live=True,
                            wait_grafana_sec=6.0,
                        )
                        _json_write(readiness_file, readiness)
                else:
                    warnings.append(reload_message)

        upsert_project_record(
            prometheus_dir,
            project_id=pid,
            project_name=report["project_name"],
            project_path=report["project_path"],
            languages=report["languages"],
            frameworks=report["frameworks"],
            databases=report["databases"],
            deployment_type="docker-compose" if report.get("deployment", {}).get("docker_compose") else "host-process",
            metrics_target=metrics_target,
            metrics_path=metrics_path,
            health_url=None,
            db_exporter_targets={e["engine"]: e["target"] for e in exporter_plan["exporters"]},
            monitoring_status=readiness["overall_status"] if verify_live else monitoring_status,
            dashboard_uid=f"umb-{pid[:36]}",
            registration_owner="project-builder",
            readiness_summary={k: v["state"] for k, v in readiness.get("panels", {}).items()},
        )
        return {
            "bundle_dir": str(bundle_dir),
            "messages": messages,
            "warnings": warnings,
            "readiness": readiness,
            "dashboard_uid": f"umb-{pid[:36]}",
        }
    except Exception:
        for path, previous in snapshots.items():
            try:
                if previous is None:
                    if path.exists():
                        path.unlink()
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(previous)
            except OSError:
                pass
        if backup and backup.exists():
            shutil.copy2(backup, config_file)
        raise


def remove_project(*, project: Path, project_id: str, prometheus_dir: Path) -> list[str]:
    bundle_dir = project / ".monitoring"
    manifest_file = bundle_dir / "manifest.json"
    if not manifest_file.is_file():
        raise FileNotFoundError(f"No generated monitoring manifest found at {manifest_file}")
    try:
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Cannot read monitoring manifest safely: {exc}") from exc
    if manifest.get("generator") != "Universal Monitoring Builder" or manifest.get("project", {}).get("project_id") != project_id:
        raise ValueError("Manifest identity does not match this project. Refusing removal.")

    candidates = [
        prometheus_dir / "targets" / f"{project_id}.json",
        prometheus_dir / "projects" / "rules" / f"{project_id}.yml",
    ]
    provisioned_dashboard = manifest.get("monitoring", {}).get("grafana_provisioned_dashboard")
    expected_dashboard = prometheus_dir.parent / "grafana" / "provisioning" / "dashboards" / f"{project_id}-umb.dashboard.json"
    if provisioned_dashboard:
        if Path(provisioned_dashboard).resolve() != expected_dashboard.resolve():
            raise ValueError("Grafana dashboard path mismatch. Refusing removal.")
        if expected_dashboard.is_file():
            dashboard_data = json.loads(expected_dashboard.read_text(encoding="utf-8"))
            if "universal-monitoring-builder" not in dashboard_data.get("tags", []) or dashboard_data.get("uid") != f"umb-{project_id[:36]}":
                raise ValueError("Provisioned Grafana dashboard ownership mismatch.")
            candidates.append(expected_dashboard)

    messages = []
    generated_templates = instrumentation_assets(manifest.get("project", {}).get("languages", []), manifest.get("project", {}).get("frameworks", []))
    bundle_files = [
        bundle_dir / "prometheus" / "target.json",
        bundle_dir / "prometheus" / "rules.yml",
        bundle_dir / "grafana" / f"{project_id}.dashboard.json",
        bundle_dir / "instrumentation" / "README.md",
        bundle_dir / "readiness.json",
        bundle_dir / "README.md",
        manifest_file,
        *(bundle_dir / "instrumentation" / "templates" / name for name in generated_templates),
    ]
    for path in candidates:
        if path.is_file():
            content = path.read_text(encoding="utf-8", errors="ignore")
            if "universal monitoring builder" not in content.lower() and "universal-monitoring-builder" not in content.lower() and "universal auto-monitoring platform" not in content.lower():
                raise ValueError(f"File missing ownership marker; refusing to delete: {path}")
    candidates_db = [exporter_files(prometheus_dir, project_id)["targets"]]
    for path in candidates_db:
        if path.is_file():
            content = path.read_text(encoding="utf-8", errors="ignore").lower()
            if "universal-monitoring-builder" not in content:
                raise ValueError(f"File missing ownership marker; refusing to delete: {path}")
    for removed in remove_exporter_files(prometheus_dir, project_id):
        messages.append(f"Removed {removed}")
    bundle_files += [
        bundle_dir / "requirements" / "MONITORING-REQUIREMENTS.md",
        bundle_dir / "requirements" / "monitoring-requirements.json",
        bundle_dir / "requirements" / "requirements-monitoring.txt",
    ]
    for path in candidates + bundle_files:
        if path.is_file():
            path.unlink()
            messages.append(f"Removed {path}")

    remove_project_record(prometheus_dir, project_id)

    for directory in sorted((p for p in bundle_dir.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
        try:
            directory.rmdir()
        except OSError:
            pass
    try:
        bundle_dir.rmdir()
        messages.append(f"Removed empty project bundle directory {bundle_dir}")
    except OSError:
        messages.append(f"Preserved other files still present under {bundle_dir}")
    return messages
