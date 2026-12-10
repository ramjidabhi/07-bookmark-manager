"""Single authoritative telemetry contract for Universal Auto-Monitoring Platform.

Defines the canonical metric names, bounded labels, histogram buckets, and
adapters for common existing instrumentation libraries (Micrometer, OpenTelemetry,
prometheus-flask-exporter, django-prometheus, prometheus-net).
"""
from __future__ import annotations

from typing import Dict, Iterable, List, Set

CONTRACT_NAME = "umb"

HTTP_REQUESTS_COUNTER = "app_http_requests_total"
HTTP_DURATION_HISTOGRAM = "app_http_request_duration_seconds"
HTTP_DURATION_BUCKETS_METRIC = "app_http_request_duration_seconds_bucket"
HTTP_ERRORS_COUNTER = "app_http_errors_total"
BUSINESS_EVENTS_COUNTER = "app_business_events_total"
DEPENDENCY_DURATION_HISTOGRAM = "app_dependency_operation_duration_seconds"

HTTP_LATENCY_BUCKETS: List[float] = [
    0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0
]

BOUNDED_HTTP_REQUEST_LABELS = ("method", "route", "status_code")
BOUNDED_HTTP_DURATION_LABELS = ("method", "route")
BOUNDED_BUSINESS_LABELS = ("event_type", "outcome")
BOUNDED_DEPENDENCY_LABELS = ("dependency", "operation", "outcome")

FORBIDDEN_CARDINALITY_LABELS: Set[str] = {
    "user_id",
    "email",
    "request_id",
    "session_id",
    "sql",
    "query",
    "raw_url",
    "url",
    "token",
    "password",
    "secret",
}

KNOWN_CONTRACTS: Dict[str, Dict[str, str]] = {
    "umb": {
        "requests_metric": "app_http_requests_total",
        "duration_bucket_metric": "app_http_request_duration_seconds_bucket",
        "errors_metric": "app_http_errors_total",
        "status_label": "status_code",
        "route_label": "route",
    },
    "micrometer": {
        "requests_metric": "http_server_requests_seconds_count",
        "duration_bucket_metric": "http_server_requests_seconds_bucket",
        "errors_metric": "http_server_requests_seconds_count",
        "status_label": "status",
        "route_label": "uri",
    },
    "otel_http": {
        "requests_metric": "http_server_request_duration_seconds_count",
        "duration_bucket_metric": "http_server_request_duration_seconds_bucket",
        "errors_metric": "http_server_request_duration_seconds_count",
        "status_label": "http_response_status_code",
        "route_label": "http_route",
    },
    "flask_exporter": {
        "requests_metric": "flask_http_request_total",
        "duration_bucket_metric": "flask_http_request_duration_seconds_bucket",
        "errors_metric": "flask_http_request_total",
        "status_label": "status",
        "route_label": "path",
    },
    "django_prometheus": {
        "requests_metric": "django_http_responses_total_by_status_total",
        "duration_bucket_metric": "django_http_requests_latency_seconds_by_view_method_bucket",
        "errors_metric": "django_http_responses_total_by_status_total",
        "status_label": "status",
        "route_label": "view",
    },
    "prometheus_net": {
        "requests_metric": "http_requests_received_total",
        "duration_bucket_metric": "http_request_duration_seconds_bucket",
        "errors_metric": "http_requests_received_total",
        "status_label": "code",
        "route_label": "controller",
    },
}


def detect_contract_from_metrics(metric_names: Iterable[str]) -> str:
    """Identify which HTTP telemetry contract a scraped /metrics payload implements."""
    names = set(metric_names)
    if HTTP_REQUESTS_COUNTER in names or HTTP_DURATION_BUCKETS_METRIC in names:
        return "umb"
    if "http_server_requests_seconds_count" in names or "http_server_requests_seconds_bucket" in names:
        return "micrometer"
    if "http_server_request_duration_seconds_count" in names or "http_server_request_duration_seconds_bucket" in names:
        return "otel_http"
    if "flask_http_request_total" in names or "flask_http_request_duration_seconds_bucket" in names:
        return "flask_exporter"
    if "django_http_responses_total_by_status_total" in names:
        return "django_prometheus"
    if "http_requests_received_total" in names:
        return "prometheus_net"
    return "none"


def promql_for_contract(contract: str, selector: str) -> Dict[str, str]:
    """Build PromQL expressions for RED panels matching the active telemetry contract."""
    spec = KNOWN_CONTRACTS.get(contract, KNOWN_CONTRACTS["umb"])
    req = spec["requests_metric"]
    dur = spec["duration_bucket_metric"]
    status_lbl = spec["status_label"]
    route_lbl = spec["route_label"]

    sel_prefix = f"{selector}," if selector else ""
    rps_expr = f"sum(rate({req}{{{selector}}}[2m]))"
    rps_by_route = f"sum by ({route_lbl}) (rate({req}{{{selector}}}[2m]))"
    status_dist = f"sum by ({status_lbl}) (rate({req}{{{selector}}}[2m]))"
    err_rps_expr = f'sum(rate({req}{{{sel_prefix}{status_lbl}=~"5.."}}[2m]))'
    err_pct_expr = (
        f'(sum(rate({req}{{{sel_prefix}{status_lbl}=~"5.."}}[2m])) / '
        f'sum(rate({req}{{{selector}}}[2m]))) * 100'
    )
    p95_expr = f"histogram_quantile(0.95, sum by (le) (rate({dur}{{{selector}}}[2m])))"
    p50_expr = f"histogram_quantile(0.50, sum by (le) (rate({dur}{{{selector}}}[2m])))"

    return {
        "rps": rps_expr,
        "rps_by_route": rps_by_route,
        "status_distribution": status_dist,
        "error_rps": err_rps_expr,
        "error_rate_pct": err_pct_expr,
        "p95_latency": p95_expr,
        "p50_latency": p50_expr,
        "requests_metric": req,
        "duration_bucket_metric": dur,
        "status_label": status_lbl,
        "route_label": route_lbl,
    }
