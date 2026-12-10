"""Intelligent Stack Detection, Architecture Analysis & Port Discovery Engine.

Supports multi-language projects (Python, Node.js/TypeScript, Go, Java, Kotlin,
C#, PHP, Ruby, Rust), excludes embedded monitoring stacks/backups, avoids
false-positive README database matches, honors `.monitoring.yml` overrides,
and reports confidence + structured evidence.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

try:
    import yaml
    HAS_YAML = True
except ImportError:
    yaml = None
    HAS_YAML = False

from .project_builder.detector import load_monitoring_override

BINARY_EXTENSIONS = {
    ".db", ".sqlite", ".sqlite3", ".exe", ".dll", ".so", ".bin",
    ".png", ".jpg", ".jpeg", ".gif", ".ico", ".pdf", ".zip", ".tar",
    ".gz", ".7z", ".iso", ".class", ".jar", ".pyc", ".pyd",
}

SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "vendor", "venv", ".venv",
    "env", "__pycache__", "dist", "build", "target", "bin", "obj",
    "prom-grafana", ".monitoring",
}
SKIP_DIR_PREFIXES = (
    "prom-grafana-backup-",
    "prom-grafana-before-",
    "universal-monitoring-builder-",
)

DATABASE_SIGNATURES = {
    "mongodb": {
        "name": "MongoDB",
        "keys": ["mongo", "mongoose", "mongodb", "pymongo"],
        "exporter": "percona/mongodb_exporter",
        "exporter_desc": "Percona MongoDB Exporter",
    },
    "postgresql": {
        "name": "PostgreSQL",
        "keys": ["postgres", "psycopg", "pgx", "pg_hba", "npgsql", "postgresql", "asyncpg", '"pg"'],
        "exporter": "prometheuscommunity/postgres-exporter",
        "exporter_desc": "PostgreSQL Server Exporter",
    },
    "mysql": {
        "name": "MySQL",
        "keys": ["mysql", "pymysql", "mysql2", "mysqlclient"],
        "exporter": "prom/mysqld-exporter",
        "exporter_desc": "MySQL Server Exporter",
    },
    "mariadb": {
        "name": "MariaDB",
        "keys": ["mariadb"],
        "exporter": "prom/mysqld-exporter",
        "exporter_desc": "MySQL / MariaDB Exporter",
    },
    "redis": {
        "name": "Redis",
        "keys": ["redis", "ioredis", "redis-py", "go-redis"],
        "exporter": "oliver006/redis_exporter",
        "exporter_desc": "Redis Prometheus Exporter",
    },
    "sqlite": {
        "name": "SQLite",
        "keys": ["sqlite", "sqlite3", "better-sqlite3", "rusqlite"],
        "exporter": None,
        "exporter_desc": "Embedded (monitored via app metrics)",
    },
    "cassandra": {
        "name": "Cassandra",
        "keys": ["cassandra", "datastax"],
        "exporter": "criteo/cassandra_exporter",
        "exporter_desc": "Cassandra JMX Exporter",
    },
    "dynamodb": {
        "name": "DynamoDB",
        "keys": ["dynamodb", "@aws-sdk/client-dynamodb"],
        "exporter": "prom/cloudwatch-exporter",
        "exporter_desc": "AWS CloudWatch Exporter",
    },
    "neo4j": {
        "name": "Neo4j",
        "keys": ["neo4j"],
        "exporter": None,
        "exporter_desc": "Neo4j Prometheus Endpoint (:2004/metrics)",
    },
    "mssql": {
        "name": "Microsoft SQL Server",
        "keys": ["mssql", "sqlclient", "sqlserver"],
        "exporter": "burnettk/sqlserver_exporter",
        "exporter_desc": "Microsoft SQL Server Exporter",
    },
    "rabbitmq": {
        "name": "RabbitMQ",
        "keys": ["rabbitmq", "amqp", "pika"],
        "exporter": "kbudde/rabbitmq-exporter",
        "exporter_desc": "RabbitMQ Prometheus Exporter",
    },
}

SUBDIRECTORY_CANDIDATES = ["backend", "server", "api", "app", "src", "."]


def safe_read_text(path: Path, max_bytes: int = 500_000) -> str:
    """Safely read text file, ignoring binaries and handling exceptions gracefully."""
    if not path.is_file() or path.suffix.lower() in BINARY_EXTENSIONS:
        return ""
    try:
        with open(path, "r", encoding="utf-8-sig", errors="ignore") as f:
            return f.read(max_bytes)
    except Exception:
        return ""


def load_env_dict(env_path: Path) -> Dict[str, str]:
    """Parse .env file strictly for non-secret port resolution."""
    env: Dict[str, str] = {}
    if not env_path.is_file():
        return env
    text = safe_read_text(env_path)
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip()
        if key in {"BACKEND_PORT", "SERVER_PORT", "APP_PORT", "PORT", "HOST_PORT"}:
            env[key] = v.strip().strip("'\"")
    return env


def resolve_env_variable(val_str: str, env_vars: Dict[str, str]) -> str:
    """Resolve ${VAR:-default} or ${VAR} in string using env_vars."""
    def repl(match):
        var_name = match.group(1)
        default_val = match.group(2) if match.group(2) is not None else ""
        return env_vars.get(var_name, default_val)
    return re.sub(r"\$\{([A-Za-z0-9_]+)(?::-([^}]*))?\}", repl, val_str)


def detect_port_from_env(env_path: Path) -> Optional[int]:
    """Parse .env prioritizing BACKEND_PORT over HOST_PORT or generic PORT."""
    env = load_env_dict(env_path)
    for key in ["BACKEND_PORT", "SERVER_PORT", "APP_PORT", "PORT", "HOST_PORT"]:
        if key in env:
            try:
                p = int(env[key])
                if 1000 <= p <= 65535 and p not in (80, 443, 3000, 9090, 8080):
                    return p
            except ValueError:
                continue
    return None


def detect_port_from_docker_inspect(project_dir: Path) -> Optional[Tuple[int, str]]:
    """Query live Docker daemon to see if a container for this project is running and exposed."""
    try:
        res = subprocess.run(
            ["docker", "compose", "ps", "--format", "json"],
            cwd=str(project_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=4,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            output = res.stdout.decode("utf-8", errors="ignore").strip()
            containers = []
            for line in output.splitlines():
                line = line.strip()
                if line:
                    try:
                        parsed = json.loads(line)
                        if isinstance(parsed, list):
                            containers.extend(parsed)
                        elif isinstance(parsed, dict):
                            containers.append(parsed)
                    except json.JSONDecodeError:
                        pass
            for c in containers:
                svc = str(c.get("Service", "")).lower()
                name = str(c.get("Name", ""))
                publishers = c.get("Publishers") or []
                if svc in ("backend", "api", "server", "web", "app") or any(k in name for k in ("backend", "server", "api", "app")):
                    for pub in publishers:
                        pub_port = pub.get("PublishedPort")
                        if pub_port and 1000 <= int(pub_port) <= 65535 and int(pub_port) not in (80, 443, 3000, 9090, 8080):
                            return int(pub_port), name
    except Exception:
        pass
    return None


def detect_port_from_compose(project_dir: Path, env_vars: Dict[str, str]) -> Optional[int]:
    """Parse docker-compose.yml with YAML structure and env interpolation."""
    for name in ["docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"]:
        compose_file = project_dir / name
        if not compose_file.is_file():
            continue

        text = safe_read_text(compose_file)
        if not text:
            continue

        if HAS_YAML:
            try:
                data = yaml.safe_load(text)
                if isinstance(data, dict) and isinstance(data.get("services"), dict):
                    services = data["services"]
                    priority_keys = ["backend", "api", "server", "web", "app"]
                    db_keys = {"db", "postgres", "postgresql", "mysql", "mariadb", "mongo", "mongodb", "redis"}
                    all_keys = (
                        [k for k in priority_keys if k in services]
                        + [k for k in services if k not in priority_keys and k.lower() not in db_keys]
                    )

                    for svc_name in all_keys:
                        svc_data = services.get(svc_name)
                        if not isinstance(svc_data, dict):
                            continue
                        ports = svc_data.get("ports", [])
                        if isinstance(ports, list):
                            for p_entry in ports:
                                resolved = resolve_env_variable(str(p_entry), env_vars)
                                m = re.search(r"[\"']?(\d{4,5}):(\d{2,5})[\"']?", resolved)
                                if m:
                                    host_p = int(m.group(1))
                                    if 1000 <= host_p <= 65535 and host_p not in (80, 443, 3000, 9090):
                                        return host_p
            except Exception:
                pass

        resolved_text = resolve_env_variable(text, env_vars)
        for m in re.finditer(r"[\"']?(\d{4,5}):(?:\d{2,5})[\"']?", resolved_text):
            val = int(m.group(1))
            if 1000 <= val <= 65535 and val not in (80, 443, 3000, 9090, 8080):
                return val

    return None


def detect_port_from_code(files: List[Path]) -> Optional[int]:
    """Search code/config files for listen or server port declarations."""
    patterns = [
        r"server\.port\s*[:=]\s*(\d{4,5})",
        r"Environment\.GetEnvironmentVariable\([\"']PORT[\"']\)\s*\?\?\s*[\"'](\d{4,5})[\"']",
        r"System\.getenv\([\"']PORT[\"']\).*?\?:\s*(\d{4,5})",
        r"ENV\[[\"']PORT[\"']\]\s*\|\|\s*(\d{4,5})",
        r"(?:PORT|port)\s*(?:\|\||\?\?|\?:|=)\s*[\"']?(\d{4,5})[\"']?",
        r"(?:PORT|port|localhost:)\s*[:=]?\s*[\"'`]?(\d{4,5})[\"'`]?",
        r"\.(?:listen|Run)\s*\(\s*[\"']?:?(\d{4,5})",
        r"ListenAndServe\s*\(\s*[\"']?:?(\d{4,5})",
        r"HttpServer\.create\s*\(\s*InetSocketAddress\s*\(\s*(?:[^,\)]*,\s*)?(\d{4,5})",
        r"port\s*=\s*(\d{4,5})",
        r'":(\d{4,5})"',
    ]
    for file_path in files:
        if not file_path or not file_path.is_file():
            continue
        text = safe_read_text(file_path)
        for pat in patterns:
            m = re.search(pat, text)
            if m:
                val = int(m.group(1))
                if 1000 <= val <= 65535 and val not in (80, 443, 3000, 9090):
                    return val
    return None


def find_backend_directory(project_dir: Path) -> Path:
    """Locate backend directory across standard and monorepo conventions."""
    for sub in ["backend", "server", "api", "app", "src"]:
        p = project_dir / sub
        if p.is_dir():
            if (
                any(p.glob("package.json")) or any(p.glob("*.py")) or any(p.glob("go.mod"))
                or any(p.glob("pom.xml")) or any(p.glob("composer.json")) or any(p.glob("*.php"))
                or any(p.glob("Cargo.toml")) or any(p.glob("*.csproj")) or any(p.glob("Gemfile"))
                or any(p.glob("build.gradle*"))
            ):
                return p
    return project_dir


def detect_database(project_dir: Path, backend_dir: Path) -> Dict[str, Optional[str]]:
    """Scan dependency manifests, compose files, and DB directories (never README prose)."""
    scanned_text = ""
    candidate_files = [
        project_dir / "docker-compose.yml",
        project_dir / "docker-compose.yaml",
        project_dir / "compose.yml",
        project_dir / "compose.yaml",
        backend_dir / "package.json",
        backend_dir / "requirements.txt",
        backend_dir / "pyproject.toml",
        backend_dir / "go.mod",
        backend_dir / "pom.xml",
        backend_dir / "build.gradle",
        backend_dir / "build.gradle.kts",
        backend_dir / "Cargo.toml",
        backend_dir / "Gemfile",
        backend_dir / "composer.json",
    ]
    candidate_files.extend(list(backend_dir.glob("*.csproj")))
    candidate_files.extend(list(project_dir.glob("database/*")))
    candidate_files.extend(list(project_dir.glob("database/**/*")))

    for f in candidate_files:
        if f.is_file():
            scanned_text += " " + safe_read_text(f).lower()

    # Check bounded depth for sqlite files while skipping .venv/prom-grafana
    for root, dirs, files in os.walk(project_dir):
        dirs[:] = [
            d for d in dirs
            if d.lower() not in SKIP_DIRS and not d.lower().startswith(SKIP_DIR_PREFIXES)
        ]
        if any(name.lower().endswith((".db", ".sqlite", ".sqlite3")) for name in files):
            scanned_text += " sqlite"
            break

    for _, db_info in DATABASE_SIGNATURES.items():
        if any(k in scanned_text for k in db_info["keys"]):
            return {
                "name": db_info["name"],
                "exporter": db_info["exporter"],
                "exporter_desc": db_info["exporter_desc"],
            }

    return {"name": "None", "exporter": None, "exporter_desc": None}


def sanitize_short_name(name: str) -> str:
    """Sanitize directory or project name to clean DNS/Prometheus job label."""
    cleaned = re.sub(r"^\d+[-_]", "", name).lower().replace("_", "-")
    cleaned = re.sub(r"[^a-z0-9-]", "-", cleaned)
    cleaned = re.sub(r"-+", "-", cleaned).strip("-")
    if cleaned.isdigit() or not cleaned:
        cleaned = f"app-{cleaned}" if cleaned else "app"
    return cleaned


def _detect_native_metrics_in_code(entry_text: str, dep_text: str = "") -> bool:
    """Require actual metrics route/library usage, not merely comments or marker text."""
    if any(pat in entry_text for pat in (
        'app.get("/metrics"',
        "app.get('/metrics'",
        'app.mount("/metrics"',
        "app.mount('/metrics'",
        '@app.route("/metrics"',
        "@app.route('/metrics'",
        'http.Handle("/metrics"',
        'http.HandleFunc("/metrics"',
        "promhttp.Handler",
        "make_asgi_app(",
        "monitoring.init_monitoring(",
        "monitoring.metricsEndpoint",
    )):
        return True
    if "spring-boot-starter-actuator" in dep_text and "micrometer-registry-prometheus" in dep_text:
        return True
    return False


def detect_project(project_dir: Path, port_override: Optional[int] = None) -> Dict[str, Any]:
    """Detect project stack, language(s), database, port, and confidence with .monitoring.yml overrides."""
    project_dir = project_dir.resolve()
    name = project_dir.name
    backend_dir = find_backend_directory(project_dir)
    short_name = sanitize_short_name(name)
    env_vars = load_env_dict(project_dir / ".env")
    override = load_monitoring_override(project_dir)

    evidence: List[str] = []
    confidence = "HIGH"

    live_container_info = detect_port_from_docker_inspect(project_dir)
    container_name = live_container_info[1] if live_container_info else None

    info: Dict[str, Any] = {
        "path": project_dir,
        "name": name,
        "short_name": short_name,
        "backend_dir": backend_dir,
        "language": "Unknown",
        "all_languages": [],
        "framework": "Unknown",
        "all_frameworks": [],
        "entry_file": None,
        "dependency_file": None,
        "database": "None",
        "db_exporter": None,
        "db_exporter_desc": None,
        "port": 8000,
        "is_containerized": (
            (project_dir / "docker-compose.yml").is_file()
            or (project_dir / "compose.yml").is_file()
            or (project_dir / "Dockerfile").is_file()
            or bool(live_container_info)
        ),
        "container_name": container_name,
        "has_native_metrics": False,
        "health_endpoint": "/api/health",
        "metrics_path": "/metrics",
        "metrics_library": "Universal Blackbox HTTP Prober",
        "install_command": "Use `monitoring_cli.py project apply` to generate adapter guides",
        "confidence": confidence,
        "evidence": evidence,
        "override_file_used": bool(override),
    }

    # 1. Detect Database
    db_res = detect_database(project_dir, backend_dir)
    info["database"] = db_res["name"]
    info["db_exporter"] = db_res["exporter"]
    info["db_exporter_desc"] = db_res["exporter_desc"]
    if db_res["name"] != "None":
        evidence.append(f"Database: {db_res['name']}")

    # 2. Multi-signal stack collection (instead of first-match if/elif hiding Python behind React/Node)
    detected_stacks: List[Dict[str, Any]] = []

    # Python signal
    has_py_manifest = (backend_dir / "requirements.txt").is_file() or (backend_dir / "pyproject.toml").is_file()
    has_py_files = any(backend_dir.glob("*.py")) or any(project_dir.glob("manage.py"))
    if has_py_manifest or has_py_files:
        dep_file = backend_dir / "requirements.txt" if (backend_dir / "requirements.txt").is_file() else (
            backend_dir / "pyproject.toml" if (backend_dir / "pyproject.toml").is_file() else None
        )
        req_text = safe_read_text(dep_file) if dep_file else ""
        if (project_dir / "manage.py").is_file() or "django" in req_text.lower():
            fw = "Django"
            wsgi = list(project_dir.glob("**/wsgi.py"))
            entry = wsgi[0] if wsgi else (project_dir / "manage.py")
        else:
            candidates = [backend_dir / "server.py", backend_dir / "app.py", backend_dir / "main.py"]
            entry = next((c for c in candidates if c.is_file()), None)
            if not entry:
                py_files = list(backend_dir.glob("*.py"))
                entry = py_files[0] if py_files else backend_dir / "app.py"
            code = safe_read_text(entry)
            if "streamlit" in req_text.lower() or re.search(r"^\s*(?:import|from)\s+streamlit\b", code, re.M):
                fw = "Streamlit"
            elif re.search(r"^\s*(?:import|from)\s+fastapi\b|\bFastAPI\s*\(", code, re.M) or "fastapi" in req_text.lower():
                fw = "FastAPI"
            elif re.search(r"^\s*(?:import|from)\s+flask\b|\bFlask\s*\(", code, re.M) or "flask" in req_text.lower():
                fw = "Flask"
            else:
                fw = "Standard HTTP"
        detected_stacks.append({
            "language": "Python",
            "framework": fw,
            "entry_file": entry,
            "dependency_file": dep_file,
            "metrics_library": "prometheus-client",
            "install_command": "pip install prometheus-client",
            "is_frontend_only": False,
        })

    # Node.js / TypeScript signal
    pkg_json = backend_dir / "package.json"
    if pkg_json.is_file():
        pkg: Dict[str, Any] = {}
        try:
            pkg = json.loads(safe_read_text(pkg_json) or "{}")
        except Exception:
            pkg = {}
        deps = {**pkg.get("dependencies", {}), **pkg.get("devDependencies", {})}
        is_ts = (backend_dir / "tsconfig.json").exists() or any(backend_dir.glob("src/*.ts")) or any(backend_dir.glob("*.ts"))
        lang_name = "TypeScript" if is_ts else "Node.js"
        frontend_only = False
        if "@nestjs/core" in deps:
            fw = "NestJS"
        elif "next" in deps:
            fw = "Next.js"
        elif "express" in deps:
            fw = "Express.js"
        elif "fastify" in deps:
            fw = "Fastify"
        elif "koa" in deps:
            fw = "Koa"
        elif "react" in deps or "vue" in deps or "vite" in deps:
            fw = "Frontend App"
            frontend_only = True
        else:
            fw = "Standard HTTP"
        if is_ts:
            cands = list(backend_dir.glob("src/server.ts")) or list(backend_dir.glob("src/main.ts")) or list(backend_dir.glob("src/index.ts")) or list(backend_dir.glob("server.ts")) or list(backend_dir.glob("main.ts"))
            entry = cands[0] if cands else backend_dir / "src/server.ts"
        else:
            main_val = pkg.get("main", "server.js")
            cands = [backend_dir / main_val, backend_dir / "server.js", backend_dir / "index.js", backend_dir / "app.js"]
            entry = next((c for c in cands if c.is_file()), backend_dir / "server.js")
        detected_stacks.append({
            "language": lang_name,
            "framework": fw,
            "entry_file": entry,
            "dependency_file": pkg_json,
            "metrics_library": "prom-client",
            "install_command": "npm install prom-client",
            "is_frontend_only": frontend_only,
        })

    # Go signal
    if (backend_dir / "go.mod").is_file() or any(backend_dir.glob("*.go")):
        dep_file = backend_dir / "go.mod" if (backend_dir / "go.mod").is_file() else None
        go_files = list(backend_dir.glob("*.go"))
        entry = backend_dir / "main.go" if (backend_dir / "main.go").is_file() else (go_files[0] if go_files else backend_dir / "main.go")
        code = safe_read_text(entry)
        if "gin-gonic" in code:
            fw = "Gin"
        elif "gofiber" in code:
            fw = "Fiber"
        else:
            fw = "net/http"
        detected_stacks.append({
            "language": "Go",
            "framework": fw,
            "entry_file": entry,
            "dependency_file": dep_file,
            "metrics_library": "prometheus/client_golang",
            "install_command": "go get github.com/prometheus/client_golang/prometheus",
            "is_frontend_only": False,
        })

    # Kotlin signal
    if any(backend_dir.glob("**/*.kt")) or ((backend_dir / "build.gradle.kts").is_file() and "kotlin" in safe_read_text(backend_dir / "build.gradle.kts").lower()):
        dep_file = backend_dir / "build.gradle.kts" if (backend_dir / "build.gradle.kts").is_file() else backend_dir / "build.gradle"
        kt_files = list(backend_dir.glob("**/Application.kt")) or list(backend_dir.glob("**/*.kt"))
        entry = kt_files[0] if kt_files else dep_file
        bg_text = safe_read_text(dep_file) if dep_file else ""
        if "ktor" in bg_text.lower():
            fw = "Ktor"
        elif "spring" in bg_text.lower():
            fw = "Spring Boot (Kotlin)"
        else:
            fw = "Kotlin HTTP Server"
        detected_stacks.append({
            "language": "Kotlin",
            "framework": fw,
            "entry_file": entry,
            "dependency_file": dep_file,
            "metrics_library": "micrometer-registry-prometheus",
            "install_command": "Add micrometer-registry-prometheus to build.gradle.kts",
            "is_frontend_only": False,
        })

    # Java signal
    if (backend_dir / "pom.xml").is_file() or (backend_dir / "build.gradle").is_file():
        is_gradle = (backend_dir / "build.gradle").is_file()
        dep_file = backend_dir / "build.gradle" if is_gradle else backend_dir / "pom.xml"
        java_files = list(backend_dir.glob("**/Application.java")) or list(backend_dir.glob("**/*Application.java"))
        entry = java_files[0] if java_files else dep_file
        dep_text = safe_read_text(dep_file)
        has_act = "spring-boot-starter-actuator" in dep_text and "micrometer-registry-prometheus" in dep_text
        detected_stacks.append({
            "language": "Java",
            "framework": "Spring Boot",
            "entry_file": entry,
            "dependency_file": dep_file,
            "metrics_library": "Micrometer Prometheus Registry" if has_act else "Universal Blackbox HTTP Prober",
            "install_command": "Already configured" if has_act else "Add spring-boot-starter-actuator + micrometer-registry-prometheus",
            "is_frontend_only": False,
        })

    # Rust, PHP, C#, Ruby
    if (backend_dir / "Cargo.toml").is_file():
        cargo_text = safe_read_text(backend_dir / "Cargo.toml")
        fw = "Axum" if "axum" in cargo_text else ("Actix-web" if "actix-web" in cargo_text else "Rust Web Server")
        detected_stacks.append({
            "language": "Rust", "framework": fw, "entry_file": backend_dir / "src/main.rs",
            "dependency_file": backend_dir / "Cargo.toml", "metrics_library": "prometheus crate",
            "install_command": "cargo add prometheus", "is_frontend_only": False,
        })
    if (backend_dir / "composer.json").is_file() or any(backend_dir.glob("**/*.php")):
        comp_file = backend_dir / "composer.json" if (backend_dir / "composer.json").is_file() else None
        comp_text = safe_read_text(comp_file) if comp_file else ""
        fw = "Laravel" if "laravel" in comp_text else ("Symfony" if "symfony" in comp_text else "Vanilla / Apache")
        cands = [backend_dir / "public/index.php", backend_dir / "index.php"]
        entry = next((c for c in cands if c.is_file()), backend_dir / "index.php")
        detected_stacks.append({
            "language": "PHP", "framework": fw, "entry_file": entry,
            "dependency_file": comp_file, "metrics_library": "OpenTelemetry PHP / PromPHP",
            "install_command": "composer require promphp/prometheus_client_php", "is_frontend_only": False,
        })
    if any(backend_dir.glob("*.csproj")):
        csproj = list(backend_dir.glob("*.csproj"))[0]
        detected_stacks.append({
            "language": "C#", "framework": "ASP.NET Core", "entry_file": backend_dir / "Program.cs",
            "dependency_file": csproj, "metrics_library": "prometheus-net.AspNetCore",
            "install_command": "dotnet add package prometheus-net.AspNetCore", "is_frontend_only": False,
        })
    if (backend_dir / "Gemfile").is_file():
        gem_text = safe_read_text(backend_dir / "Gemfile")
        fw = "Ruby on Rails" if "rails" in gem_text else "Sinatra"
        entry = backend_dir / ("config/environment.rb" if "rails" in gem_text else "app.rb")
        detected_stacks.append({
            "language": "Ruby", "framework": fw, "entry_file": entry,
            "dependency_file": backend_dir / "Gemfile", "metrics_library": "prometheus-client",
            "install_command": "gem install prometheus-client", "is_frontend_only": False,
        })

    if detected_stacks:
        dockerfile_text = safe_read_text(project_dir / "Dockerfile").lower() if (project_dir / "Dockerfile").is_file() else ""

        def _stack_score(s: Dict[str, Any]) -> Tuple[int, int]:
            score = 100 if not s["is_frontend_only"] else 0
            if s.get("dependency_file") and Path(s["dependency_file"]).is_file():
                score += 40
            if s["framework"] not in {"Standard HTTP", "Frontend App", "Vanilla / Apache"}:
                score += 30
            ef = s.get("entry_file")
            if ef and Path(ef).is_file():
                score += 15
                if Path(ef).stem in {"server", "app", "main", "index", "wsgi", "manage", "program"}:
                    score += 15
            if dockerfile_text:
                lang_low = s["language"].lower()
                if lang_low in {"node.js", "typescript", "javascript"} and re.search(r"from\s+node\b|\bnpm\s+start\b|\bnode\s+", dockerfile_text):
                    score += 30
                elif lang_low == "python" and re.search(r"from\s+python\b|\buvicorn\b|\bgunicorn\b|\bflask\b|\bstreamlit\b", dockerfile_text):
                    score += 30
                elif lang_low == "go" and re.search(r"from\s+golang\b|\bgo\s+build\b", dockerfile_text):
                    score += 30
                elif lang_low in {"java", "kotlin"} and re.search(r"openjdk|temurin|maven|gradle", dockerfile_text):
                    score += 30
            return (score, 1 if s.get("dependency_file") else 0)

        primary = max(detected_stacks, key=_stack_score)
        info["language"] = primary["language"]
        info["framework"] = primary["framework"]
        info["entry_file"] = primary["entry_file"]
        info["dependency_file"] = primary["dependency_file"]
        info["metrics_library"] = primary["metrics_library"]
        info["install_command"] = primary["install_command"]
        info["all_languages"] = sorted({s["language"] for s in detected_stacks})
        info["all_frameworks"] = sorted({s["framework"] for s in detected_stacks})
        evidence.append(f"Detected {info['language']} ({info['framework']})")
        if len(info["all_languages"]) > 1:
            evidence.append(f"Additional languages detected: {', '.join(info['all_languages'])}")

    # Java Spring route & actuator checks
    if info["language"] == "Java" and info["dependency_file"]:
        dep_text = safe_read_text(info["dependency_file"])
        if "spring-boot-starter-actuator" in dep_text and "micrometer-registry-prometheus" in dep_text:
            info["has_native_metrics"] = True
            info["metrics_path"] = "/actuator/prometheus"
        for ctrl_file in backend_dir.glob("**/*Controller.java"):
            ctrl_text = safe_read_text(ctrl_file)
            m = re.search(r"@(?:RequestMapping|GetMapping)\s*\(\s*(?:value\s*=\s*)?[\"']([^\"']+)[\"']", ctrl_text)
            if m:
                info["health_endpoint"] = m.group(1)
                evidence.append(f"Discovered endpoint {info['health_endpoint']} from {ctrl_file.name}")
                break

    # Verify native metrics strictly via route/library usage
    if info["entry_file"] and Path(info["entry_file"]).is_file():
        entry_text = safe_read_text(Path(info["entry_file"]))
        dep_text = safe_read_text(info["dependency_file"]) if info["dependency_file"] else ""
        if _detect_native_metrics_in_code(entry_text, dep_text):
            info["has_native_metrics"] = True
            evidence.append("Verified metrics route/library hook in entry file")

    # 3. Port Resolution Pipeline
    if override.get("port"):
        try:
            info["port"] = int(override["port"])
            evidence.append(f"Port {info['port']} loaded from .monitoring.yml override")
        except (TypeError, ValueError):
            pass
    elif port_override:
        info["port"] = port_override
        evidence.append(f"Port {port_override} overridden via CLI flag")
    elif live_container_info:
        info["port"] = live_container_info[0]
        evidence.append(f"Port {info['port']} verified from live Docker container ({container_name})")
    else:
        env_port = detect_port_from_env(project_dir / ".env")
        if env_port:
            info["port"] = env_port
            evidence.append(f"Port {env_port} discovered from .env file")
        else:
            compose_port = detect_port_from_compose(project_dir, env_vars)
            if compose_port:
                info["port"] = compose_port
                evidence.append(f"Port {compose_port} discovered from docker-compose.yml")
            else:
                candidates = [
                    info["entry_file"],
                    backend_dir / "src/main/resources/application.properties",
                    backend_dir / "src/main/resources/application.yml",
                    backend_dir / "application.properties",
                    backend_dir / "application.yml",
                ]
                for cfg in list(backend_dir.glob("**/application.properties")) + list(backend_dir.glob("**/application.yml")):
                    if cfg.is_file() and cfg not in candidates:
                        candidates.append(cfg)
                code_port = detect_port_from_code([c for c in candidates if c])
                if code_port:
                    info["port"] = code_port
                    evidence.append(f"Port {code_port} extracted from application code")
                else:
                    info["port"] = 8000
                    info["confidence"] = "LOW"
                    evidence.append("Defaulted to 8000 (no explicit port found)")

    # Apply remaining .monitoring.yml overrides
    if override:
        if override.get("project_id"):
            info["short_name"] = sanitize_short_name(str(override["project_id"]))
        if override.get("metrics_path"):
            info["metrics_path"] = str(override["metrics_path"])
        if override.get("health_endpoint"):
            info["health_endpoint"] = str(override["health_endpoint"])

    info["scrape_mode"] = "native" if info["has_native_metrics"] else "blackbox"
    return info
