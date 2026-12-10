"""Project scanner with multi-signal detection, evidence, confidence scoring, and .monitoring.yml overrides."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

try:
    import yaml
    HAS_YAML = True
except ImportError:
    yaml = None
    HAS_YAML = False

SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "vendor", "venv", ".venv",
    "env", "__pycache__", "dist", "build", "target", "bin", "obj",
    ".next", ".nuxt", ".terraform", ".idea", ".vscode", "coverage",
    # The platform's own monitoring implementation is not application source.
    "prom-grafana",
}
SKIP_DIR_PREFIXES = (
    "prom-grafana-backup-",
    "prom-grafana-before-",
    "universal-monitoring-builder-",
)
SKIP_NAMES = {
    ".env", "credentials", "secrets.yaml", "secrets.yml", "id_rsa", "id_ed25519",
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "Pipfile.lock",
    "Cargo.lock", "composer.lock", "Gemfile.lock",
}
MAX_FILES = 10000
MAX_READ_BYTES = 512 * 1024

LANG_BY_SUFFIX = {
    ".py": "python", ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".ts": "typescript", ".tsx": "typescript", ".jsx": "javascript",
    ".java": "java", ".cs": "csharp", ".go": "go", ".php": "php",
    ".rb": "ruby", ".rs": "rust", ".kt": "kotlin", ".kts": "kotlin",
    ".swift": "swift", ".dart": "dart", ".scala": "scala", ".ex": "elixir",
    ".exs": "elixir", ".hs": "haskell", ".pl": "perl", ".c": "c", ".h": "c",
    ".cc": "cpp", ".cpp": "cpp", ".cxx": "cpp", ".hpp": "cpp", ".r": "r",
}

MANIFEST_NAMES = {
    "package.json", "requirements.txt", "pyproject.toml", "pipfile", "go.mod",
    "pom.xml", "build.gradle", "build.gradle.kts", "cargo.toml", "composer.json",
    "gemfile", "dockerfile", "docker-compose.yml", "docker-compose.yaml",
    "compose.yml", "compose.yaml", "global.json", "docker-compose.override.yml",
}

FRAMEWORK_MANIFESTS = {
    "fastapi": ("fastapi", "FastAPI"), "flask": ("flask", "Flask"),
    "django": ("django", "Django"), "express": ("express", "Express"),
    "nestjs": ("@nestjs/", "NestJS"), "spring-boot": ("spring-boot", "Spring Boot"),
    "aspnet-core": ("Microsoft.AspNetCore", "ASP.NET Core"),
    "aspnet-sdk-web": ("Microsoft.NET.Sdk.Web", "ASP.NET Core"),
    "laravel": ("laravel/framework", "Laravel"), "symfony": ("symfony/", "Symfony"),
    "gin": ("github.com/gin-gonic/gin", "Gin"), "echo": ("github.com/labstack/echo", "Echo"),
    "fiber": ("github.com/gofiber/fiber", "Fiber"), "rails": ("rails", "Ruby on Rails"),
    "actix-web": ("actix-web", "Actix Web"), "axum": ("axum", "Axum"),
}

FRAMEWORK_SOURCE_PATTERNS = {
    "FastAPI": r"(?im)^\s*(?:from\s+fastapi\s+import|import\s+fastapi)\b",
    "Flask": r"(?im)^\s*(?:from\s+flask\s+import|import\s+flask)\b",
    "Django": r"(?im)^\s*(?:from\s+django\b|import\s+django\b)",
    "Express": r"(?im)^\s*(?:(?:const|let|var)\s+\w+\s*=\s*require\s*\(\s*['\"]express['\"]|import\s+.+\s+from\s+['\"]express['\"])",
    "NestJS": r"(?im)^\s*import\s+.+@nestjs/",
    "Spring Boot": r"(?im)^\s*import\s+org\.springframework\.boot\b",
    "ASP.NET Core": r"(?im)^\s*using\s+Microsoft\.AspNetCore\b",
    "Laravel": r"(?im)^\s*use\s+Illuminate\\Foundation\\Application\b",
    "Ruby on Rails": r"(?im)^\s*(?:require ['\"]rails['\"]|class\s+\w+\s*<\s*ActionController::Base)",
    "Gin": r"(?im)^\s*['\"]github\.com/gin-gonic/gin['\"]",
    "Echo": r"(?im)^\s*['\"]github\.com/labstack/echo(?:/v\d+)?['\"]",
    "Fiber": r"(?im)^\s*['\"]github\.com/gofiber/fiber(?:/v\d+)?['\"]",
    "Actix Web": r"(?im)^\s*use\s+actix_web::",
    "Axum": r"(?im)^\s*use\s+axum(?:::|\s*;)",
}

DB_MANIFEST_PATTERNS = {
    "postgresql": ("postgresql", "postgres", "psycopg", "asyncpg", "pgx", "postgres-exporter", '"pg"'),
    "mysql": ("mysql", "mysqld", "mysql2", "pymysql", "mysqlclient"),
    "mariadb": ("mariadb",),
    "mongodb": ("mongodb", "pymongo", "mongoose", "mongo-driver"),
    "redis": ("redis", "ioredis", "redis-py", "go-redis"),
    "sqlite": ("sqlite", "sqlite3", "better-sqlite3", "rusqlite"),
    "sql-server": ("sqlserver", "mssql", "Microsoft.Data.SqlClient", "System.Data.SqlClient"),
    "oracle": ("oracle", "oracledb", "ojdbc"),
    "neo4j": ("neo4j",), "cassandra": ("cassandra",),
    "dynamodb": ("dynamodb", "@aws-sdk/client-dynamodb"),
    "clickhouse": ("clickhouse",), "elasticsearch": ("elasticsearch", "opensearch"),
    "influxdb": ("influxdb",), "cockroachdb": ("cockroachdb", "cockroach-go"),
    "timescaledb": ("timescaledb",), "memcached": ("memcached",),
    "couchdb": ("couchdb",), "couchbase": ("couchbase",),
}

DB_SOURCE_PATTERNS = {
    "postgresql": r"(?im)^\s*(?:(?:from|import)\s+(?:psycopg2?|asyncpg)\b|import\s+org\.postgresql\b|['\"](?:github\.com/jackc/pgx|github\.com/lib/pq)[^'\"]*['\"])",
    "mysql": r"(?im)^\s*(?:(?:from|import)\s+(?:pymysql|mysql)\b|import\s+com\.mysql\.cj\b|['\"](?:github\.com/go-sql-driver/mysql)[^'\"]*['\"]|(?:const|let|var)\s+\w+\s*=\s*require\s*\(\s*['\"]mysql2?['\"])",
    "mariadb": r"(?im)^\s*(?:import\s+org\.mariadb\b|from\s+mariadb\b)",
    "mongodb": r"(?im)^\s*(?:(?:from|import)\s+pymongo\b|import\s+com\.mongodb\b|(?:const|let|var)\s+\w+\s*=\s*require\s*\(\s*['\"](?:mongodb|mongoose)['\"])",
    "redis": r"(?im)^\s*(?:(?:from|import)\s+redis\b|import\s+redis\.clients\b|(?:const|let|var)\s+\w+\s*=\s*require\s*\(\s*['\"]ioredis['\"])",
    "sqlite": r"(?im)^\s*(?:from\s+sqlite3\s+import|import\s+sqlite3\b|import\s+org\.sqlite\b|use\s+rusqlite::)",
    "sql-server": r"(?im)^\s*(?:using\s+Microsoft\.Data\.SqlClient|using\s+System\.Data\.SqlClient|import\s+com\.microsoft\.sqlserver)|Microsoft\.EntityFrameworkCore\.SqlServer|mssql-jdbc",
    "oracle": r"(?im)^\s*(?:import\s+oracledb\b|import\s+cx_Oracle\b|import\s+oracle\.jdbc)",
    "neo4j": r"(?im)^\s*(?:from\s+neo4j\s+import|import\s+org\.neo4j\b|import\s+neo4j\b)",
    "cassandra": r"(?im)^\s*(?:from\s+cassandra\b|import\s+com\.datastax)",
    "dynamodb": r"(?im)^\s*(?:import\s+boto3\b|import\s+software\.amazon\.awssdk\.services\.dynamodb)",
    "clickhouse": r"(?im)^\s*(?:import\s+clickhouse_connect|from\s+clickhouse_driver\b)",
    "elasticsearch": r"(?im)^\s*(?:from\s+elasticsearch\s+import|import\s+elasticsearch\b|import\s+opensearchpy\b)",
    "influxdb": r"(?i)\b(?:influxdb|com\.influxdb)\b",
    "cockroachdb": r"(?i)github\.com/cockroachdb/",
    "memcached": r"(?i)\b(?:pymemcache|pylibmc|memcache|memcached)\b",
    "couchdb": r"(?i)\b(?:couchdb|nano)\b",
    "couchbase": r"(?i)\bcouchbase\b",
}

# Conventional listen ports used ONLY when nothing in the project states a port.
# 3000 is deliberately absent: it collides with the Grafana host port in this stack.
FRAMEWORK_DEFAULT_PORTS = {
    "FastAPI": 8000, "Django": 8000, "Flask": 5000, "Laravel": 8000, "Symfony": 8000,
    "Spring Boot": 8080, "ASP.NET Core": 5000, "Gin": 8080, "Echo": 8080,
    "Actix Web": 8080, "Ruby on Rails": None, "Express": None, "NestJS": None, "Fiber": None,
}

COMPOSE_NAMES = {"docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"}
DB_IMAGE_HINTS = (
    "postgres", "mysql", "mariadb", "mongo", "redis", "memcached", "elasticsearch", "opensearch",
    "mssql", "sqlserver", "cassandra", "clickhouse", "influxdb", "couchdb", "neo4j", "rabbitmq",
    "prometheus", "grafana", "exporter", "adminer", "phpmyadmin", "mongo-express", "pgadmin", "kafka", "zookeeper",
)

# Extra listen-port signals found in application source / Dockerfiles / compose commands.
EXTRA_PORT_PATTERNS = (
    r"(?:os\.environ\.get|os\.getenv|environ\.get)\(\s*[\"'](?:PORT|APP_PORT|SERVER_PORT)[\"']\s*,\s*[\"']?(\d{4,5})",
    r"uvicorn\.run\([^)]*?port\s*=\s*(\d{4,5})",
    r"\.run\([^)]*?port\s*=\s*(\d{4,5})",
    r"(?:--port|--bind\s+[\w.\[\]:]*:|-p)[ =](\d{4,5})\b",
    r"--port[\"',\s]+(\d{4,5})",
    r"process\.env\.(?:PORT|APP_PORT)\s*(?:\|\||\?\?)\s*[\"']?(\d{4,5})",
    r"\bAddr\s*:\s*[\"'][^\"':]*:(\d{4,5})[\"']",
    r"UseUrls\(\s*[\"']https?://[^:\"']+:(\d{4,5})",
    r"\.Run\(\s*[\"']https?://[^:\"']+:(\d{4,5})",
    r"ASPNETCORE_URLS\s*[:=]\s*[\"']?https?://[^:\"'\s]+:(\d{4,5})",
)


def _compose_host_ports(content: str) -> List[int]:
    """Host ports of NON-database compose services, parsed from real YAML (inline and block lists)."""
    if not HAS_YAML or yaml is None:
        return []
    try:
        data = yaml.safe_load(content)
    except Exception:
        return []
    services = data.get("services") if isinstance(data, dict) else None
    if not isinstance(services, dict):
        return []
    found: List[int] = []
    for svc_name, svc in services.items():
        if not isinstance(svc, dict):
            continue
        marker = f"{svc_name} {svc.get('image', '')}".lower()
        if any(hint in marker for hint in DB_IMAGE_HINTS):
            continue
        for entry in svc.get("ports") or []:
            host = None
            if isinstance(entry, dict):
                host = entry.get("published")
            else:
                text = re.sub(r"\$\{[^}:]+:-([^}]*)\}", r"\1", str(entry).split("/")[0])
                pieces = text.split(":")
                if len(pieces) >= 2:
                    host = pieces[-2]
            try:
                port = int(str(host))
            except (TypeError, ValueError):
                continue
            if 1 <= port <= 65535:
                found.append(port)
    return found


def _env_example_hints(root: Path) -> Dict[str, Any]:
    """Read ONLY non-secret hints (DB engine names, listen ports) from .env.example-style templates."""
    hints: Dict[str, Any] = {"databases": set(), "ports": []}
    scheme_map = {
        "postgres": "postgresql", "postgresql": "postgresql", "pgsql": "postgresql", "mysql": "mysql",
        "mariadb": "mariadb", "mongodb": "mongodb", "redis": "redis", "sqlite": "sqlite", "sqlsrv": "sql-server",
        "mssql": "sql-server",
    }
    for name in (".env.example", ".env.sample", ".env.template", "example.env"):
        path = root / name
        if not path.is_file():
            continue
        for raw in _read_text(path).splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip().upper()
            value = value.strip().strip("'\"").lower()
            if key in {"DB_CONNECTION", "DATABASE_TYPE", "DB_TYPE", "DB_DRIVER"} and value in scheme_map:
                hints["databases"].add(scheme_map[value])
            elif key.endswith("DATABASE_URL") or key in {"DB_URL", "MONGO_URL", "MONGODB_URI", "REDIS_URL"}:
                scheme = value.split("://", 1)[0].split("+", 1)[0]
                if scheme in scheme_map:
                    hints["databases"].add(scheme_map[scheme])
            elif key in {"PORT", "APP_PORT", "SERVER_PORT", "BACKEND_PORT"}:
                try:
                    hints["ports"].append(int(value))
                except ValueError:
                    pass
    return hints


METRICS_LIBS = {
    "prometheus-client", "prometheus_client", "prom-client", "micrometer-registry-prometheus",
    "prometheus-net", "prometheus/client_golang", "promphp/prometheus_client_php",
    "prometheus-client-php", "prometheus_exporter", "opentelemetry", "@opentelemetry/",
}


def slugify(value: str) -> str:
    value = value.strip().lower()
    value = re.sub(r"[^a-z0-9]+", "-", value).strip("-")
    return value[:48] or "project"


def _walk_project(root: Path) -> Iterable[Path]:
    import os
    count = 0
    for current, dirs, files in os.walk(root):
        dirs[:] = sorted(
            d for d in dirs
            if d.lower() not in SKIP_DIRS
            and not d.startswith(".")
            and not d.lower().startswith(SKIP_DIR_PREFIXES)
        )
        for name in sorted(files):
            if name in SKIP_NAMES or name.lower().startswith(".env"):
                continue
            path = Path(current) / name
            if path.is_symlink():
                continue
            yield path
            count += 1
            if count >= MAX_FILES:
                return


def _read_text(path: Path) -> str:
    try:
        if path.stat().st_size > MAX_READ_BYTES:
            return ""
        return path.read_text(encoding="utf-8-sig", errors="ignore")
    except (OSError, UnicodeError):
        return ""


def load_monitoring_override(root: Path) -> Dict[str, Any]:
    """Load optional per-repo `.monitoring.yml` / `.monitoring.yaml` overrides safely."""
    for name in (".monitoring.yml", ".monitoring.yaml"):
        candidate = root / name
        if not candidate.is_file():
            continue
        text = _read_text(candidate)
        if not text:
            continue
        if HAS_YAML:
            try:
                loaded = yaml.safe_load(text)
                if isinstance(loaded, dict):
                    return loaded
            except Exception:
                pass
    return {}


def _as_list(val: Any) -> Optional[List[str]]:
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()]
    if isinstance(val, str) and val.strip():
        return [val.strip()]
    return None


def detect_project(root: Path, requested_id: str | None = None) -> dict:
    root = root.resolve()
    files = list(_walk_project(root))
    languages: set[str] = set()
    frameworks: set[str] = set()
    databases: set[str] = set()
    evidence: list[str] = []
    evidence_details: list[dict[str, str]] = []
    manifest_parts: list[str] = []
    source_parts: list[str] = []
    port_hints: list[str] = []
    port_sources: list[dict[str, str]] = []
    excluded_infra_ports = {27017, 5432, 3306, 6379, 9090, 3000, 9200, 11211, 1433, 1521, 5672, 9115, 9093}

    def add_port_hint(port_num: int, source: str, signal: str) -> None:
        if port_num in excluded_infra_ports:
            return
        if not (1 <= port_num <= 65535):
            return
        port_sources.append({"port": str(port_num), "source": source, "signal": signal})

    def add_evidence(category: str, value: str, source: str, signal: str) -> None:
        evidence_details.append({
            "category": category,
            "value": value,
            "source": source,
            "signal": signal,
        })

    # 1. Language detection from source suffixes and conventional manifests.
    seen_manifest_evidence: set[str] = set()
    for path in files:
        rel = path.relative_to(root).as_posix()
        language = LANG_BY_SUFFIX.get(path.suffix.lower())
        if language:
            languages.add(language)
        lower_name = path.name.lower()
        if lower_name == "package.json":
            languages.update({"javascript"})
            if any(p.suffix.lower() in {".ts", ".tsx"} for p in files) or any(p.name.lower() == "tsconfig.json" for p in files):
                languages.add("typescript")
            add_evidence("language", "javascript", rel, "package.json")
        elif lower_name in {"requirements.txt", "pyproject.toml", "pipfile"}:
            languages.add("python")
            add_evidence("language", "python", rel, lower_name)
        elif lower_name in {"pom.xml", "build.gradle"}:
            languages.add("java")
            add_evidence("language", "java", rel, lower_name)
        elif lower_name == "build.gradle.kts":
            languages.add("kotlin")
            add_evidence("language", "kotlin", rel, lower_name)
        elif lower_name == "go.mod":
            languages.add("go")
            add_evidence("language", "go", rel, lower_name)
        elif lower_name == "cargo.toml":
            languages.add("rust")
            add_evidence("language", "rust", rel, lower_name)
        elif lower_name == "composer.json":
            languages.add("php")
            add_evidence("language", "php", rel, lower_name)
        elif lower_name == "gemfile":
            languages.add("ruby")
            add_evidence("language", "ruby", rel, lower_name)
        elif path.suffix.lower() == ".csproj":
            languages.add("csharp")
            add_evidence("language", "csharp", rel, path.name)

    # 2. Read bounded, non-secret manifests/configuration; README and .env files are skipped.
    for path in files:
        name = path.name.lower()
        is_sensitive_name = any(token in name for token in ("secret", "credential", "password", "private-key", "token"))
        is_manifest = (not is_sensitive_name) and (
            name in MANIFEST_NAMES
            or path.suffix.lower() == ".csproj"
            or path.suffix.lower() in {".properties", ".ini", ".conf", ".yml", ".yaml"}
        )
        if not is_manifest:
            continue
        content = _read_text(path)
        if not content:
            continue
        rel = path.relative_to(root).as_posix()
        manifest_parts.append(content)
        if (name in MANIFEST_NAMES or path.suffix.lower() == ".csproj") and rel not in seen_manifest_evidence:
            evidence.append(rel)
            seen_manifest_evidence.add(rel)

        is_k8s_or_helm = ("helm" in rel.lower() or "k8s" in rel.lower() or "kubernetes" in rel.lower() or "chart" in rel.lower() or "/templates/" in rel.lower())
        for match in re.finditer(r"(?i)(?:PORT|APP_PORT|SERVER_PORT)\s*[:=]\s*[\"']?(\d{2,5})", content):
            port = int(match.group(1))
            if not is_k8s_or_helm or port >= 1000:
                add_port_hint(port, rel, "config_port")
        for match in re.finditer(r"(?m)^\s*-?\s*[\"']?(\d{2,5}):\d{2,5}(?:/tcp)?[\"']?\s*$", content):
            add_port_hint(int(match.group(1)), rel, "compose_port_mapping")
        if name == "dockerfile":
            for match in re.finditer(r"(?im)^\s*EXPOSE\s+(\d{2,5})\b", content):
                add_port_hint(int(match.group(1)), rel, "dockerfile_expose")
        if name in COMPOSE_NAMES:
            for host_port in _compose_host_ports(content):
                add_port_hint(host_port, rel, "compose_port_mapping")
        if name == "dockerfile" or name in COMPOSE_NAMES:
            for pattern in EXTRA_PORT_PATTERNS[3:5]:
                for match in re.finditer(pattern, content):
                    add_port_hint(int(match.group(1)), rel, "config_port")

    # 3. Source-code signatures detect imports/driver usage & listen ports.
    source_files: List[tuple[str, str]] = []
    for path in files:
        if path.suffix.lower() in LANG_BY_SUFFIX:
            content = _read_text(path)
            if content:
                rel = path.relative_to(root).as_posix()
                source_parts.append(content)
                source_files.append((rel, content))
                for pat in (
                    r"(?:PORT|port)\s*(?:\|\||\?\?|\?:|=)\s*[\"']?(\d{4,5})[\"']?",
                    r"\.(?:listen|Run)\s*\(\s*[\"']?:?(\d{4,5})",
                    r"ListenAndServe\s*\(\s*[\"']?:?(\d{4,5})",
                ):
                    m = re.search(pat, content)
                    if m:
                        port = int(m.group(1))
                        if 1000 <= port <= 65535:
                            add_port_hint(port, rel, "source_listen")
                for pat in EXTRA_PORT_PATTERNS:
                    m = re.search(pat, content)
                    if m:
                        port = int(m.group(1))
                        if 1000 <= port <= 65535:
                            add_port_hint(port, rel, "source_listen")

    manifest_text = "\n".join(manifest_parts).lower()
    source_text = "\n".join(source_parts)

    for _, (needle, display) in FRAMEWORK_MANIFESTS.items():
        if needle.lower() in manifest_text:
            frameworks.add(display)
            add_evidence("framework", display, "manifest", needle)
    for display, pattern in FRAMEWORK_SOURCE_PATTERNS.items():
        if re.search(pattern, source_text):
            frameworks.add(display)
            src_hit = next((rel for rel, txt in source_files if re.search(pattern, txt)), "source")
            add_evidence("framework", display, src_hit, "import_or_pattern")

    for db_name, needles in DB_MANIFEST_PATTERNS.items():
        if any(needle.lower() in manifest_text for needle in needles):
            databases.add(db_name)
            add_evidence("database", db_name, "manifest", "dependency_or_compose")
    for db_name, pattern in DB_SOURCE_PATTERNS.items():
        if re.search(pattern, source_text):
            databases.add(db_name)
            src_hit = next((rel for rel, txt in source_files if re.search(pattern, txt)), "source")
            add_evidence("database", db_name, src_hit, "driver_import")

    instrumented = any(lib in manifest_text for lib in METRICS_LIBS)
    if not instrumented:
        instrumentation_patterns = (
            r"(?im)^\s*(?:from\s+prometheus_client\s+import|import\s+prometheus_client|from\s+monitoring\s+import|import\s+io\.micrometer\.prometheus|using\s+Prometheus|use\s+prometheus::|from\s+opentelemetry\b|import\s+opentelemetry\b)",
            r"require\s*\(\s*['\"](?:prom-client|\./monitoring)['\"]\s*\)",
            r"github\.com/prometheus/client_golang",
            r"BEGIN auto-monitoring|app_http_requests_total",
        )
        instrumented = any(re.search(pattern, source_text) for pattern in instrumentation_patterns)

    compose_names = {"docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"}
    ignored_compose_areas = {"prom-grafana", "monitoring-stack", "observability-stack", ".monitoring"}
    compose_files = [
        path for path in files
        if path.name.lower() in compose_names
        and not any(part.lower() in ignored_compose_areas for part in path.relative_to(root).parts[:-1])
    ]
    docker_services: set[str] = set()
    for compose_file in compose_files:
        compose_text = _read_text(compose_file)
        parsed_yaml = None
        if HAS_YAML and yaml is not None:
            try:
                parsed_yaml = yaml.safe_load(compose_text)
            except Exception:
                parsed_yaml = None
        if isinstance(parsed_yaml, dict) and isinstance(parsed_yaml.get("services"), dict):
            for svc_name in parsed_yaml["services"].keys():
                if not str(svc_name).startswith("x-"):
                    docker_services.add(str(svc_name))
            continue
        in_services = False
        for line in compose_text.splitlines():
            if re.match(r"^services\s*:\s*(?:#.*)?$", line):
                in_services = True
                continue
            if in_services and line and not line[0].isspace() and not line.lstrip().startswith("#"):
                break
            if in_services:
                match = re.match(r"^  ([A-Za-z0-9][A-Za-z0-9_.-]*)\s*:\s*(?:#.*)?$", line)
                if match and not match.group(1).startswith("x-"):
                    docker_services.add(match.group(1))

    kube_yaml_detected = any(
        path.suffix.lower() in {".yml", ".yaml"}
        and re.search(r"(?im)^kind\s*:\s*(?:Deployment|StatefulSet|DaemonSet|Pod|Service|Ingress|CronJob|Job)\s*$", _read_text(path))
        for path in files
    )
    deployment: Dict[str, Any] = {
        "dockerfile": any(path.name.lower() == "dockerfile" for path in files),
        "docker_compose": bool(compose_files),
        "compose_files": sorted(path.relative_to(root).as_posix() for path in compose_files),
        "docker_services": sorted(docker_services),
        "kubernetes_manifests": kube_yaml_detected or any(
            path.suffix.lower() in {".yml", ".yaml"} and any(part.lower() in {"k8s", "kubernetes"} for part in path.parts)
            for path in files
        ),
        "helm_chart": any(path.name.lower() == "chart.yaml" for path in files),
    }

    env_hints = _env_example_hints(root)
    for db_name in env_hints["databases"]:
        if db_name not in databases:
            databases.add(db_name)
            add_evidence("database", db_name, ".env.example", "env_template")
    for env_port in env_hints["ports"]:
        add_port_hint(env_port, ".env.example", "config_port")

    # 4. Apply `.monitoring.yml` / `.monitoring.yaml` overrides
    override = load_monitoring_override(root)
    override_applied = bool(override)
    if override_applied:
        evidence.append(".monitoring.yml")
        add_evidence("override", "loaded", ".monitoring.yml", "explicit_project_override")
        if _as_list(override.get("languages")):
            languages = {x.lower() for x in _as_list(override.get("languages")) or []}
        if _as_list(override.get("frameworks")):
            frameworks = set(_as_list(override.get("frameworks")) or [])
        if _as_list(override.get("databases")):
            databases = {x.lower() for x in _as_list(override.get("databases")) or []}
        if _as_list(override.get("docker_services")):
            deployment["docker_services"] = sorted(set(_as_list(override.get("docker_services")) or []))
        if override.get("port"):
            try:
                p_int = int(override["port"])
                if 1 <= p_int <= 65535:
                    port_sources = [{"port": str(p_int), "source": ".monitoring.yml", "signal": "override"}]
            except (TypeError, ValueError):
                pass

    signal_priority = {
        "override": 0,
        "compose_port_mapping": 1,
        "config_port": 2,
        "dockerfile_expose": 3,
        "source_listen": 4,
    }
    ordered_sources = sorted(port_sources, key=lambda s: (signal_priority.get(s["signal"], 99), int(s["port"])))
    for item in ordered_sources:
        if item["port"] not in port_hints:
            port_hints.append(item["port"])

    # 5. Compute confidence score and port confidence
    score = 20
    if override_applied:
        score = 95
    else:
        if languages:
            score += 25
        if frameworks:
            score += 25
        if evidence:
            score += 15
        if len(port_hints) == 1:
            score += 15
        elif len(port_hints) > 1:
            score += 5
        if len(languages) > 2:
            score -= 10
    score = max(0, min(100, score))

    if score >= 75:
        confidence = "HIGH"
    elif score >= 45:
        confidence = "MEDIUM"
    else:
        confidence = "LOW"

    if override.get("port"):
        port_confidence = "HIGH"
    elif len(port_hints) == 1:
        port_confidence = "HIGH"
    elif len(port_hints) > 1:
        port_confidence = "MEDIUM"
    else:
        port_confidence = "LOW"

    framework_default_port = next(
        (FRAMEWORK_DEFAULT_PORTS[fw] for fw in sorted(frameworks) if FRAMEWORK_DEFAULT_PORTS.get(fw)),
        None,
    )

    project_name = root.name
    effective_id = requested_id or (str(override["project_id"]) if override.get("project_id") else project_name)

    return {
        "project_name": project_name,
        "project_id": slugify(effective_id),
        "project_path": str(root),
        "languages": sorted(languages) or ["unknown"],
        "frameworks": sorted(frameworks) or ["unknown"],
        "databases": sorted(databases) or ["unknown"],
        "deployment": deployment,
        "instrumentation": "dependency-detected" if instrumented else "not-detected",
        "port_hints": port_hints,
        "port_sources": port_sources[:20],
        "port_confidence": port_confidence,
        "framework_default_port": framework_default_port,
        "confidence": confidence,
        "confidence_score": score,
        "override_file_used": override_applied,
        "override": override,
        "evidence": sorted(set(evidence))[:30],
        "evidence_details": evidence_details[:40],
        "scan_limits": {
            "max_files": MAX_FILES,
            "max_file_size_bytes": MAX_READ_BYTES,
            "secrets_files_skipped": True,
        },
    }
