"""Database monitoring: Prometheus exporter sidecars, File-SD targets and dashboard rows.

Application code cannot expose database internals, so each detected database engine gets an official
Prometheus exporter container. This module only GENERATES files (compose file, env template, File-SD
target). It never reads application secrets and never writes credentials: connection details come from
an env file the user fills in (`<project>.env.example` -> `<project>.env`).
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

MONITORING_NETWORK = "universal-monitoring-network"

# engine -> exporter definition. `{P}` is replaced by the env-var prefix for the project.
EXPORTERS: Dict[str, Dict[str, Any]] = {
    "redis": {
        "label": "Redis",
        "service": "redis-exporter",
        "image": "oliver006/redis_exporter:v1.62.0",
        "port": 9121,
        "default_db_port": 6379,
        "up_metric": "redis_up",
        "environment": {
            "REDIS_ADDR": "${{P}_REDIS_ADDR:-redis://host.docker.internal:{db_port}}",
            "REDIS_PASSWORD": "${{P}_REDIS_PASSWORD:-}",
        },
        "env_template": [
            ("{P}_REDIS_ADDR", "redis://host.docker.internal:{db_port}", "Redis address reachable from Docker"),
            ("{P}_REDIS_PASSWORD", "", "Redis password (leave empty if none)"),
        ],
        "panels": [
            ("Connected clients", "redis_connected_clients", "short", "timeseries"),
            ("Memory used", "redis_memory_used_bytes", "bytes", "timeseries"),
            ("Commands / second", "rate(redis_commands_processed_total[2m])", "ops", "timeseries"),
            ("Keyspace hit ratio", "rate(redis_keyspace_hits_total[2m]) / clamp_min(rate(redis_keyspace_hits_total[2m]) + rate(redis_keyspace_misses_total[2m]), 1)", "percentunit", "timeseries"),
        ],
    },
    "postgresql": {
        "label": "PostgreSQL",
        "service": "postgres-exporter",
        "image": "quay.io/prometheuscommunity/postgres-exporter:v0.15.0",
        "port": 9187,
        "default_db_port": 5432,
        "up_metric": "pg_up",
        "environment": {
            "DATA_SOURCE_NAME": "${{P}_POSTGRES_DSN:-postgresql://postgres@host.docker.internal:{db_port}/postgres?sslmode=disable}",
        },
        "env_template": [
            ("{P}_POSTGRES_DSN", "postgresql://USER:PASSWORD@host.docker.internal:{db_port}/DBNAME?sslmode=disable", "Monitoring user DSN (read-only role recommended)"),
        ],
        "panels": [
            ("Active connections", "sum(pg_stat_database_numbackends)", "short", "timeseries"),
            ("Commits / second", "sum(rate(pg_stat_database_xact_commit[2m]))", "ops", "timeseries"),
            ("Rollbacks / second", "sum(rate(pg_stat_database_xact_rollback[2m]))", "ops", "timeseries"),
            ("Rows fetched / second", "sum(rate(pg_stat_database_tup_fetched[2m]))", "ops", "timeseries"),
        ],
    },
    "mysql": {
        "label": "MySQL",
        "service": "mysqld-exporter",
        "image": "prom/mysqld-exporter:v0.15.1",
        "port": 9104,
        "default_db_port": 3306,
        "up_metric": "mysql_up",
        "environment": {"MYSQLD_EXPORTER_PASSWORD": "${{P}_MYSQL_PASSWORD:-}"},
        "command": [
            "--mysqld.address=${{P}_MYSQL_ADDR:-host.docker.internal:{db_port}}",
            "--mysqld.username=${{P}_MYSQL_USER:-root}",
        ],
        "env_template": [
            ("{P}_MYSQL_ADDR", "host.docker.internal:{db_port}", "MySQL host:port reachable from Docker"),
            ("{P}_MYSQL_USER", "exporter", "Monitoring user (GRANT PROCESS, REPLICATION CLIENT, SELECT)"),
            ("{P}_MYSQL_PASSWORD", "", "Monitoring user password"),
        ],
        "panels": [
            ("Threads connected", "mysql_global_status_threads_connected", "short", "timeseries"),
            ("Threads running", "mysql_global_status_threads_running", "short", "timeseries"),
            ("Queries / second", "rate(mysql_global_status_queries[2m])", "ops", "timeseries"),
            ("Slow queries / second", "rate(mysql_global_status_slow_queries[2m])", "ops", "timeseries"),
        ],
    },
    "mongodb": {
        "label": "MongoDB",
        "service": "mongodb-exporter",
        "image": "percona/mongodb_exporter:0.40.0",
        "port": 9216,
        "default_db_port": 27017,
        "up_metric": "mongodb_up",
        "environment": {"MONGODB_URI": "${{P}_MONGODB_URI:-mongodb://host.docker.internal:{db_port}}"},
        "command": ["--compatible-mode"],
        "env_template": [
            ("{P}_MONGODB_URI", "mongodb://USER:PASSWORD@host.docker.internal:{db_port}", "MongoDB URI (monitoring user)"),
        ],
        "panels": [
            ("Current connections", 'mongodb_connections{state="current"}', "short", "timeseries"),
            ("Operations / second", "sum by (type) (rate(mongodb_op_counters_total[2m]))", "ops", "timeseries"),
            ("Resident memory (MiB)", 'mongodb_memory{type="resident"}', "decmbytes", "timeseries"),
        ],
    },
    "memcached": {
        "label": "Memcached",
        "service": "memcached-exporter",
        "image": "prom/memcached-exporter:v0.14.4",
        "port": 9150,
        "default_db_port": 11211,
        "up_metric": "memcached_up",
        "environment": {},
        "command": ["--memcached.address=${{P}_MEMCACHED_ADDR:-host.docker.internal:{db_port}}"],
        "env_template": [("{P}_MEMCACHED_ADDR", "host.docker.internal:{db_port}", "Memcached host:port")],
        "panels": [
            ("Current connections", "memcached_current_connections", "short", "timeseries"),
            ("Commands / second", "sum by (command) (rate(memcached_commands_total[2m]))", "ops", "timeseries"),
        ],
    },
}

# Detected engine name -> key in EXPORTERS.
ENGINE_ALIASES = {
    "postgresql": "postgresql", "postgres": "postgresql", "mysql": "mysql", "mariadb": "mysql",
    "mongodb": "mongodb", "mongo": "mongodb", "redis": "redis", "memcached": "memcached",
}
# Engines detected but with no bundled exporter (reported honestly in requirements).
NO_EXPORTER_NOTES = {
    "sqlite": "SQLite is an embedded file database: there is no server process to scrape. Track it through application metrics.",
    "sql-server": "SQL Server: run a community exporter (for example awaragi/prometheus-mssql-exporter) and add its host:port with `.monitoring.yml`/File-SD; no bundled definition.",
    "elasticsearch": "Elasticsearch: run quay.io/prometheuscommunity/elasticsearch-exporter and add it as a File-SD target.",
    "cassandra": "Cassandra: use the JMX exporter agent; no bundled definition.",
}


def env_prefix(project_id: str) -> str:
    return "UMB_" + re.sub(r"[^A-Za-z0-9]", "_", project_id).upper()


def _fmt(text: str, prefix: str, db_port: int) -> str:
    return text.replace("{P}", prefix).replace("{db_port}", str(db_port))


def _published_db_port(project: Path, engine: str, default: int) -> int:
    """Host port of the database service in the project's own compose file, when it publishes one."""
    if yaml is None:
        return default
    hints = {"postgresql": ("postgres",), "mysql": ("mysql", "mariadb"), "mongodb": ("mongo",), "redis": ("redis",), "memcached": ("memcached",)}[engine]
    for name in ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"):
        path = project / name
        if not path.is_file():
            continue
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            continue
        services = data.get("services") if isinstance(data, dict) else None
        for svc_name, svc in (services or {}).items():
            if not isinstance(svc, dict):
                continue
            marker = f"{svc_name} {svc.get('image', '')}".lower()
            if "exporter" in marker or not any(h in marker for h in hints):
                continue
            for entry in svc.get("ports") or []:
                text = str(entry.get("published") if isinstance(entry, dict) else entry).split("/")[0]
                parts = text.split(":")
                try:
                    if len(parts) >= 2 and int(parts[-1]) == default:
                        return int(parts[-2])
                except ValueError:
                    continue
    return default


def plan_exporters(report: Dict[str, Any], project: Path) -> Dict[str, Any]:
    """Which exporters to generate for this project, plus honest notes for engines without one."""
    pid = report["project_id"]
    prefix = env_prefix(pid)
    exporters: List[Dict[str, Any]] = []
    notes: List[str] = []
    seen = set()
    for engine in report.get("databases", []):
        key = ENGINE_ALIASES.get(engine)
        if key is None:
            if engine in NO_EXPORTER_NOTES:
                notes.append(NO_EXPORTER_NOTES[engine])
            continue
        if key in seen:
            continue
        seen.add(key)
        spec = EXPORTERS[key]
        db_port = _published_db_port(project, key, spec["default_db_port"])
        exporters.append({
            "engine": key,
            "detected_as": engine,
            "label": spec["label"],
            "container_name": f"umb-{pid}-{spec['service']}",
            "service": spec["service"],
            "image": spec["image"],
            "image_env": f"{prefix}_{key.upper()}_EXPORTER_IMAGE",
            "port": spec["port"],
            "target": f"umb-{pid}-{spec['service']}:{spec['port']}",
            "db_port": db_port,
            "up_metric": spec["up_metric"],
            "env_prefix": prefix,
        })
    return {"exporters": exporters, "notes": notes}


def render_compose(plan: Dict[str, Any], project_id: str) -> str:
    prefix = env_prefix(project_id)
    lines = [
        f"# Generated by Universal Auto-Monitoring Platform for project '{project_id}'.",
        "# Database exporters only READ metrics from your database. Put connection details in the .env file next to this one",
        "# (copy the .env.example); no credentials are ever written by the generator.",
        f"# Start:  docker compose -p umb-{project_id}-exporters --env-file prometheus/exporters/{project_id}.env "
        f"-f prometheus/exporters/{project_id}.compose.yml up -d",
        f"name: umb-{project_id}-exporters",
        "services:",
    ]
    for ex in plan["exporters"]:
        spec = EXPORTERS[ex["engine"]]
        lines += [
            f"  {ex['service']}:",
            f"    image: ${{{ex['image_env']}:-{ex['image']}}}",
            f"    container_name: {ex['container_name']}",
            "    restart: unless-stopped",
            "    extra_hosts:",
            '      - "host.docker.internal:host-gateway"',
        ]
        env = spec.get("environment") or {}
        if env:
            lines.append("    environment:")
            for k, v in env.items():
                lines.append(f"      {k}: \"{_fmt(v, prefix, ex['db_port'])}\"")
        cmd = spec.get("command") or []
        if cmd:
            lines.append("    command:")
            for c in cmd:
                lines.append(f"      - \"{_fmt(c, prefix, ex['db_port'])}\"")
        lines += ["    networks:", "      - monitoring", ""]
    lines += ["networks:", "  monitoring:", "    external: true", f"    name: {MONITORING_NETWORK}", ""]
    return "\n".join(lines)


def render_env_example(plan: Dict[str, Any], project_id: str) -> str:
    prefix = env_prefix(project_id)
    lines = [f"# Connection settings for the '{project_id}' database exporters. Copy to {project_id}.env and fill in.",
             "# Never commit the filled-in file."]
    for ex in plan["exporters"]:
        spec = EXPORTERS[ex["engine"]]
        lines.append(f"\n# {spec['label']}")
        for name, default, comment in spec["env_template"]:
            lines.append(f"# {comment}")
            lines.append(f"{_fmt(name, prefix, ex['db_port'])}={_fmt(default, prefix, ex['db_port'])}")
    return "\n".join(lines) + "\n"


def build_sd_targets(plan: Dict[str, Any], report: Dict[str, Any], environment: str) -> List[Dict[str, Any]]:
    out = []
    for ex in plan["exporters"]:
        out.append({
            "targets": [ex["target"]],
            "labels": {
                "project_id": report["project_id"],
                "project_name": report["project_name"],
                "app": report["project_id"],
                "environment": environment,
                "component": "database",
                "database": ex["engine"],
                "managed_by": "universal-monitoring-builder",
                "__metrics_path__": "/metrics",
            },
        })
    return out


def exporter_files(prometheus_dir: Path, project_id: str) -> Dict[str, Path]:
    base = prometheus_dir / "exporters"
    return {
        "compose": base / f"{project_id}.compose.yml",
        "env_example": base / f"{project_id}.env.example",
        "targets": prometheus_dir / "targets" / f"{project_id}-db.json",
    }


def write_exporter_files(prometheus_dir: Path, report: Dict[str, Any], plan: Dict[str, Any], environment: str) -> Dict[str, Path]:
    files = exporter_files(prometheus_dir, report["project_id"])
    for path in files.values():
        path.parent.mkdir(parents=True, exist_ok=True)
    files["compose"].write_text(render_compose(plan, report["project_id"]), encoding="utf-8")
    files["env_example"].write_text(render_env_example(plan, report["project_id"]), encoding="utf-8")
    files["targets"].write_text(json.dumps(build_sd_targets(plan, report, environment), indent=2) + "\n", encoding="utf-8")
    return files


def remove_exporter_files(prometheus_dir: Path, project_id: str) -> List[Path]:
    removed = []
    for path in exporter_files(prometheus_dir, project_id).values():
        if path.is_file():
            path.unlink()
            removed.append(path)
    env_file = prometheus_dir / "exporters" / f"{project_id}.env"
    if env_file.is_file():
        # The user's filled-in env file may hold credentials: keep it and tell them.
        pass
    try:
        (prometheus_dir / "exporters").rmdir()
    except OSError:
        pass
    return removed


def db_dashboard_specs(report: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Dashboard panels per detected engine (engine, label, up_metric, [(title, expr, unit, kind)])."""
    specs = []
    seen = set()
    for engine in report.get("databases", []):
        key = ENGINE_ALIASES.get(engine)
        if key and key not in seen:
            seen.add(key)
            spec = EXPORTERS[key]
            specs.append({"engine": key, "label": spec["label"], "up_metric": spec["up_metric"], "panels": spec["panels"]})
    return specs
