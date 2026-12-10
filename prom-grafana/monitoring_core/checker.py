"""Stage 3: end-to-end check that metrics flow app -> Prometheus -> Grafana dashboard.

`run_check()` never modifies anything except (optionally) sending a few harmless GET requests to the
application when `traffic > 0`. Every check returns a status of pass / warn / fail / skip with a
concrete fix hint, so a failure always tells the user what to do next.

Live mode (Prometheus + Grafana reachable) executes the real PromQL of every dashboard panel against
Prometheus and sends one panel query through Grafana's own datasource proxy (/api/ds/query), which
proves the Grafana -> Prometheus connection, not just that both containers are up.
Offline mode (stack not running) still validates the files and compares the dashboard's metric names
with the application's live /metrics output.
"""
from __future__ import annotations

import base64
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from .verifier import (
    get_prometheus_targets_for_project,
    query_prometheus_samples,
    to_host_reachable_url,
    verify_metrics_endpoint,
)

PASS, WARN, FAIL, SKIP = "pass", "warn", "fail", "skip"

_PROMQL_KEYWORDS = {
    "by", "without", "on", "ignoring", "group_left", "group_right", "bool", "offset", "and", "or", "unless",
    "inf", "nan", "start", "end",
}
_VAR_SUBSTITUTIONS = {
    "$__rate_interval": "5m", "${__rate_interval}": "5m", "$__interval": "1m", "${__interval}": "1m",
    "$__range": "1h", "${__range}": "1h", "$__interval_ms": "60000",
}


def _check(name: str, status: str, detail: str, fix: str = "") -> Dict[str, str]:
    return {"name": name, "status": status, "detail": detail, "fix": fix}


# --------------------------------------------------------------------------- HTTP helpers

def _http(url: str, *, method: str = "GET", body: Optional[dict] = None, auth: Optional[Tuple[str, str]] = None,
          timeout: float = 4.0) -> Tuple[Optional[int], Any, str]:
    """Return (status, parsed_json_or_text, error). Never raises."""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"User-Agent": "UniversalMonitoringCheck/4.2"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if auth:
        token = base64.b64encode(f"{auth[0]}:{auth[1]}".encode("utf-8")).decode("ascii")
        headers["Authorization"] = f"Basic {token}"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(2 * 1024 * 1024).decode("utf-8", errors="replace")
            status = resp.status
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read(65536).decode("utf-8", errors="replace")
        except Exception:
            raw = ""
        return exc.code, _maybe_json(raw), f"HTTP {exc.code}"
    except Exception as exc:  # connection refused, timeout, DNS ...
        return None, None, str(exc)
    return status, _maybe_json(raw), ""


def _maybe_json(raw: str) -> Any:
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def load_grafana_credentials(platform_root: Path) -> Optional[Tuple[str, str]]:
    """GRAFANA_ADMIN_USER / GRAFANA_ADMIN_PASSWORD from the environment, else the platform `.env`. Never printed."""
    user = os.environ.get("GRAFANA_ADMIN_USER")
    password = os.environ.get("GRAFANA_ADMIN_PASSWORD")
    env_file = platform_root / ".env"
    if env_file.is_file() and not (user and password):
        try:
            for line in env_file.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                value = value.strip().strip('"').strip("'")
                if key.strip() == "GRAFANA_ADMIN_USER" and not user:
                    user = value
                elif key.strip() == "GRAFANA_ADMIN_PASSWORD" and not password:
                    password = value
        except OSError:
            pass
    if user and password:
        return user, password
    return None


# --------------------------------------------------------------------------- PromQL helpers

def iter_panels(dashboard: Dict[str, Any]) -> Iterator[Dict[str, Any]]:
    for panel in dashboard.get("panels", []) or []:
        yield panel
        if panel.get("panels"):
            yield from iter_panels({"panels": panel["panels"]})


def panel_exprs(dashboard: Dict[str, Any]) -> List[Dict[str, str]]:
    out = []
    for panel in iter_panels(dashboard):
        for target in panel.get("targets", []) or []:
            expr = target.get("expr")
            if expr:
                out.append({"panel": panel.get("title", f"panel-{panel.get('id')}"), "expr": expr,
                            "datasource_uid": ((target.get("datasource") or panel.get("datasource") or {}) or {}).get("uid", "")})
    return out


def substitute_variables(expr: str, project_id: str, environment: str = ".*") -> str:
    out = expr
    for var, value in _VAR_SUBSTITUTIONS.items():
        out = out.replace(var, value)
    for name, value in (("project", project_id), ("environment", environment)):
        out = out.replace("${%s}" % name, value).replace("$%s" % name, value)
    return out


def balanced_promql(expr: str) -> Optional[str]:
    """Return an error string when brackets/quotes are unbalanced (cheap guard against broken generated PromQL)."""
    stack: List[str] = []
    pairs = {")": "(", "]": "[", "}": "{"}
    quote: Optional[str] = None
    escaped = False
    for ch in expr:
        if quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            continue
        if ch in "\"'`":
            quote = ch
        elif ch in "([{":
            stack.append(ch)
        elif ch in ")]}":
            if not stack or stack.pop() != pairs[ch]:
                return f"unbalanced '{ch}'"
    if quote:
        return "unterminated string"
    if stack:
        return f"unclosed '{stack[-1]}'"
    return None


def metric_names_in_expr(expr: str) -> List[str]:
    """Metric names referenced by a PromQL expression (heuristic, good enough for generated dashboards)."""
    text = re.sub(r'"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'|`[^`]*`', '""', expr)
    text = re.sub(r"\{[^{}]*\}", "", text)
    text = re.sub(r"\[[^\]]*\]", "", text)
    text = re.sub(r"\b(?:by|without|on|ignoring|group_left|group_right)\s*\([^)]*\)", " ", text)
    names = []
    for match in re.finditer(r"(?<![\w:.$])([a-zA-Z_:][a-zA-Z0-9_:]*)(?!\s*\()(?![\w:])", text):
        token = match.group(1)
        if token.lower() in _PROMQL_KEYWORDS:
            continue
        if token not in names:
            names.append(token)
    return names


def _family_names(metric_names: List[str]) -> set:
    fams = set(metric_names)
    for name in metric_names:
        for suffix in ("_bucket", "_sum", "_count", "_total", "_created"):
            if name.endswith(suffix):
                fams.add(name[: -len(suffix)])
    return fams


# --------------------------------------------------------------------------- main entry

def _find_dashboard_file(project: Path, prometheus_dir: Path, pid: str) -> Optional[Path]:
    candidates = [
        prometheus_dir.parent / "grafana" / "provisioning" / "dashboards" / f"{pid}-umb.dashboard.json",
        project / ".monitoring" / "grafana" / f"{pid}.dashboard.json",
    ]
    return next((c for c in candidates if c.is_file()), None)


def _send_traffic(metrics_target: str, count: int) -> Tuple[int, int]:
    """Harmless GET requests so request/latency series exist. Returns (sent, ok)."""
    sent = ok = 0
    paths = ["/", "/health", "/healthz", "/api/health"]
    base = to_host_reachable_url(metrics_target, "")
    for i in range(max(0, count)):
        url = base.rstrip("/") + paths[i % len(paths)]
        sent += 1
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "UniversalMonitoringCheck/4.2"})
            with urllib.request.urlopen(req, timeout=3.0):
                pass
            ok += 1
        except urllib.error.HTTPError:
            ok += 1  # a 404 still increments the HTTP counters, which is all we want
        except Exception:
            pass
    return sent, ok


def run_check(
    *,
    project: Path,
    report: Dict[str, Any],
    prometheus_dir: Path,
    prometheus_url: str = "http://127.0.0.1:9090",
    grafana_url: str = "http://127.0.0.1:3000",
    metrics_target: Optional[str] = None,
    metrics_path: Optional[str] = None,
    traffic: int = 0,
    wait_sec: float = 25.0,
    platform_root: Optional[Path] = None,
) -> Dict[str, Any]:
    pid = report["project_id"]
    platform_root = platform_root or prometheus_dir.parent
    checks: List[Dict[str, str]] = []
    panels_result: List[Dict[str, str]] = []

    manifest: Dict[str, Any] = {}
    manifest_file = project / ".monitoring" / "manifest.json"
    if manifest_file.is_file():
        try:
            manifest = json.loads(manifest_file.read_text(encoding="utf-8")).get("monitoring", {}) or {}
        except (OSError, ValueError):
            manifest = {}
    metrics_target = metrics_target or manifest.get("metrics_target")
    metrics_path = metrics_path or manifest.get("metrics_path") or "/metrics"
    dashboard_uid = manifest.get("dashboard_uid") or f"umb-{pid[:36]}"
    environment = manifest.get("environment") or ".*"

    if not manifest:
        checks.append(_check("registered", FAIL, "No .monitoring/manifest.json: the project was never applied.",
                             f"python monitoring_cli.py project apply \"{project}\" --auto --inject --allow-pending --reload"))

    # ---- 1. platform --------------------------------------------------------------------------
    status, _, err = _http(f"{prometheus_url.rstrip('/')}/-/ready")
    prom_up = status == 200
    checks.append(_check("prometheus_ready", PASS if prom_up else FAIL,
                         "Prometheus /-/ready OK" if prom_up else f"Prometheus not reachable at {prometheus_url} ({err})",
                         "" if prom_up else "docker compose up -d   (from the prom-grafana folder)"))

    status, data, err = _http(f"{grafana_url.rstrip('/')}/api/health")
    graf_up = status == 200 and isinstance(data, dict) and data.get("database") == "ok"
    checks.append(_check("grafana_ready", PASS if graf_up else FAIL,
                         f"Grafana {data.get('version', '')} healthy" if graf_up else f"Grafana not healthy at {grafana_url} ({err or status})",
                         "" if graf_up else "docker compose up -d   then wait ~20s for Grafana to start"))

    creds = load_grafana_credentials(platform_root) if graf_up else None
    if graf_up and not creds:
        checks.append(_check("grafana_login", WARN, "No GRAFANA_ADMIN_PASSWORD in .env or environment, so datasource/dashboard API checks are skipped.",
                             "copy .env.example to .env"))

    live_dashboard: Optional[Dict[str, Any]] = None
    if graf_up and creds:
        status, data, err = _http(f"{grafana_url.rstrip('/')}/api/datasources/uid/prometheus/health", auth=creds)
        if status == 200 and isinstance(data, dict) and str(data.get("status", "")).upper() == "OK":
            checks.append(_check("grafana_datasource", PASS, f"Datasource 'prometheus' healthy: {data.get('message', 'OK')}"))
        elif status in (401, 403):
            checks.append(_check("grafana_datasource", WARN, "Grafana rejected the .env credentials (password changed after first start?).",
                                 "Set GRAFANA_ADMIN_PASSWORD in .env to the current admin password"))
        elif status == 404:
            checks.append(_check("grafana_datasource", FAIL, "Datasource with uid 'prometheus' does not exist in Grafana.",
                                 "Check grafana/provisioning/datasources/datasource.yml and restart: docker compose restart grafana"))
        else:
            msg = data.get("message") if isinstance(data, dict) else err
            checks.append(_check("grafana_datasource", FAIL, f"Datasource health failed: {msg or err}",
                                 "Prometheus must be reachable from the Grafana container as http://prometheus:9090 (same compose network)"))
        status, data, err = _http(f"{grafana_url.rstrip('/')}/api/dashboards/uid/{dashboard_uid}", auth=creds)
        if status == 200 and isinstance(data, dict) and data.get("dashboard"):
            live_dashboard = data["dashboard"]
            checks.append(_check("dashboard_loaded", PASS, f"Dashboard '{dashboard_uid}' is loaded in Grafana: {grafana_url}/d/{dashboard_uid}"))
        elif status == 404:
            checks.append(_check("dashboard_loaded", FAIL, f"Grafana has no dashboard with uid '{dashboard_uid}'.",
                                 "Re-run apply with --overwrite, then wait ~30s for Grafana to re-scan provisioning"))
        elif status not in (401, 403):
            checks.append(_check("dashboard_loaded", FAIL, f"Dashboard lookup failed ({err or status})."))

    # ---- 2. static validation of generated files -------------------------------------------------
    dash_file = _find_dashboard_file(project, prometheus_dir, pid)
    dashboard: Optional[Dict[str, Any]] = live_dashboard
    if dashboard is None and dash_file:
        try:
            dashboard = json.loads(dash_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            checks.append(_check("dashboard_file", FAIL, f"{dash_file} is not valid JSON: {exc}"))
    if dashboard is None and not any(c["name"] == "dashboard_file" for c in checks):
        checks.append(_check("dashboard_file", FAIL, "No generated dashboard found.", "python monitoring_cli.py project apply <project> --overwrite"))

    exprs: List[Dict[str, str]] = panel_exprs(dashboard) if dashboard else []
    if dashboard is not None:
        bad_ds = sorted({e["datasource_uid"] for e in exprs if e["datasource_uid"] != "prometheus"})
        bad_expr = [f"{e['panel']}: {balanced_promql(e['expr'])}" for e in exprs if balanced_promql(e["expr"])]
        var_bad = [v.get("name") for v in (dashboard.get("templating", {}) or {}).get("list", [])
                   if ((v.get("datasource") or {}).get("uid") not in (None, "prometheus")) and v.get("type") == "query"]
        problems = []
        if bad_ds:
            problems.append(f"panels use datasource uid(s) {bad_ds} but the provisioned datasource is 'prometheus'")
        if var_bad:
            problems.append(f"template variables with wrong datasource: {var_bad}")
        problems += bad_expr
        if not exprs:
            problems.append("dashboard has no PromQL targets")
        checks.append(_check("dashboard_static", FAIL if problems else PASS,
                             "; ".join(problems) if problems else f"{len(exprs)} PromQL targets, datasource uid consistent, brackets balanced",
                             "re-generate with: apply --overwrite" if problems else ""))

    target_file = prometheus_dir / "targets" / f"{pid}.json"
    if target_file.is_file():
        try:
            td = json.loads(target_file.read_text(encoding="utf-8"))
            ok_td = isinstance(td, list) and all(isinstance(t, dict) and t.get("targets") and t.get("labels") for t in td)
            checks.append(_check("file_sd_target", PASS if ok_td else FAIL,
                                 f"{len(td)} File-SD target group(s) in {target_file.name}" if ok_td else f"{target_file.name} has an invalid File-SD structure"))
        except (OSError, ValueError) as exc:
            checks.append(_check("file_sd_target", FAIL, f"{target_file.name} is not valid JSON: {exc}"))
    else:
        checks.append(_check("file_sd_target", FAIL, f"No Prometheus File-SD target file for '{pid}'.", "run apply"))

    rules_file = prometheus_dir / "projects" / "rules" / f"{pid}.yml"
    if rules_file.is_file():
        try:
            import yaml
            yaml.safe_load(rules_file.read_text(encoding="utf-8"))
            checks.append(_check("alert_rules", PASS, f"{rules_file.name} parses"))
        except Exception as exc:
            checks.append(_check("alert_rules", FAIL, f"{rules_file.name} invalid YAML: {exc}"))

    # ---- 3. the application's own /metrics ----------------------------------------------------
    probe: Dict[str, Any] = {}
    names_on_app: List[str] = []
    if not metrics_target:
        checks.append(_check("app_metrics", FAIL, "No metrics target known.", "pass --metrics-target host.docker.internal:PORT or run apply"))
    else:
        if traffic > 0:
            sent, ok = _send_traffic(metrics_target, traffic)
            checks.append(_check("traffic", PASS if ok else WARN, f"Sent {sent} GET requests, {ok} answered",
                                 "" if ok else "the application did not answer on the target port; is it running?"))
        probe = verify_metrics_endpoint(metrics_target, metrics_path)
        names_on_app = list(probe.get("metric_names", []))
        if not probe.get("reachable"):
            checks.append(_check("app_metrics", FAIL, f"{probe.get('url')} unreachable: {probe.get('error')}",
                                 "start the application; after --inject rebuild/restart it (docker compose up -d --build)"))
        elif not probe.get("valid"):
            checks.append(_check("app_metrics", FAIL, f"{probe.get('url')} answers but is not Prometheus exposition: {probe.get('error')}",
                                 "the path may serve HTML/JSON; check --metrics-path"))
        else:
            checks.append(_check("app_metrics", PASS, f"{probe.get('url')}: {probe.get('sample_count')} samples"))
            contract = probe.get("contract", "none")
            if contract == "none":
                checks.append(_check("http_contract", WARN, "Endpoint is valid but has no HTTP request/latency metrics yet.",
                                     "send some traffic (--traffic 20) or run apply --inject; HTTP panels stay empty until then"))
            else:
                checks.append(_check("http_contract", PASS, f"HTTP metric contract detected: {contract}"))
            if probe.get("has_process_metrics"):
                checks.append(_check("process_metrics", PASS, "process_* metrics present"))
            else:
                checks.append(_check("process_metrics", WARN, "No process_* metrics; CPU/memory panels will be empty."))

    # ---- 4. Prometheus really scrapes it -----------------------------------------------------------
    if prom_up:
        tinfo = get_prometheus_targets_for_project(pid, prometheus_url)
        app_targets = [t for t in tinfo.get("targets", []) if t.get("labels", {}).get("component", "application") == "application"]
        if not app_targets:
            checks.append(_check("prometheus_target", FAIL, f"Prometheus has no target labelled project_id={pid}.",
                                 "run apply --reload (or: docker compose restart prometheus); File-SD files are re-read every ~1 min"))
        elif any(str(t.get("health", "")).lower() == "up" for t in app_targets):
            checks.append(_check("prometheus_target", PASS, f"Prometheus scrapes {len(app_targets)} application target(s): UP"))
        else:
            last_err = next((t.get("lastError") for t in app_targets if t.get("lastError")), "")
            checks.append(_check("prometheus_target", FAIL, f"Target is DOWN: {last_err or 'no scrape yet'}",
                                 "Prometheus runs in Docker: the app must listen on 0.0.0.0 (not 127.0.0.1) and host.docker.internal must resolve (Linux needs extra_hosts host-gateway)"))

        # ---- 5. every dashboard panel against live Prometheus -------------------------------------
        if traffic > 0 and app_targets:
            deadline = time.time() + max(0.0, wait_sec)
            probe_expr = f'sum(app_http_requests_total{{project_id="{pid}"}})'
            while time.time() < deadline:
                q = query_prometheus_samples(probe_expr, prometheus_url)
                if q.get("has_samples"):
                    break
                time.sleep(2.0)
        for item in exprs:
            expr = substitute_variables(item["expr"], pid, ".*" if environment in (None, "") else environment)
            q = query_prometheus_samples(expr, prometheus_url, timeout=6.0)
            if not q.get("ok"):
                panels_result.append({"panel": item["panel"], "status": FAIL, "detail": f"query error: {q.get('error')}", "expr": item["expr"]})
            elif q.get("has_samples"):
                panels_result.append({"panel": item["panel"], "status": PASS, "detail": f"{q.get('result_count')} series", "expr": item["expr"]})
            else:
                panels_result.append({"panel": item["panel"], "status": WARN, "detail": "query valid but no data yet", "expr": item["expr"]})
        if exprs:
            failed = [p for p in panels_result if p["status"] == FAIL]
            empty = [p for p in panels_result if p["status"] == WARN]
            st = FAIL if failed else (WARN if empty else PASS)
            checks.append(_check("dashboard_panels", st,
                                 f"{len(exprs) - len(failed) - len(empty)}/{len(exprs)} panel queries return data; {len(empty)} empty; {len(failed)} errors",
                                 "empty panels are normal until traffic/exporters exist: run `project check --traffic 30`" if empty and not failed else
                                 ("fix the failing PromQL (see panels below)" if failed else "")))
        # Grafana -> Prometheus proxy with one real panel query
        if graf_up and creds and exprs:
            q_expr = substitute_variables(exprs[0]["expr"], pid, ".*")
            body = {"queries": [{"refId": "A", "datasource": {"type": "prometheus", "uid": "prometheus"}, "expr": q_expr,
                                 "instant": True, "range": False}], "from": "now-5m", "to": "now"}
            status, data, err = _http(f"{grafana_url.rstrip('/')}/api/ds/query", method="POST", body=body, auth=creds, timeout=8.0)
            res = (data or {}).get("results", {}).get("A", {}) if isinstance(data, dict) else {}
            if status == 200 and not res.get("error"):
                checks.append(_check("grafana_to_prometheus", PASS, "A panel query executed through Grafana's datasource proxy: Grafana can read live Prometheus data"))
            else:
                checks.append(_check("grafana_to_prometheus", FAIL,
                                     f"Grafana could not run a panel query: {res.get('error') or (data.get('message') if isinstance(data, dict) else err)}",
                                     "datasource URL must be http://prometheus:9090 and both containers on the same Docker network"))
    else:
        # ---- offline fallback: compare dashboard metric names with the live /metrics output ----------
        if exprs and names_on_app:
            fams = _family_names(names_on_app) | {"up"}
            missing: Dict[str, List[str]] = {}
            for item in exprs:
                absent = [n for n in metric_names_in_expr(substitute_variables(item["expr"], pid)) if n not in fams]
                status_p = WARN if absent else PASS
                panels_result.append({"panel": item["panel"], "status": status_p,
                                      "detail": ("not on app /metrics (database exporter / Prometheus-side metric?): " + ", ".join(absent)) if absent
                                      else "all metric names exist on /metrics", "expr": item["expr"]})
                if absent:
                    missing[item["panel"]] = absent
            checks.append(_check("dashboard_panels", WARN if missing else PASS,
                                 f"Offline comparison only (Prometheus down): {len(exprs) - len(missing)}/{len(exprs)} panels use metric names present on /metrics",
                                 "start the stack to run the real queries"))
        elif exprs:
            checks.append(_check("dashboard_panels", SKIP, "Prometheus down and the app is not reachable: panel queries could not be tested."))

    fails = [c for c in checks if c["status"] == FAIL]
    warns = [c for c in checks if c["status"] == WARN]
    live_ok = prom_up and graf_up
    overall = "FAIL" if fails else ("WARN" if warns else "PASS")
    return {
        "project_id": pid,
        "overall": overall,
        "mode": "live" if live_ok else "offline",
        "checks": checks,
        "panels": panels_result,
        "dashboard_url": f"{grafana_url.rstrip('/')}/d/{dashboard_uid}" if dashboard_uid else None,
        "summary": {"pass": sum(c["status"] == PASS for c in checks), "warn": len(warns), "fail": len(fails),
                    "skip": sum(c["status"] == SKIP for c in checks)},
    }


def format_check(result: Dict[str, Any]) -> str:
    icon = {PASS: "[ OK ]", WARN: "[WARN]", FAIL: "[FAIL]", SKIP: "[SKIP]"}
    lines = ["", f"========== END-TO-END CHECK: {result['project_id']} ({result['mode']} mode) =========="]
    for c in result["checks"]:
        lines.append(f"{icon[c['status']]} {c['name']:<22} {c['detail']}")
        if c["fix"] and c["status"] in (FAIL, WARN):
            lines.append(f"       -> {c['fix']}")
    if result["panels"]:
        lines.append("")
        lines.append("Dashboard panels:")
        for p in result["panels"]:
            lines.append(f"  {icon[p['status']]} {p['panel']:<34} {p['detail']}")
    s = result["summary"]
    lines += ["", f"RESULT: {result['overall']}  ({s['pass']} passed, {s['warn']} warnings, {s['fail']} failed)"]
    if result.get("dashboard_url") and result["mode"] == "live":
        lines.append(f"Dashboard: {result['dashboard_url']}")
    return "\n".join(lines)
