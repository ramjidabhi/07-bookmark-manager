# Application instrumentation guide

Detected languages: csharp, python
Detected frameworks: ASP.NET Core

## Unified telemetry contract

Expose `/metrics` returning Prometheus text exposition. Target labels (`project_id`, `app`, `environment`) are added by Prometheus File-SD:
- `app_http_requests_total` — Counter (`method`, `route`, `status_code`)
- `app_http_request_duration_seconds` — Histogram (`method`, `route`)
- `app_http_errors_total` — Counter (`method`, `route`, `status_code`)

Never use user IDs, raw URLs, SQL text, or request IDs as labels.

## Language adapter recommendations

- **csharp:** prometheus-net — https://github.com/prometheus-net/prometheus-net
- **python:** prometheus-client — https://github.com/prometheus/client_python
