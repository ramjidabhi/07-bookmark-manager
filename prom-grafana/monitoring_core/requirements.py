"""Stage 1: scan a project and write the Prometheus/Grafana requirements for it.

Produces three files under `<project>/.monitoring/requirements/`:
  * MONITORING-REQUIREMENTS.md        human readable checklist
  * monitoring-requirements.json      machine readable (used by `project check`)
  * requirements-monitoring.txt       optional Python packages (only when the project is Python)
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from .db_exporters import plan_exporters

PLATFORM_REQUIREMENTS = [
    {"name": "Docker Engine + Compose v2", "check": "docker compose version", "why": "runs Prometheus, Grafana and database exporters"},
    {"name": "Python 3.9+", "check": "python --version", "why": "runs monitoring_cli.py"},
    {"name": "PyYAML", "check": "pip install -r requirements.txt", "why": "reads/writes compose + Prometheus YAML"},
    {"name": "Free host ports 9090 (Prometheus) and 3000 (Grafana)", "check": "docker compose ps", "why": "the stack binds both to 127.0.0.1"},
    {"name": "GRAFANA_ADMIN_PASSWORD in .env", "check": "copy .env.example to .env", "why": "otherwise the default placeholder password is used"},
]


def expected_contract(language: str, frameworks: List[str]) -> str:
    """Which HTTP metric contract a freshly instrumented project will expose (used when the app is not running yet)."""
    fw = " ".join(frameworks).lower()
    lang = (language or "").lower()
    if lang in {"java", "kotlin"} and "spring" in fw:
        return "micrometer"
    if lang in {"c#", "csharp"}:
        return "prometheus_net"
    return "umb"


def default_metrics_path(language: str, frameworks: List[str]) -> str:
    fw = " ".join(frameworks).lower()
    if (language or "").lower() in {"java", "kotlin"} and "spring" in fw:
        return "/actuator/prometheus"
    return "/metrics"


def injection_support(language: str, frameworks: List[str], entry_hint: str = "") -> Dict[str, str]:
    """Is automatic `--inject` available for this primary stack? Mirrors injector.inject_code routing."""
    lang = (language or "").lower()
    fw = " ".join(frameworks).lower()
    if lang == "go":
        return {"mode": "automatic", "how": "dependency-free umb_monitoring*.go files; wraps http.ListenAndServe / http.Server handler, or adds a Gin middleware. Other routers (Echo, Fiber): manual."}
    if lang == "python" and "django" in fw:
        return {"mode": "automatic", "how": "creates monitoring.py and prepends monitoring.UmbMetricsMiddleware to MIDDLEWARE (serves /metrics itself)."}
    if lang == "python" and ("flask" in fw or "fastapi" in fw or "starlette" in fw):
        return {"mode": "automatic", "how": "creates monitoring.py and calls init_monitoring(app) after the app is created."}
    if lang in {"javascript", "node.js", "node", "typescript"} and "express" in fw:
        return {"mode": "automatic", "how": "creates monitoring.js (CommonJS) / monitoring.cjs (ES modules) / monitoring.ts (CommonJS TypeScript) and registers middleware + /metrics. TypeScript with ES-module output: manual."}
    if lang in {"java", "kotlin"} and "spring" in fw:
        return {"mode": "automatic", "how": "adds spring-boot-starter-actuator + micrometer-registry-prometheus (pom.xml / Gradle) and exposes /actuator/prometheus."}
    if lang in {"c#", "csharp"}:
        return {"mode": "automatic", "how": "adds prometheus-net.AspNetCore and app.UseHttpMetrics(); app.MapMetrics() (top-level Program.cs only)."}
    return {"mode": "manual", "how": "no automatic injector for this stack: copy the generated template from .monitoring/instrumentation/templates/ and expose /metrics."}


def _app_packages(language: str, frameworks: List[str], injected_stack: bool) -> List[Dict[str, Any]]:
    lang = (language or "").lower()
    fw = " ".join(frameworks).lower()
    pk: List[Dict[str, Any]] = []
    if lang == "python":
        pk.append({"ecosystem": "pip", "package": "prometheus-client", "install": "pip install prometheus-client", "required": False,
                   "reason": "official client; generated monitoring.py works without it (built-in fallback)"})
    elif lang in {"javascript", "node.js", "node", "typescript"}:
        pk.append({"ecosystem": "npm", "package": "prom-client", "install": "npm install prom-client", "required": False,
                   "reason": "official client; generated module works without it (built-in fallback)"})
    elif lang == "go":
        pk.append({"ecosystem": "go", "package": "(none)", "install": "nothing to install", "required": False,
                   "reason": "generated code uses only the Go standard library"})
    elif lang in {"java", "kotlin"}:
        pk += [
            {"ecosystem": "maven/gradle", "package": "org.springframework.boot:spring-boot-starter-actuator", "install": "added to pom.xml / build.gradle by --inject", "required": True, "reason": "exposes /actuator endpoints"},
            {"ecosystem": "maven/gradle", "package": "io.micrometer:micrometer-registry-prometheus", "install": "added to pom.xml / build.gradle by --inject", "required": True, "reason": "renders Prometheus format"},
        ]
    elif lang in {"c#", "csharp"}:
        pk.append({"ecosystem": "nuget", "package": "prometheus-net.AspNetCore", "install": "dotnet add package prometheus-net.AspNetCore", "required": True, "reason": "HTTP metrics + /metrics endpoint"})
    elif lang == "php":
        pk.append({"ecosystem": "composer", "package": "promphp/prometheus_client_php", "install": "composer require promphp/prometheus_client_php", "required": True, "reason": "manual integration (see template)"})
    elif lang == "ruby":
        pk.append({"ecosystem": "gem", "package": "prometheus-client", "install": "bundle add prometheus-client", "required": True, "reason": "manual integration (see template)"})
    elif lang == "rust":
        pk.append({"ecosystem": "cargo", "package": "prometheus", "install": "cargo add prometheus", "required": True, "reason": "manual integration (see template)"})
    return pk


def build_requirements(
    report: Dict[str, Any],
    *,
    legacy_info: Optional[Dict[str, Any]] = None,
    project: Optional[Path] = None,
    metrics_target: Optional[str] = None,
    metrics_path: Optional[str] = None,
) -> Dict[str, Any]:
    legacy_info = legacy_info or {}
    language = legacy_info.get("language") or (report.get("languages") or ["unknown"])[0]
    frameworks = report.get("frameworks", [])
    support = injection_support(language, frameworks)
    plan = plan_exporters(report, project or Path(report.get("project_path", ".")))
    path = metrics_path or default_metrics_path(language, frameworks)
    ports = report.get("port_hints") or []
    return {
        "project_id": report["project_id"],
        "project_name": report["project_name"],
        "primary_language": language,
        "languages": report.get("languages", []),
        "frameworks": frameworks,
        "databases": report.get("databases", []),
        "listen_port_hints": ports,
        "framework_default_port": report.get("framework_default_port"),
        "metrics": {
            "target": metrics_target,
            "path": path,
            "expected_contract": expected_contract(language, frameworks),
        },
        "platform_requirements": PLATFORM_REQUIREMENTS,
        "application_instrumentation": {
            "injection": support,
            "packages": _app_packages(language, frameworks, support["mode"] == "automatic"),
            "multi_service_note": (
                "Several languages were detected. One project registers ONE scrape target: run "
                "`monitoring_cli.py project apply <subfolder> --auto --inject` for every service folder."
                if len(report.get("languages", [])) > 1 else None
            ),
        },
        "database_monitoring": {
            "exporters": [
                {k: ex[k] for k in ("engine", "label", "image", "container_name", "target", "db_port", "up_metric")}
                for ex in plan["exporters"]
            ],
            "notes": plan["notes"],
            "env_file": f"prometheus/exporters/{report['project_id']}.env" if plan["exporters"] else None,
        },
        "prometheus": {
            "file_sd_target_file": f"prometheus/targets/{report['project_id']}.json",
            "rules_file": f"prometheus/projects/rules/{report['project_id']}.yml",
            "scrape_job": "file-sd-native",
        },
        "grafana": {
            "datasource": {"uid": "prometheus", "url": "http://prometheus:9090", "provisioned_by": "grafana/provisioning/datasources/datasource.yml"},
            "dashboard_uid": f"umb-{report['project_id'][:36]}",
            "dashboard_file": f"grafana/provisioning/dashboards/{report['project_id']}-umb.dashboard.json",
        },
    }


def render_markdown(req: Dict[str, Any]) -> str:
    L: List[str] = [f"# Monitoring requirements: {req['project_name']}", ""]
    L += [
        f"- Language(s): {', '.join(req['languages']) or 'unknown'}  (primary: {req['primary_language']})",
        f"- Framework(s): {', '.join(req['frameworks'])}",
        f"- Database(s): {', '.join(req['databases'])}",
        f"- Listen port hints: {', '.join(map(str, req['listen_port_hints'])) or 'none found'}",
        f"- Scrape path: `{req['metrics']['path']}`  ·  expected metric contract: `{req['metrics']['expected_contract']}`",
        "", "## 1. Platform (once per machine)", "",
    ]
    for item in req["platform_requirements"]:
        L.append(f"- [ ] **{item['name']}**: {item['why']} (`{item['check']}`)")
    inj = req["application_instrumentation"]
    L += ["", "## 2. Application instrumentation", "",
          f"Automatic injection: **{inj['injection']['mode'].upper()}**: {inj['injection']['how']}", ""]
    if inj.get("multi_service_note"):
        L += [f"> {inj['multi_service_note']}", ""]
    L += ["| Ecosystem | Package | Required | Install | Why |", "|---|---|---|---|---|"]
    for p in inj["packages"]:
        L.append(f"| {p['ecosystem']} | `{p['package']}` | {'yes' if p['required'] else 'optional'} | `{p['install']}` | {p['reason']} |")
    L += ["", "After injection, **rebuild/restart the application** (`docker compose up -d --build` for containers).", "",
          "## 3. Databases", ""]
    dbm = req["database_monitoring"]
    if dbm["exporters"]:
        L += ["| Engine | Exporter image | Target | Up metric |", "|---|---|---|---|"]
        for ex in dbm["exporters"]:
            L.append(f"| {ex['label']} | `{ex['image']}` | `{ex['target']}` | `{ex['up_metric']}` |")
        L += ["", f"Fill in connection details: copy `{dbm['env_file']}.example` to `{dbm['env_file']}`, then run the "
                  "`docker compose ... up -d` command printed at the top of the generated exporter compose file."]
    else:
        L.append("No database exporter is bundled for the detected engine(s).")
    for note in dbm["notes"]:
        L.append(f"- {note}")
    L += ["", "## 4. Prometheus and Grafana (generated automatically by `project apply`)", "",
          f"- File-SD target: `{req['prometheus']['file_sd_target_file']}` (job `{req['prometheus']['scrape_job']}`)",
          f"- Alert rules: `{req['prometheus']['rules_file']}`",
          f"- Grafana datasource: uid `{req['grafana']['datasource']['uid']}` -> `{req['grafana']['datasource']['url']}` "
          f"(provisioned by `{req['grafana']['datasource']['provisioned_by']}`)",
          f"- Dashboard: uid `{req['grafana']['dashboard_uid']}` ({req['grafana']['dashboard_file']})",
          "", "## 5. Verify", "",
          f"`python monitoring_cli.py project check \"<project path>\" --traffic 20`", ""]
    return "\n".join(L)


def render_python_requirements(req: Dict[str, Any]) -> Optional[str]:
    pkgs = [p for p in req["application_instrumentation"]["packages"] if p["ecosystem"] == "pip"]
    if not pkgs:
        return None
    lines = ["# Optional monitoring packages (generated). The built-in fallback works without them.", ""]
    lines += [p["package"] for p in pkgs]
    return "\n".join(lines) + "\n"


def write_requirements_bundle(project: Path, req: Dict[str, Any]) -> List[Path]:
    out_dir = project / ".monitoring" / "requirements"
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    md = out_dir / "MONITORING-REQUIREMENTS.md"
    md.write_text(render_markdown(req), encoding="utf-8")
    written.append(md)
    js = out_dir / "monitoring-requirements.json"
    js.write_text(json.dumps(req, indent=2) + "\n", encoding="utf-8")
    written.append(js)
    txt = render_python_requirements(req)
    if txt:
        pt = out_dir / "requirements-monitoring.txt"
        pt.write_text(txt, encoding="utf-8")
        written.append(pt)
    return written


def platform_prerequisite_status() -> List[Dict[str, Any]]:
    """Live check of the platform prerequisites on THIS machine."""
    try:
        import yaml  # noqa: F401
        yaml_ok = True
    except ImportError:
        yaml_ok = False
    return [
        {"name": "Python >= 3.9", "ok": sys.version_info >= (3, 9), "detail": sys.version.split()[0]},
        {"name": "PyYAML", "ok": yaml_ok, "detail": "installed" if yaml_ok else "missing: pip install -r requirements.txt"},
        {"name": "Docker CLI", "ok": shutil.which("docker") is not None, "detail": shutil.which("docker") or "not on PATH"},
    ]
