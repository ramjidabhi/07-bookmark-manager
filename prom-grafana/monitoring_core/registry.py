"""Authoritative Central Project & Port Registry for Universal Auto-Monitoring Platform.

Provides one single source of truth (`<prometheus_dir>/projects/registry.json`)
and enforces single ownership per target and per host:port across targets/*.json
and probes/*.json to prevent duplicate scraping and silent port collisions.
"""
from __future__ import annotations

import json
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

try:
    import yaml
    HAS_YAML = True
except ImportError:
    yaml = None
    HAS_YAML = False


REGISTRY_REL_PATH = Path("projects") / "registry.json"


def registry_path(prometheus_dir: Path) -> Path:
    return prometheus_dir / REGISTRY_REL_PATH


def load_registry(prometheus_dir: Path) -> Dict[str, Any]:
    path = registry_path(prometheus_dir)
    if not path.is_file():
        return {"schema_version": 1, "projects": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("projects"), dict):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"schema_version": 1, "projects": {}}


def save_registry(prometheus_dir: Path, data: Dict[str, Any]) -> Path:
    path = registry_path(prometheus_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return path


def _extract_host_port(target_or_url: str) -> Optional[Tuple[str, int]]:
    """Normalize a host:port or http(s)://host:port/path string to (host, port)."""
    raw = (target_or_url or "").strip()
    if not raw:
        return None
    if "://" in raw:
        parsed = urlsplit(raw)
        if parsed.hostname and parsed.port:
            return parsed.hostname.lower(), int(parsed.port)
        return None
    m = re.fullmatch(r"(\[[0-9A-Fa-f:]+\]|[A-Za-z0-9._-]+):(\d{1,5})", raw)
    if m:
        return m.group(1).lower(), int(m.group(2))
    return None


def _is_loopback_or_host_alias(host: str) -> bool:
    return host in {"localhost", "127.0.0.1", "0.0.0.0", "host.docker.internal", "::1", "[::1]"}


def _targets_conflict(a: Tuple[str, int], b: Tuple[str, int]) -> bool:
    if a[1] != b[1]:
        return False
    if a[0] == b[0]:
        return True
    return _is_loopback_or_host_alias(a[0]) and _is_loopback_or_host_alias(b[0])


def _iter_sd_entries(prometheus_dir: Path) -> List[Dict[str, Any]]:
    """Collect all file-SD target/probe entries currently on disk."""
    entries: List[Dict[str, Any]] = []
    for folder_name, kind in (("targets", "metrics"), ("probes", "probe")):
        folder = prometheus_dir / folder_name
        if not folder.is_dir():
            continue
        for json_file in sorted(folder.glob("*.json")):
            if json_file.name.startswith("cluster-"):
                continue
            try:
                payload = json.loads(json_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(payload, list):
                continue
            for item in payload:
                if not isinstance(item, dict):
                    continue
                labels = item.get("labels", {}) if isinstance(item.get("labels"), dict) else {}
                owner = (
                    labels.get("project_id")
                    or labels.get("app")
                    or labels.get("job")
                    or json_file.stem
                )
                for target in item.get("targets", []):
                    entries.append({
                        "kind": kind,
                        "owner": str(owner),
                        "file": str(json_file),
                        "stem": json_file.stem,
                        "target": str(target),
                        "labels": labels,
                    })
    return entries


def find_port_conflicts(
    prometheus_dir: Path,
    project_id: str,
    candidate_targets: List[str],
    allow_same_project_files: Optional[set[str]] = None,
) -> List[Dict[str, Any]]:
    """Detect port collisions against other projects registered in targets/, probes/, or registry.json."""
    conflicts: List[Dict[str, Any]] = []
    allowed_stems = allow_same_project_files or {project_id}

    parsed_candidates: List[Tuple[str, Tuple[str, int]]] = []
    for cand in candidate_targets:
        hp = _extract_host_port(cand)
        if hp:
            parsed_candidates.append((cand, hp))

    if not parsed_candidates:
        return conflicts

    # 1. Check active file-SD files
    for entry in _iter_sd_entries(prometheus_dir):
        owner = entry["owner"]
        stem = entry["stem"]
        if owner == project_id or stem in allowed_stems or stem.startswith(f"{project_id}-db-"):
            continue
        hp = _extract_host_port(entry["target"])
        if not hp:
            continue
        for cand_raw, cand_hp in parsed_candidates:
            if _targets_conflict(cand_hp, hp):
                conflicts.append({
                    "candidate": cand_raw,
                    "port": cand_hp[1],
                    "existing_target": entry["target"],
                    "owner": owner,
                    "source": entry["file"],
                    "kind": entry["kind"],
                })

    # 2. Check registry.json records
    reg = load_registry(prometheus_dir)
    for rec_id, rec in reg.get("projects", {}).items():
        if rec_id == project_id or not isinstance(rec, dict):
            continue
        existing_endpoints = [
            rec.get("metrics_target"),
            rec.get("health_url"),
            *(rec.get("db_exporter_targets", {}) or {}).values(),
        ]
        for ep in existing_endpoints:
            if not ep:
                continue
            hp = _extract_host_port(str(ep))
            if not hp:
                continue
            for cand_raw, cand_hp in parsed_candidates:
                if _targets_conflict(cand_hp, hp):
                    conflicts.append({
                        "candidate": cand_raw,
                        "port": cand_hp[1],
                        "existing_target": str(ep),
                        "owner": rec_id,
                        "source": str(registry_path(prometheus_dir)),
                        "kind": "registry",
                    })

    # Deduplicate by (candidate, owner, existing_target)
    seen = set()
    unique: List[Dict[str, Any]] = []
    for c in conflicts:
        key = (c["candidate"], c["owner"], c["existing_target"])
        if key not in seen:
            seen.add(key)
            unique.append(c)
    return unique


def upsert_project_record(
    prometheus_dir: Path,
    *,
    project_id: str,
    project_name: str,
    project_path: str,
    languages: List[str],
    frameworks: List[str],
    databases: List[str],
    deployment_type: str,
    metrics_target: Optional[str],
    metrics_path: Optional[str],
    health_url: Optional[str],
    db_exporter_targets: Dict[str, str],
    monitoring_status: str,
    dashboard_uid: Optional[str],
    registration_owner: str = "project-builder",
    readiness_summary: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Create or update one authoritative project entry in registry.json."""
    reg = load_registry(prometheus_dir)
    record = {
        "project_id": project_id,
        "project_name": project_name,
        "project_path": project_path,
        "runtime": languages,
        "frameworks": frameworks,
        "databases": databases,
        "deployment_type": deployment_type,
        "metrics_target": metrics_target,
        "metrics_path": metrics_path,
        "health_url": health_url,
        "db_exporter_targets": db_exporter_targets,
        "monitoring_status": monitoring_status,
        "readiness_summary": readiness_summary or {},
        "dashboard_uid": dashboard_uid,
        "registration_owner": registration_owner,
        "prometheus_registration_status": "registered" if (metrics_target or health_url or db_exporter_targets) else "unregistered",
        "updated_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    reg["projects"][project_id] = record
    save_registry(prometheus_dir, reg)
    return record


def remove_project_record(prometheus_dir: Path, project_id: str) -> bool:
    reg = load_registry(prometheus_dir)
    if project_id in reg.get("projects", {}):
        del reg["projects"][project_id]
        save_registry(prometheus_dir, reg)
        return True
    return False


def audit_prometheus_duplicates(prometheus_dir: Path) -> Dict[str, Any]:
    """Inspect prometheus.yml and file-SD dirs for static job drift and port collisions."""
    issues: Dict[str, Any] = {
        "static_app_jobs": [],
        "has_static_blackbox": False,
        "port_collisions": [],
    }
    prom_file = prometheus_dir / "prometheus.yml"
    if prom_file.is_file() and HAS_YAML:
        try:
            data = yaml.safe_load(prom_file.read_text(encoding="utf-8")) or {}
            for job in data.get("scrape_configs", []) or []:
                if not isinstance(job, dict):
                    continue
                jname = job.get("job_name", "")
                if jname == "blackbox-http":
                    issues["has_static_blackbox"] = True
                elif jname not in {"prometheus", "file-sd-native"}:
                    issues["static_app_jobs"].append(jname)
        except Exception:
            pass

    # Check port collisions within targets/ and probes/
    entries = _iter_sd_entries(prometheus_dir)
    by_kind_port: Dict[Tuple[str, int], List[Dict[str, Any]]] = {}
    for entry in entries:
        hp = _extract_host_port(entry["target"])
        if not hp:
            continue
        by_kind_port.setdefault((entry["kind"], hp[1]), []).append(entry)

    for (kind, port), group in sorted(by_kind_port.items()):
        owners = sorted({g["owner"] for g in group})
        if len(owners) > 1 or len(group) > 1:
            issues["port_collisions"].append({
                "kind": kind,
                "port": port,
                "owners": owners,
                "files": [g["file"] for g in group],
            })
    return issues


def reconcile_prometheus_dir(prometheus_dir: Path, archive_static_duplicates: bool = False) -> Dict[str, Any]:
    """Audit (and optionally archive) static jobs from prometheus.yml so only file-SD owns app targets."""
    audit = audit_prometheus_duplicates(prometheus_dir)
    actions: List[str] = []
    prom_file = prometheus_dir / "prometheus.yml"

    if archive_static_duplicates and prom_file.is_file() and HAS_YAML:
        if audit["static_app_jobs"] or audit["has_static_blackbox"]:
            archive_dir = prometheus_dir / ".legacy-backup"
            archive_dir.mkdir(parents=True, exist_ok=True)
            backup_path = archive_dir / f"prometheus.yml.{datetime.now().strftime('%Y%m%d-%H%M%S')}.bak"
            shutil.copy2(prom_file, backup_path)
            data = yaml.safe_load(prom_file.read_text(encoding="utf-8")) or {}
            kept = []
            for job in data.get("scrape_configs", []) or []:
                if not isinstance(job, dict):
                    continue
                jname = job.get("job_name", "")
                if jname in {"prometheus", "file-sd-native"}:
                    kept.append(job)
                else:
                    actions.append(f"Removed static job '{jname}' (archived backup at {backup_path})")
            data["scrape_configs"] = kept
            prom_file.write_text(yaml.safe_dump(data, default_flow_style=False, sort_keys=False), encoding="utf-8")

    return {"audit": audit, "actions": actions}
