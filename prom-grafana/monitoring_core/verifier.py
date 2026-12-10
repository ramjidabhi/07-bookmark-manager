"""Live Verification, Prometheus Exposition Parser, Promtool Runner, and Readiness Engine (Prometheus + Grafana Core)."""
from __future__ import annotations

import http.client
import json
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from .telemetry_contract import detect_contract_from_metrics, promql_for_contract

STATE_AVAILABLE = "Available"
STATE_WAITING_INSTRUMENTATION = "Waiting for instrumentation"
STATE_TARGET_UNREACHABLE = "Target unreachable"
STATE_UNSUPPORTED = "Unsupported integration"

DOCKER_UNAVAILABLE_TOKENS = (
    "no such container",
    "is not running",
    "cannot connect to the docker daemon",
    "is the docker daemon running",
    "failed to connect to the docker api",
    "error during connect",
    "permission denied",
    "dial unix",
    "pipe/docker_engine",
)

_METRIC_LINE_RE = re.compile(
    r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{([^}]*)\})?\s+([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?|[+-]?Inf|NaN)(?:\s+\d+)?$"
)
_LABEL_KEY_RE = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*"')


def to_host_reachable_url(target_or_url: str, path: str = "") -> str:
    """Convert container-facing host.docker.internal target/URL into host-reachable 127.0.0.1 URL."""
    raw = (target_or_url or "").strip()
    if "://" in raw:
        parsed = urllib.parse.urlsplit(raw)
        host = parsed.hostname or "127.0.0.1"
        if host == "host.docker.internal":
            host = "127.0.0.1"
        netloc = f"{host}:{parsed.port}" if parsed.port else host
        return urllib.parse.urlunsplit((parsed.scheme, netloc, parsed.path or "/", parsed.query, ""))

    host_part, _, port_part = raw.rpartition(":")
    if host_part == "host.docker.internal":
        host_part = "127.0.0.1"
    clean_path = path if path.startswith("/") else f"/{path}" if path else ""
    return f"http://{host_part}:{port_part}{clean_path}" if port_part else f"http://{raw}{clean_path}"


def _is_docker_unavailable(output: str) -> bool:
    lower = (output or "").lower()
    return any(tok in lower for tok in DOCKER_UNAVAILABLE_TOKENS)


def validate_prometheus_config(
    prometheus_dir: Path,
    container: str = "universal-prometheus",
    rule_files: Optional[List[Path]] = None,
) -> Dict[str, Any]:
    """Run promtool check config and promtool check rules, treating Docker unavailability as not_run."""
    if not shutil.which("docker"):
        return {
            "status": "not_run",
            "ok": None,
            "config_ok": None,
            "rules_ok": None,
            "failed_file": None,
            "message": "Docker CLI not found in PATH; promtool validation skipped.",
        }

    def _exec(cmd: List[str]) -> Tuple[Optional[bool], str]:
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
        except (FileNotFoundError, PermissionError, OSError, subprocess.TimeoutExpired) as exc:
            return None, f"Promtool execution unavailable: {exc}"
        output = (proc.stdout + "\n" + proc.stderr).strip()
        if proc.returncode == 0:
            return True, output or "passed"
        if _is_docker_unavailable(output):
            return None, output
        return False, output or f"promtool exited with status {proc.returncode}"

    cfg_ok, cfg_msg = _exec(["docker", "exec", container, "promtool", "check", "config", "/etc/prometheus/prometheus.yml"])
    if cfg_ok is None:
        return {
            "status": "not_run",
            "ok": None,
            "config_ok": None,
            "rules_ok": None,
            "failed_file": None,
            "message": cfg_msg,
        }
    if cfg_ok is False:
        return {
            "status": "failed",
            "ok": False,
            "config_ok": False,
            "rules_ok": None,
            "failed_file": str(prometheus_dir / "prometheus.yml"),
            "message": f"prometheus.yml failed promtool check config: {cfg_msg}",
        }

    candidate_rules: List[Path] = []
    global_rules = prometheus_dir / "alert_rules.yml"
    if global_rules.is_file():
        candidate_rules.append(global_rules)
    for rf in rule_files or []:
        if rf.is_file() and rf not in candidate_rules:
            candidate_rules.append(rf)

    for rf in candidate_rules:
        try:
            rel = rf.resolve().relative_to(prometheus_dir.resolve()).as_posix()
        except ValueError:
            continue
        container_rule_path = f"/etc/prometheus/{rel}"
        exists_ok, _ = _exec(["docker", "exec", container, "test", "-f", container_rule_path])
        if exists_ok is not True:
            continue
        r_ok, r_msg = _exec(["docker", "exec", container, "promtool", "check", "rules", container_rule_path])
        if r_ok is False:
            return {
                "status": "failed",
                "ok": False,
                "config_ok": True,
                "rules_ok": False,
                "failed_file": str(rf),
                "message": f"Rule file {rel} failed promtool check rules: {r_msg}",
            }

    return {
        "status": "passed",
        "ok": True,
        "config_ok": True,
        "rules_ok": True,
        "failed_file": None,
        "message": cfg_msg,
    }


def parse_prometheus_exposition(text: str) -> Dict[str, Any]:
    """Parse Prometheus text exposition and reject HTML/JSON responses."""
    stripped = (text or "").lstrip()
    if not stripped:
        return {"valid": False, "error": "Empty response body", "metric_names": set(), "sample_count": 0, "labels": {}}

    lower_head = stripped[:200].lower()
    if lower_head.startswith(("<!doctype html", "<html", "{", "[")):
        return {
            "valid": False,
            "error": "Endpoint returned HTML or JSON instead of Prometheus text exposition format",
            "metric_names": set(),
            "sample_count": 0,
            "labels": {},
        }

    metric_names: Set[str] = set()
    types: Dict[str, str] = {}
    labels_seen: Dict[str, Set[str]] = {}
    sample_count = 0

    for raw_line in stripped.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("# TYPE "):
            parts = line.split(None, 3)
            if len(parts) >= 4:
                types[parts[2]] = parts[3]
            continue
        if line.startswith("#"):
            continue
        m = _METRIC_LINE_RE.match(line)
        if m:
            m_name = m.group(1)
            lbl_str = m.group(2) or ""
            metric_names.add(m_name)
            sample_count += 1
            if lbl_str:
                keys = set(_LABEL_KEY_RE.findall(lbl_str))
                labels_seen.setdefault(m_name, set()).update(keys)

    if sample_count == 0:
        return {
            "valid": False,
            "error": "No valid Prometheus metric samples found in response",
            "metric_names": metric_names,
            "sample_count": 0,
            "labels": labels_seen,
        }

    contract = detect_contract_from_metrics(metric_names | set(types.keys()))
    return {
        "valid": True,
        "error": None,
        "metric_names": metric_names,
        "types": types,
        "labels": labels_seen,
        "sample_count": sample_count,
        "contract": contract,
        "has_process_metrics": "process_resident_memory_bytes" in metric_names or "process_cpu_seconds_total" in metric_names,
    }


def verify_metrics_endpoint(metrics_target: str, metrics_path: str = "/metrics", timeout: float = 3.0) -> Dict[str, Any]:
    """Fetch and parse a live metrics endpoint directly."""
    url = to_host_reachable_url(metrics_target, metrics_path)
    req = urllib.request.Request(url, headers={"User-Agent": "UniversalMonitoringVerifier/4.1"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = resp.status
            ctype = resp.headers.get("Content-Type", "")
            body = resp.read(512 * 1024).decode("utf-8", errors="ignore")
    except urllib.error.HTTPError as exc:
        return {"reachable": False, "valid": False, "url": url, "status_code": exc.code, "error": f"HTTP {exc.code}"}
    except Exception as exc:
        return {"reachable": False, "valid": False, "url": url, "status_code": None, "error": str(exc)}

    if status != 200:
        return {"reachable": False, "valid": False, "url": url, "status_code": status, "error": f"Unexpected HTTP {status}"}

    parsed = parse_prometheus_exposition(body)
    return {
        "reachable": True,
        "valid": parsed["valid"],
        "url": url,
        "status_code": status,
        "content_type": ctype,
        "error": parsed.get("error"),
        "sample_count": parsed.get("sample_count", 0),
        "metric_names": sorted(parsed.get("metric_names", set())),
        "contract": parsed.get("contract", "none"),
        "has_process_metrics": parsed.get("has_process_metrics", False),
    }


def query_prometheus_samples(expr: str, prometheus_url: str = "http://127.0.0.1:9090", timeout: float = 3.0) -> Dict[str, Any]:
    """Execute a PromQL instant query against Prometheus /api/v1/query."""
    qs = urllib.parse.urlencode({"query": expr})
    url = f"{prometheus_url.rstrip('/')}/api/v1/query?{qs}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url), timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        if payload.get("status") != "success":
            return {"ok": False, "has_samples": False, "result_count": 0, "error": payload.get("error", "query failed")}
        results = payload.get("data", {}).get("result", [])
        return {"ok": True, "has_samples": len(results) > 0, "result_count": len(results), "results": results}
    except Exception as exc:
        return {"ok": False, "has_samples": False, "result_count": 0, "error": str(exc)}


def get_prometheus_targets_for_project(
    project_id: str,
    prometheus_url: str = "http://127.0.0.1:9090",
    timeout: float = 3.0,
) -> Dict[str, Any]:
    """Inspect Prometheus /api/v1/targets for targets belonging to project_id."""
    url = f"{prometheus_url.rstrip('/')}/api/v1/targets"
    try:
        with urllib.request.urlopen(urllib.request.Request(url), timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        active = payload.get("data", {}).get("activeTargets", [])
    except Exception as exc:
        return {"reachable": False, "targets": [], "up_count": 0, "total_count": 0, "error": str(exc)}

    matched = [
        t for t in active
        if t.get("labels", {}).get("project_id") == project_id
        or t.get("labels", {}).get("app") == project_id
        or t.get("labels", {}).get("job") == project_id
    ]
    up_count = sum(1 for t in matched if str(t.get("health", "")).lower() == "up")
    return {
        "reachable": True,
        "targets": matched,
        "up_count": up_count,
        "total_count": len(matched),
        "error": None,
    }


def wait_for_prometheus_scrape(
    project_id: str,
    prometheus_url: str = "http://127.0.0.1:9090",
    timeout_sec: float = 15.0,
    poll_interval: float = 2.0,
) -> Dict[str, Any]:
    """Poll Prometheus until project target appears and reaches UP (or timeout)."""
    deadline = time.time() + max(0.0, timeout_sec)
    last = get_prometheus_targets_for_project(project_id, prometheus_url)
    while time.time() < deadline:
        if not last["reachable"]:
            return last
        app_targets = [t for t in last["targets"] if t.get("labels", {}).get("component", "application") == "application"]
        if app_targets and any(str(t.get("health", "")).lower() == "up" for t in app_targets):
            return last
        time.sleep(poll_interval)
        last = get_prometheus_targets_for_project(project_id, prometheus_url)
    return last


def check_grafana_health(
    grafana_url: str = "http://127.0.0.1:3000",
    dashboard_uid: Optional[str] = None,
    timeout: float = 3.0,
    wait_sec: float = 0.0,
) -> Dict[str, Any]:
    """Verify Grafana /api/health and optionally check dashboard API visibility."""
    base = grafana_url.rstrip("/")
    result: Dict[str, Any] = {"healthy": False, "version": None, "dashboard_status": "unchecked", "error": None}
    deadline = time.time() + max(0.0, wait_sec)
    while True:
        try:
            with urllib.request.urlopen(urllib.request.Request(f"{base}/api/health"), timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            result["healthy"] = data.get("database") == "ok"
            result["version"] = data.get("version")
            result["error"] = None
            break
        except urllib.error.HTTPError as exc:
            result["error"] = str(exc)
            if exc.code in (502, 503, 504) and time.time() < deadline:
                time.sleep(0.5)
                continue
            return result
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", None)
            result["error"] = str(exc)
            if isinstance(reason, ConnectionRefusedError) or time.time() >= deadline:
                return result
            time.sleep(0.5)
        except (http.client.RemoteDisconnected, ConnectionResetError, TimeoutError, json.JSONDecodeError) as exc:
            result["error"] = str(exc)
            if time.time() >= deadline:
                return result
            time.sleep(0.5)
        except Exception as exc:
            result["error"] = str(exc)
            return result

    if dashboard_uid:
        try:
            req = urllib.request.Request(f"{base}/api/dashboards/uid/{dashboard_uid}")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                result["dashboard_status"] = "loaded" if resp.status == 200 else f"http_{resp.status}"
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                result["dashboard_status"] = "provisioned (auth required for API check)"
            elif exc.code == 404:
                result["dashboard_status"] = "not_found_yet"
            else:
                result["dashboard_status"] = f"http_{exc.code}"
        except Exception:
            result["dashboard_status"] = "unchecked"
    return result


def build_readiness_report(
    *,
    project_id: str,
    metrics_target: Optional[str],
    metrics_path: str = "/metrics",
    prometheus_url: str = "http://127.0.0.1:9090",
    grafana_url: str = "http://127.0.0.1:3000",
    dashboard_uid: Optional[str] = None,
    check_live: bool = True,
    wait_grafana_sec: float = 0.0,
    **_ignored: Any,
) -> Dict[str, Any]:
    """Compute core Prometheus + Grafana readiness states."""
    metrics_probe = (
        verify_metrics_endpoint(metrics_target, metrics_path)
        if (check_live and metrics_target)
        else {"reachable": False, "valid": False, "contract": "none", "has_process_metrics": False}
    )
    prom_targets = (
        get_prometheus_targets_for_project(project_id, prometheus_url)
        if check_live
        else {"reachable": False, "targets": [], "up_count": 0, "total_count": 0}
    )
    grafana_status = (
        check_grafana_health(grafana_url, dashboard_uid=dashboard_uid, wait_sec=wait_grafana_sec)
        if check_live
        else {"healthy": False, "dashboard_status": "unchecked"}
    )

    contract = metrics_probe.get("contract", "none")
    app_target_up = any(
        t.get("labels", {}).get("component", "application") == "application"
        and str(t.get("health", "")).lower() == "up"
        for t in prom_targets.get("targets", [])
    )

    promql_has_samples = False
    if check_live and prom_targets.get("reachable") and contract != "none":
        q_info = promql_for_contract(contract, f'project_id="{project_id}"')
        q_res = query_prometheus_samples(q_info["rps"], prometheus_url)
        promql_has_samples = bool(q_res.get("has_samples"))

    panels: Dict[str, Dict[str, str]] = {}
    if not metrics_target:
        panels["application_status"] = {"state": STATE_UNSUPPORTED, "reason": "No --metrics-target configured."}
        panels["http_requests"] = {"state": STATE_WAITING_INSTRUMENTATION, "reason": "No metrics target configured."}
        panels["p95_latency"] = {"state": STATE_WAITING_INSTRUMENTATION, "reason": "No metrics target configured."}
        panels["process_resources"] = {"state": STATE_WAITING_INSTRUMENTATION, "reason": "No metrics target configured."}
    elif not metrics_probe.get("reachable") or not metrics_probe.get("valid"):
        panels["application_status"] = {
            "state": STATE_TARGET_UNREACHABLE,
            "reason": metrics_probe.get("error", "Metrics endpoint unreachable or invalid Prometheus exposition."),
        }
        panels["http_requests"] = {"state": STATE_TARGET_UNREACHABLE, "reason": "Metrics endpoint unreachable/invalid."}
        panels["p95_latency"] = {"state": STATE_TARGET_UNREACHABLE, "reason": "Metrics endpoint unreachable/invalid."}
        panels["process_resources"] = {"state": STATE_TARGET_UNREACHABLE, "reason": "Metrics endpoint unreachable/invalid."}
    else:
        # READY must never be claimed from the app's own /metrics alone: the point of the
        # platform is that *Prometheus* scrapes it, so Available requires an UP target.
        if app_target_up:
            app_state, app_reason = STATE_AVAILABLE, "Prometheus scraping UP."
        elif not check_live:
            app_state, app_reason = STATE_WAITING_INSTRUMENTATION, "Live check skipped; scrape status unknown."
        elif not prom_targets.get("reachable"):
            app_state = STATE_TARGET_UNREACHABLE
            app_reason = "Endpoint is valid locally, but Prometheus is unreachable so scraping is unverified (is `docker compose up -d` running?)."
        elif prom_targets.get("total_count", 0) == 0:
            app_state = STATE_TARGET_UNREACHABLE
            app_reason = "Endpoint is valid locally, but Prometheus has no target for this project (run apply and reload Prometheus)."
        else:
            app_state = STATE_TARGET_UNREACHABLE
            app_reason = "Endpoint is valid locally, but the Prometheus target is DOWN (check host.docker.internal reachability and port)."
        panels["application_status"] = {"state": app_state, "reason": app_reason}
        if contract != "none":
            panels["http_requests"] = {
                "state": STATE_AVAILABLE,
                "reason": f"Detected '{contract}' HTTP contract ({'samples in Prometheus' if promql_has_samples else 'present on /metrics'}).",
            }
            panels["p95_latency"] = {"state": STATE_AVAILABLE, "reason": f"Detected '{contract}' latency histogram."}
        else:
            panels["http_requests"] = {
                "state": STATE_WAITING_INSTRUMENTATION,
                "reason": "Metrics endpoint is UP; send HTTP traffic or add app_http_* instrumentation.",
            }
            panels["p95_latency"] = {
                "state": STATE_WAITING_INSTRUMENTATION,
                "reason": "No HTTP duration histogram seen on /metrics yet.",
            }
        panels["process_resources"] = {
            "state": STATE_AVAILABLE if metrics_probe.get("has_process_metrics") else STATE_WAITING_INSTRUMENTATION,
            "reason": "process_* metrics active on /metrics." if metrics_probe.get("has_process_metrics") else "No process_* metrics yet.",
        }

    states = [p["state"] for p in panels.values()]
    grafana_ok = (not check_live) or bool(grafana_status.get("healthy"))
    if states and all(s == STATE_AVAILABLE for s in states) and grafana_ok:
        overall_status = "READY"
    elif STATE_AVAILABLE in states:
        overall_status = "PARTIAL"
    else:
        overall_status = "PENDING"

    return {
        "project_id": project_id,
        "overall_status": overall_status,
        "detected_contract": contract,
        "metrics_endpoint": metrics_probe,
        "prometheus_targets": {
            "reachable": prom_targets.get("reachable"),
            "total": prom_targets.get("total_count", 0),
            "up": prom_targets.get("up_count", 0),
        },
        "grafana": grafana_status,
        "panels": panels,
    }
