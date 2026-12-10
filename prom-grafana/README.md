# Universal Auto-Monitoring Platform — Prometheus + Grafana (`v4.2.0`)

Point it at any project folder and it does three stages:

| Stage | What happens | Command |
|---|---|---|
| **1. Requirements** | Scans the whole project (languages, frameworks, databases, ports) and writes what Prometheus/Grafana need: packages, exporters, scrape target, dashboard. | `project requirements <path>` |
| **2. Instrumentation** | Adds the metrics code to the app (opt-in, reversible) and generates database exporters. | `project apply <path> --auto --inject` |
| **3. Verify + Dashboard** | Registers the Prometheus target, provisions the Grafana dashboard, then proves data flows app -> Prometheus -> Grafana by running every panel's PromQL. | `project check <path> --traffic 20` |

Everything in one go: `project setup <path>` (or `setup-project.bat <path>` on Windows).

## Quick start

```bash
cp -n .env.example .env            # set GRAFANA_ADMIN_PASSWORD
docker compose up -d               # Prometheus :9090, Grafana :3000 (bound to 127.0.0.1)
python monitoring_cli.py project setup "C:\path\to\your\project"
```

Windows: `start-monitoring.bat`, then `setup-project.bat "C:\path\to\your\project"`.

Run your application (rebuild it if it is containerised: `docker compose up -d --build`), then re-check any time:

```bash
python monitoring_cli.py project check "<project>" --traffic 20
```

`check` reports `[ OK ]`, `[WARN]`, `[FAIL]` per item with a fix hint, and exits non-zero on failure:
Prometheus ready, Grafana healthy, Grafana datasource healthy, dashboard loaded, dashboard files valid,
app `/metrics` valid, HTTP metric contract present, Prometheus target UP, **every dashboard panel's query
returns data**, and a panel query executed *through Grafana* (proves Grafana can read Prometheus).
Without the stack running it falls back to file checks and a comparison of dashboard metric names with the
app's live `/metrics`, and still reports FAIL (it never claims success when Prometheus is down).

Other commands: `scan`, `plan`, `apply`, `verify`, `reconcile`, `remove`. `--revert <project>` (top-level
CLI) undoes source injection.

## What works for which stack

| Stack | Detection | Auto-injection (`--inject`) | Metrics contract |
|---|---|---|---|
| Python Flask / FastAPI / Starlette | yes | **automatic** (works without `prometheus_client` installed) | `app_http_*` |
| Python Django | yes | **automatic** (middleware, serves `/metrics`) | `app_http_*` |
| Node.js Express (CommonJS, ESM, TypeScript-CJS) | yes | **automatic** | `app_http_*` |
| Go `net/http`, Gin | yes | **automatic** (stdlib only, no new modules) | `app_http_*` |
| Java / Kotlin Spring Boot | yes | **automatic** (actuator + Micrometer, Maven/Gradle) | Micrometer, path `/actuator/prometheus` |
| C# ASP.NET Core (top-level `Program.cs`) | yes | **automatic** (`prometheus-net.AspNetCore`) | prometheus-net |
| Go Echo / Fiber, TypeScript ES-modules, PHP, Ruby, Rust, others | yes | **manual**: templates and instructions are generated under `.monitoring/instrumentation/` | any exposing `/metrics` |

Databases: PostgreSQL, MySQL/MariaDB, MongoDB, Redis and Memcached get a generated exporter; any other
engine (SQL Server, Oracle, Elasticsearch, ...) is still detected and reported, but its exporter must be set up
manually (a note is printed). Detection uses dependencies, compose files and env names; the exporter compose file is generated under `prometheus/exporters/` and the
dashboard gets a matching row. **No credentials are ever written**: fill `prometheus/exporters/<id>.env`
(copy of `.env.example`), then run the `docker compose ... up -d` command printed by `apply`.

## Safety

- Source injection is opt-in per project (`setup` injects unless `--no-inject`); every edit sits between
  `BEGIN/END auto-monitoring` markers and is recorded in `.monitoring/injection.json`. Revert restores
  the files and removes only files this tool created; later edits of yours are kept.
- Files are only written inside the project's `.monitoring/` folder, the platform's `prometheus/` and
  `grafana/provisioning/` folders, and the files listed above. `.env` files of your project are never read.
- One project registers one scrape target. For monorepos run `setup` once per service folder.

## Known limits (please read)

- Python apps with several worker processes (gunicorn `-w 4`) expose per-process counters; use
  `prometheus_client` multiprocess mode or a single worker for exact totals.
- The exporter image tags in `prometheus/exporters/*.compose.yml` could not be pulled while this release
  was built: they are overridable via `UMB_<PROJECT>_<ENGINE>_EXPORTER_IMAGE` in the `.env` file; if a pull
  fails, pick a current tag on Docker Hub.
- Panels fed by database exporters stay empty until you start the exporters and fill in the credentials.
- Prometheus runs in Docker: your app must listen on `0.0.0.0` (not only `127.0.0.1`) so
  `host.docker.internal` can reach it.

## Tests

`python run_tests.py` (or `python -I -m unittest discover -s tests -p "test_*.py"`): 67 tests. The `check`
tests run against in-process stand-ins for Prometheus and Grafana (`tests/mock_stack.py`).
