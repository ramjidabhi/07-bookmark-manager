"""Language Instrumentation Adapter Assets (Prometheus Unified Contract)."""
from __future__ import annotations

from typing import Iterable

from ..telemetry_contract import (
    HTTP_DURATION_HISTOGRAM,
    HTTP_ERRORS_COUNTER,
    HTTP_LATENCY_BUCKETS,
    HTTP_REQUESTS_COUNTER,
)

LANGUAGE_TEMPLATES: dict[str, tuple[str, str]] = {
    "python": ("python.fastapi.example.py", f'''"""Example FastAPI metrics instrumentation (Unified Contract). Review before merging."""
from time import perf_counter
from fastapi import Request
from prometheus_client import Counter, Histogram, make_asgi_app

REQUESTS = Counter(
    "{HTTP_REQUESTS_COUNTER}", "HTTP requests", ["method", "route", "status_code"]
)
ERRORS = Counter(
    "{HTTP_ERRORS_COUNTER}", "HTTP 5xx errors", ["method", "route", "status_code"]
)
DURATION = Histogram(
    "{HTTP_DURATION_HISTOGRAM}", "HTTP request duration in seconds", ["method", "route"],
    buckets={HTTP_LATENCY_BUCKETS!r},
)

@app.middleware("http")
async def observe_requests(request: Request, call_next):
    if request.url.path == "/metrics":
        return await call_next(request)
    started = perf_counter()
    status_code = 500
    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    finally:
        route = request.scope.get("route")
        route_template = getattr(route, "path", "unmatched")
        REQUESTS.labels(request.method, route_template, str(status_code)).inc()
        if status_code >= 500:
            ERRORS.labels(request.method, route_template, str(status_code)).inc()
        DURATION.labels(request.method, route_template).observe(perf_counter() - started)

app.mount("/metrics", make_asgi_app())
# Install: python -m pip install prometheus-client
'''),
    "python_flask": ("python.flask.example.py", f'''"""Example Flask metrics instrumentation (Unified Contract via prometheus_client)."""
from time import perf_counter
from flask import Response, request
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, REGISTRY, generate_latest

REQUESTS = Counter(
    "{HTTP_REQUESTS_COUNTER}", "HTTP requests", ["method", "route", "status_code"]
)
ERRORS = Counter(
    "{HTTP_ERRORS_COUNTER}", "HTTP 5xx errors", ["method", "route", "status_code"]
)
DURATION = Histogram(
    "{HTTP_DURATION_HISTOGRAM}", "HTTP request duration in seconds", ["method", "route"],
    buckets={HTTP_LATENCY_BUCKETS!r},
)

@app.before_request
def _umb_before():
    request._umb_start = perf_counter()

@app.after_request
def _umb_after(response):
    if request.path != "/metrics":
        route = request.url_rule.rule if request.url_rule else "unmatched"
        REQUESTS.labels(request.method, route, str(response.status_code)).inc()
        if response.status_code >= 500:
            ERRORS.labels(request.method, route, str(response.status_code)).inc()
        DURATION.labels(request.method, route).observe(perf_counter() - getattr(request, "_umb_start", perf_counter()))
    return response

@app.route("/metrics")
def _umb_metrics():
    return Response(generate_latest(REGISTRY), mimetype=CONTENT_TYPE_LATEST)
# Install: python -m pip install prometheus-client
'''),
    "python_django": ("python.django.example.py", '''# Django monitoring with django-prometheus (or OpenTelemetry Django zero-code).
# Install: python -m pip install django-prometheus
# Add "django_prometheus" to INSTALLED_APPS and add PrometheusBeforeMiddleware/AfterMiddleware in settings.py.
# Add `path("", include("django_prometheus.urls"))` to urls.py.
# The verifier automatically detects `django_http_*` metrics and adapts dashboards accordingly.
'''),
    "javascript": ("node.express.example.js", f'''// Example Express instrumentation (Unified Contract). Install: npm install prom-client
const client = require("prom-client");
const registry = new client.Registry();
client.collectDefaultMetrics({{ register: registry }});

const requests = new client.Counter({{
  name: "{HTTP_REQUESTS_COUNTER}", help: "HTTP requests",
  labelNames: ["method", "route", "status_code"], registers: [registry],
}});
const errors = new client.Counter({{
  name: "{HTTP_ERRORS_COUNTER}", help: "HTTP 5xx errors",
  labelNames: ["method", "route", "status_code"], registers: [registry],
}});
const duration = new client.Histogram({{
  name: "{HTTP_DURATION_HISTOGRAM}", help: "HTTP request duration in seconds",
  labelNames: ["method", "route"], buckets: {HTTP_LATENCY_BUCKETS!r}, registers: [registry],
}});

function telemetryMiddleware(req, res, next) {{
  if (req.path === "/metrics") return next();
  const end = duration.startTimer();
  res.on("finish", () => {{
    const route = req.route && req.route.path ? (req.baseUrl || "") + req.route.path : "unmatched";
    const status = String(res.statusCode);
    requests.labels(req.method, String(route), status).inc();
    if (res.statusCode >= 500) errors.labels(req.method, String(route), status).inc();
    end({{ method: req.method, route: String(route) }});
  }});
  next();
}}

// Register before routes & static catch-alls:
// app.use(telemetryMiddleware);
// app.get("/metrics", async (_req, res) => {{ res.set("Content-Type", registry.contentType); res.end(await registry.metrics()); }});
'''),
    "typescript": ("node.express.example.ts", f'''// Example TypeScript/Express instrumentation (Unified Contract). npm install prom-client
import {{ Request, Response, NextFunction }} from "express";
import client from "prom-client";

const registry = new client.Registry();
client.collectDefaultMetrics({{ register: registry }});

const requests = new client.Counter({{
  name: "{HTTP_REQUESTS_COUNTER}", help: "HTTP requests",
  labelNames: ["method", "route", "status_code"], registers: [registry],
}});
const errors = new client.Counter({{
  name: "{HTTP_ERRORS_COUNTER}", help: "HTTP 5xx errors",
  labelNames: ["method", "route", "status_code"], registers: [registry],
}});
const duration = new client.Histogram({{
  name: "{HTTP_DURATION_HISTOGRAM}", help: "HTTP request duration in seconds",
  labelNames: ["method", "route"], buckets: {HTTP_LATENCY_BUCKETS!r}, registers: [registry],
}});

export function telemetryMiddleware(req: Request, res: Response, next: NextFunction): void {{
  if (req.path === "/metrics") return next();
  const end = duration.startTimer();
  res.on("finish", () => {{
    const route = req.route?.path ? `${{req.baseUrl || ""}}${{String(req.route.path)}}` : "unmatched";
    const status = String(res.statusCode);
    requests.labels(req.method, route, status).inc();
    if (res.statusCode >= 500) errors.labels(req.method, route, status).inc();
    end({{ method: req.method, route }});
  }});
  next();
}}
'''),
    "java": ("spring-boot.application.properties.example", '''# Add spring-boot-starter-actuator and micrometer-registry-prometheus
management.endpoints.web.exposure.include=health,prometheus
management.endpoint.prometheus.enabled=true
management.prometheus.metrics.export.enabled=true
# Metrics endpoint: /actuator/prometheus (register target with --metrics-path /actuator/prometheus)
# The verifier automatically detects Micrometer `http_server_requests_seconds_*` metrics and adapts dashboards.
'''),
    "kotlin": ("spring-boot.application.properties.example", '''# Kotlin Spring Boot: add spring-boot-starter-actuator and micrometer-registry-prometheus
management.endpoints.web.exposure.include=health,prometheus
management.endpoint.prometheus.enabled=true
management.prometheus.metrics.export.enabled=true
# Metrics endpoint: /actuator/prometheus
'''),
    "csharp": ("aspnetcore.metrics.example.cs", '''// Example ASP.NET Core setup. Add the prometheus-net.AspNetCore NuGet package.
// In Program.cs, after app is built and before MapControllers/MapGet routes:
app.UseRouting();
app.UseHttpMetrics();
app.MapMetrics("/metrics");
// The verifier detects prometheus-net `http_requests_received_total` automatically.
'''),
    "go": ("go.prometheus.example.go", f'''// Example net/http instrumentation using official prometheus/client_golang.
// go get github.com/prometheus/client_golang/prometheus
package main

import (
\t"net/http"
\t"strconv"
\t"time"

\t"github.com/prometheus/client_golang/prometheus"
\t"github.com/prometheus/client_golang/prometheus/collectors"
\t"github.com/prometheus/client_golang/prometheus/promhttp"
)

type statusRecorder struct {{
\thttp.ResponseWriter
\tstatus int
}}

func (r *statusRecorder) WriteHeader(code int) {{
\tr.status = code
\tr.ResponseWriter.WriteHeader(code)
}}

func main() {{
\tregistry := prometheus.NewRegistry()
\tregistry.MustRegister(
\t\tcollectors.NewGoCollector(),
\t\tcollectors.NewProcessCollector(collectors.ProcessCollectorOpts{{}}),
\t)
\trequests := prometheus.NewCounterVec(prometheus.CounterOpts{{
\t\tName: "{HTTP_REQUESTS_COUNTER}", Help: "HTTP requests",
\t}}, []string{{"method", "route", "status_code"}})
\terrors := prometheus.NewCounterVec(prometheus.CounterOpts{{
\t\tName: "{HTTP_ERRORS_COUNTER}", Help: "HTTP 5xx errors",
\t}}, []string{{"method", "route", "status_code"}})
\tduration := prometheus.NewHistogramVec(prometheus.HistogramOpts{{
\t\tName: "{HTTP_DURATION_HISTOGRAM}", Help: "HTTP request duration in seconds",
\t\tBuckets: []float64{{{", ".join(str(b) for b in HTTP_LATENCY_BUCKETS)}}},
\t}}, []string{{"method", "route"}})
\tregistry.MustRegister(requests, errors, duration)

\tinstrument := func(route string, next http.HandlerFunc) http.HandlerFunc {{
\t\treturn func(w http.ResponseWriter, r *http.Request) {{
\t\t\tstart := time.Now()
\t\t\trec := &statusRecorder{{ResponseWriter: w, status: http.StatusOK}}
\t\t\tnext(rec, r)
\t\t\tcode := strconv.Itoa(rec.status)
\t\t\trequests.WithLabelValues(r.Method, route, code).Inc()
\t\t\tif rec.status >= 500 {{
\t\t\t\terrors.WithLabelValues(r.Method, route, code).Inc()
\t\t\t}}
\t\t\tduration.WithLabelValues(r.Method, route).Observe(time.Since(start).Seconds())
\t\t}}
\t}}

\tmux := http.NewServeMux()
\tmux.HandleFunc("/api/health", instrument("/api/health", func(w http.ResponseWriter, _ *http.Request) {{
\t\tw.WriteHeader(http.StatusOK)
\t\t_, _ = w.Write([]byte(`{{"status":"ok"}}`))
\t}}))
\tmux.Handle("/metrics", promhttp.HandlerFor(registry, promhttp.HandlerOpts{{}}))
\t_ = http.ListenAndServe(":8080", mux)
}}
'''),
    "php": ("php.opentelemetry.example.md", '''# PHP instrumentation

For PHP, use OpenTelemetry PHP auto-instrumentation (zero-code) or PromPHP:
1. Recommended: OpenTelemetry PHP auto-instrumentation exporting OTLP/HTTP to Prometheus `http://host.docker.internal:9090/api/v1/otlp`.
2. Or PromPHP (`composer require promphp/prometheus_client_php`) exposing `/metrics`.
3. Map route templates, HTTP method and status code to bounded dimensions.
'''),
    "ruby": ("ruby.prometheus.example.rb", '''# Example Rack/Ruby instrumentation starting point.
require "prometheus/client"
require "prometheus/middleware/collector"
require "prometheus/middleware/exporter"
# In config.ru:
# use Prometheus::Middleware::Collector
# use Prometheus::Middleware::Exporter
'''),
    "rust": ("rust.prometheus.example.rs", f'''// Rust example starting point (`prometheus` crate).
use prometheus::{{CounterVec, HistogramOpts, HistogramVec, Opts, Registry}};

fn build_metrics() -> (Registry, CounterVec, HistogramVec) {{
    let registry = Registry::new();
    let requests = CounterVec::new(
        Opts::new("{HTTP_REQUESTS_COUNTER}", "HTTP requests"),
        &["method", "route", "status_code"],
    ).unwrap();
    let duration = HistogramVec::new(
        HistogramOpts::new("{HTTP_DURATION_HISTOGRAM}", "HTTP request duration in seconds"),
        &["method", "route"],
    ).unwrap();
    registry.register(Box::new(requests.clone())).unwrap();
    registry.register(Box::new(duration.clone())).unwrap();
    (registry, requests, duration)
}}
'''),
}

def instrumentation_assets(languages: Iterable[str], frameworks: Iterable[str] = ()) -> dict[str, str]:
    """Return templates compatible with detected language/framework evidence."""
    language_set = set(languages)
    framework_set = {str(item).strip().lower() for item in frameworks}
    assets: dict[str, str] = {}

    def add(template_key: str) -> None:
        filename, content = LANGUAGE_TEMPLATES[template_key]
        assets[filename] = content.rstrip() + "\n"

    def fallback(language: str) -> None:
        assets[f"{language}.opentelemetry-adapter.md"] = (
            f"# {language} monitoring adapter\n\n"
            "No framework-compatible copy/paste adapter was selected from the detected project evidence. "
            "Use OpenTelemetry zero-code instrumentation or the language's Prometheus client library.\n\n"
            "- OpenTelemetry language support: https://opentelemetry.io/docs/languages/\n"
            "- Zero-code instrumentation: https://opentelemetry.io/docs/zero-code/\n"
            "- Prometheus client libraries: https://prometheus.io/docs/instrumenting/clientlibs/\n"
        )

    for language in sorted(language_set):
        if language == "python":
            if "fastapi" in framework_set:
                add("python")
            elif "flask" in framework_set:
                add("python_flask")
            elif "django" in framework_set:
                add("python_django")
            else:
                fallback(language)
        elif language in {"javascript", "typescript"}:
            if "express" in framework_set or "express.js" in framework_set:
                add(language)
            else:
                fallback(language)
        elif language in {"java", "kotlin"}:
            if "spring boot" in framework_set:
                add(language)
            else:
                fallback(language)
        elif language == "csharp":
            if "asp.net core" in framework_set:
                add(language)
            else:
                fallback(language)
        elif language in {"go", "php", "ruby", "rust"}:
            add(language)
        elif language != "unknown":
            fallback(language)
    return assets
