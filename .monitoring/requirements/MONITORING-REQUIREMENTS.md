# Monitoring requirements: 07-bookmark-manager

- Language(s): csharp, python  (primary: C#)
- Framework(s): ASP.NET Core
- Database(s): sqlite
- Listen port hints: 8080, 8000
- Scrape path: `/metrics`  ·  expected metric contract: `prometheus_net`

## 1. Platform (once per machine)

- [ ] **Docker Engine + Compose v2**: runs Prometheus, Grafana and database exporters (`docker compose version`)
- [ ] **Python 3.9+**: runs monitoring_cli.py (`python --version`)
- [ ] **PyYAML**: reads/writes compose + Prometheus YAML (`pip install -r requirements.txt`)
- [ ] **Free host ports 9090 (Prometheus) and 3000 (Grafana)**: the stack binds both to 127.0.0.1 (`docker compose ps`)
- [ ] **GRAFANA_ADMIN_PASSWORD in .env**: otherwise the default placeholder password is used (`copy .env.example to .env`)

## 2. Application instrumentation

Automatic injection: **AUTOMATIC**: adds prometheus-net.AspNetCore and app.UseHttpMetrics(); app.MapMetrics() (top-level Program.cs only).

> Several languages were detected. One project registers ONE scrape target: run `monitoring_cli.py project apply <subfolder> --auto --inject` for every service folder.

| Ecosystem | Package | Required | Install | Why |
|---|---|---|---|---|
| nuget | `prometheus-net.AspNetCore` | yes | `dotnet add package prometheus-net.AspNetCore` | HTTP metrics + /metrics endpoint |

After injection, **rebuild/restart the application** (`docker compose up -d --build` for containers).

## 3. Databases

No database exporter is bundled for the detected engine(s).
- SQLite is an embedded file database: there is no server process to scrape. Track it through application metrics.

## 4. Prometheus and Grafana (generated automatically by `project apply`)

- File-SD target: `prometheus/targets/07-bookmark-manager.json` (job `file-sd-native`)
- Alert rules: `prometheus/projects/rules/07-bookmark-manager.yml`
- Grafana datasource: uid `prometheus` -> `http://prometheus:9090` (provisioned by `grafana/provisioning/datasources/datasource.yml`)
- Dashboard: uid `umb-07-bookmark-manager` (grafana/provisioning/dashboards/07-bookmark-manager-umb.dashboard.json)

## 5. Verify

`python monitoring_cli.py project check "<project path>" --traffic 20`
