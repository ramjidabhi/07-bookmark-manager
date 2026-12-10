# Changelog

## 4.2.0 - Works for any language/database, three-stage workflow
- **Stage 1 `project requirements`**: scans the project and writes `.monitoring/requirements/` (Markdown, JSON, optional pip list) with packages, exporters, scrape target and dashboard details.
- **Stage 2 injection** now covers Go (`net/http`, Gin), Django, Spring Boot (Maven/Gradle), ASP.NET Core and Express ESM/TypeScript, besides Flask/FastAPI/Express. Revert is byte-exact and never deletes files it did not create. Unsupported routers (Echo, Fiber) are left untouched with a clear message.
- **Database exporters**: PostgreSQL, MySQL/MariaDB, MongoDB, Redis and Memcached generate an exporter compose file, File-SD target and dashboard row; credentials come from env vars only.
- **Stage 3 `project check` / `project setup`**: end-to-end verification (platform health, datasource health, dashboard loaded, per-panel PromQL against live Prometheus, panel query through Grafana's proxy, optional traffic generation) and a one-shot setup command.
- **Fix: false READY**. Readiness no longer reports READY when Prometheus is unreachable or Grafana is down.
- **Port detection**: database/infrastructure ports are never chosen as the app port; per-framework default ports; port `3000` is never auto-assigned because Grafana owns it.
- **Metrics path**: Spring Boot defaults to `/actuator/prometheus`; an explicit `--metrics-path` still wins.
- Grafana datasource provisioning adds `httpMethod: POST` and `timeInterval: 10s`.
- 24 new tests (67 total); `tests/mock_stack.py` simulates Prometheus and Grafana.

## 4.1.0 - Streamlined Prometheus & Grafana Auto-Monitoring Platform
- **Prometheus + Grafana only (`docker-compose.yml` & `prometheus.yml`)**: Removed failing/unnecessary services (`cadvisor`, `blackbox-exporter`, `alertmanager`, static DB/Kubernetes exporters) so the stack runs cleanly with existing pinned `prom/prometheus:v3.5.0` and `grafana/grafana:12.2.0` (zero extra image pulls).
- **Safe automation & detection (`monitoring_core/detector.py`, `project_builder/detector.py`)**: Added UTF-8 BOM handling, `yaml.safe_load` Compose parsing, `.monitoring.yml` overrides, confidence/evidence scoring, and priority-ordered `port_hints` excluding database/infrastructure ports (e.g., `27017`, `5432`, `6379`).
- **Official telemetry libraries & unified metric contract (`telemetry_contract.py`, `telemetry_templates.py`)**: Standardized on `app_http_requests_total`, `app_http_request_duration_seconds`, and `app_http_errors_total` with official client libs (`prometheus_client`, `prom-client`, `client_golang`) and zero-dependency real-metrics fallbacks for Python/Node when packages are not yet installed.
- **Safe FastAPI, Flask & Express injection + marker-only `--revert` (`injector.py`)**: Added FastAPI ASGI + Flask + Express instrumentation with AST/framework validation, disabled unsafe blind Go injection, enabled opt-in `--inject` on `project apply`, and made `--revert` marker-only.
- **Target, Rules & Dashboard automation (`generator.py`, `dashboard_builder.py`, `verifier.py`, `registry.py`)**: Fixed `_try_reload()` `urllib` import (`NameError`), enforced single-owner targets and port collision checks in `projects/registry.json`, validated configs/rules via `promtool`, generated parameterized `$project`/`$environment` Grafana dashboards, and verified live `/metrics`, Prometheus targets/PromQL, and Grafana health.

## 4.0.2 - Project scan scope fix
- Excluded embedded `prom-grafana`, timestamped backups, and extracted copies from scans.

## 4.0.1 - Safety and test reliability fix
- Removed implicit pip installs and made `PROMETHEUS_CONFIG` an authoritative single-file override.

## 4.0.0 - Combined platform
- Combined shared observability stack with project-scoped monitoring builder.
