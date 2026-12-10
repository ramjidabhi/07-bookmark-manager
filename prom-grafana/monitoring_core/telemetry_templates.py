"""Telemetry Module Generators (Unified app_http_* Contract).

Uses official Prometheus client libraries (`prometheus_client`, `prom-client`,
`prometheus/client_golang`) when available, with a safe zero-dependency fallback
for Node.js/Python apps that do not yet declare `prom-client`/`prometheus-client`
so injecting monitoring never crashes the app at startup.

Zero fake "1 request" baseline series, zero peak-memory (ru_maxrss) bugs, and
zero synthetic CPU multipliers.
"""
from __future__ import annotations

from .telemetry_contract import (
    HTTP_DURATION_HISTOGRAM,
    HTTP_ERRORS_COUNTER,
    HTTP_LATENCY_BUCKETS,
    HTTP_REQUESTS_COUNTER,
)


def get_node_monitoring_file_content(app_name: str = "") -> str:
    """Generate a Node.js / Express monitoring.js module (prom-client with safe real-metrics fallback)."""
    buckets_json = str(HTTP_LATENCY_BUCKETS)
    return f"""// ======================================================================
// NODE.JS / EXPRESS OBSERVABILITY MODULE (Unified app_http_* Contract)
// Uses official `prom-client` if installed; otherwise uses zero-dependency
// Node.js runtime + real Express request middleware (no fake baseline series).
// ======================================================================
'use strict';

let promClient = null;
try {{
  promClient = require('prom-client');
}} catch (_) {{
  promClient = null;
}}

const LATENCY_BUCKETS = {buckets_json};

function normalizeRoute(req) {{
  if (req.route && req.route.path) {{
    const baseUrl = req.baseUrl || '';
    const routePath = req.route.path === '/' ? '' : String(req.route.path);
    return (baseUrl + routePath) || '/';
  }}
  return 'unmatched';
}}

if (promClient) {{
  const registry = new promClient.Registry();
  promClient.collectDefaultMetrics({{ register: registry }});

  const httpRequestsTotal = new promClient.Counter({{
    name: '{HTTP_REQUESTS_COUNTER}',
    help: 'Total HTTP requests processed by method, route template, and status code',
    labelNames: ['method', 'route', 'status_code'],
    registers: [registry],
  }});
  const httpErrorsTotal = new promClient.Counter({{
    name: '{HTTP_ERRORS_COUNTER}',
    help: 'Total HTTP 5xx error responses',
    labelNames: ['method', 'route', 'status_code'],
    registers: [registry],
  }});
  const httpRequestDuration = new promClient.Histogram({{
    name: '{HTTP_DURATION_HISTOGRAM}',
    help: 'HTTP request duration in seconds',
    labelNames: ['method', 'route'],
    buckets: LATENCY_BUCKETS,
    registers: [registry],
  }});

  function telemetryMiddleware(req, res, next) {{
    if (req.path === '/metrics') return next();
    const endTimer = httpRequestDuration.startTimer();
    res.on('finish', () => {{
      const method = req.method || 'GET';
      const route = normalizeRoute(req);
      const statusCode = String(res.statusCode || 200);
      httpRequestsTotal.labels(method, route, statusCode).inc();
      if (res.statusCode >= 500) httpErrorsTotal.labels(method, route, statusCode).inc();
      endTimer({{ method, route }});
    }});
    next();
  }}

  async function metricsEndpoint(_req, res) {{
    res.setHeader('Content-Type', registry.contentType);
    res.end(await registry.metrics());
  }}

  module.exports = {{ registry, telemetryMiddleware, metricsEndpoint }};
}} else {{
  const v8 = require('v8');
  const perfHooks = require('perf_hooks');
  const lagMonitor = perfHooks.monitorEventLoopDelay ? perfHooks.monitorEventLoopDelay({{ resolution: 10 }}) : null;
  if (lagMonitor) lagMonitor.enable();

  const reqCounts = new Map();
  const errCounts = new Map();
  const durBuckets = new Map();
  const durSum = new Map();
  const durCount = new Map();
  const startEpochSec = Math.floor(Date.now() / 1000 - process.uptime());

  function telemetryMiddleware(req, res, next) {{
    if (req.path === '/metrics') return next();
    const startHr = process.hrtime();
    res.on('finish', () => {{
      const diff = process.hrtime(startHr);
      const durationSec = diff[0] + diff[1] / 1e9;
      const method = req.method || 'GET';
      const route = normalizeRoute(req);
      const statusCode = String(res.statusCode || 200);
      const reqKey = `${{method}}|${{route}}|${{statusCode}}`;
      const durKey = `${{method}}|${{route}}`;

      reqCounts.set(reqKey, (reqCounts.get(reqKey) || 0) + 1);
      if (res.statusCode >= 500) {{
        errCounts.set(reqKey, (errCounts.get(reqKey) || 0) + 1);
      }}
      durSum.set(durKey, (durSum.get(durKey) || 0) + durationSec);
      durCount.set(durKey, (durCount.get(durKey) || 0) + 1);
      let buckets = durBuckets.get(durKey);
      if (!buckets) {{
        buckets = new Array(LATENCY_BUCKETS.length).fill(0);
        durBuckets.set(durKey, buckets);
      }}
      for (let i = 0; i < LATENCY_BUCKETS.length; i++) {{
        if (durationSec <= LATENCY_BUCKETS[i]) buckets[i]++;
      }}
    }});
    next();
  }}

  function generateMetrics() {{
    const mem = process.memoryUsage();
    const cpu = process.cpuUsage();
    const heapSpaces = v8.getHeapSpaceStatistics ? v8.getHeapSpaceStatistics() : [];
    const lagSec = lagMonitor ? (lagMonitor.mean / 1e9) : 0.0;
    const vMatch = process.version.match(/^v(\\d+)\\.(\\d+)\\.(\\d+)/) || [0, 0, 0, 0];

    let out = '';
    out += '# HELP process_cpu_user_seconds_total Total user CPU time in seconds.\\n# TYPE process_cpu_user_seconds_total counter\\n';
    out += `process_cpu_user_seconds_total ${{(cpu.user / 1e6).toFixed(6)}}\\n`;
    out += '# HELP process_cpu_system_seconds_total Total system CPU time in seconds.\\n# TYPE process_cpu_system_seconds_total counter\\n';
    out += `process_cpu_system_seconds_total ${{(cpu.system / 1e6).toFixed(6)}}\\n`;
    out += '# HELP process_cpu_seconds_total Total CPU time in seconds.\\n# TYPE process_cpu_seconds_total counter\\n';
    out += `process_cpu_seconds_total ${{((cpu.user + cpu.system) / 1e6).toFixed(6)}}\\n`;
    out += '# HELP process_resident_memory_bytes Resident memory size in bytes.\\n# TYPE process_resident_memory_bytes gauge\\n';
    out += `process_resident_memory_bytes ${{mem.rss}}\\n`;
    out += '# HELP process_start_time_seconds Start time of the process since unix epoch in seconds.\\n# TYPE process_start_time_seconds gauge\\n';
    out += `process_start_time_seconds ${{startEpochSec}}\\n`;
    out += '# HELP nodejs_eventloop_lag_seconds Event loop lag in seconds.\\n# TYPE nodejs_eventloop_lag_seconds gauge\\n';
    out += `nodejs_eventloop_lag_seconds ${{lagSec.toFixed(6)}}\\n`;
    out += '# HELP nodejs_version_info Node.js version info.\\n# TYPE nodejs_version_info gauge\\n';
    out += `nodejs_version_info{{version="${{process.version}}",major="${{vMatch[1]}}",minor="${{vMatch[2]}}",patch="${{vMatch[3]}}"}} 1\\n`;
    out += '# HELP nodejs_heap_size_used_bytes Process heap size used in bytes.\\n# TYPE nodejs_heap_size_used_bytes gauge\\n';
    out += `nodejs_heap_size_used_bytes ${{mem.heapUsed}}\\n`;
    for (const s of heapSpaces) {{
      out += `nodejs_heap_space_size_used_bytes{{space="${{s.space_name}}"}} ${{s.space_used_size}}\\n`;
    }}

    out += '# HELP {HTTP_REQUESTS_COUNTER} Total HTTP requests.\\n# TYPE {HTTP_REQUESTS_COUNTER} counter\\n';
    for (const [k, count] of reqCounts.entries()) {{
      const [method, route, status] = k.split('|');
      out += `{HTTP_REQUESTS_COUNTER}{{method="${{method}}",route="${{route}}",status_code="${{status}}"}} ${{count}}\\n`;
    }}
    out += '# HELP {HTTP_ERRORS_COUNTER} Total HTTP 5xx errors.\\n# TYPE {HTTP_ERRORS_COUNTER} counter\\n';
    for (const [k, count] of errCounts.entries()) {{
      const [method, route, status] = k.split('|');
      out += `{HTTP_ERRORS_COUNTER}{{method="${{method}}",route="${{route}}",status_code="${{status}}"}} ${{count}}\\n`;
    }}
    out += '# HELP {HTTP_DURATION_HISTOGRAM} HTTP request duration in seconds.\\n# TYPE {HTTP_DURATION_HISTOGRAM} histogram\\n';
    for (const [k, count] of durCount.entries()) {{
      const [method, route] = k.split('|');
      const b = durBuckets.get(k) || [];
      for (let i = 0; i < LATENCY_BUCKETS.length; i++) {{
        out += `{HTTP_DURATION_HISTOGRAM}_bucket{{method="${{method}}",route="${{route}}",le="${{LATENCY_BUCKETS[i]}}"}} ${{b[i] || 0}}\\n`;
      }}
      out += `{HTTP_DURATION_HISTOGRAM}_bucket{{method="${{method}}",route="${{route}}",le="+Inf"}} ${{count}}\\n`;
      out += `{HTTP_DURATION_HISTOGRAM}_sum{{method="${{method}}",route="${{route}}"}} ${{(durSum.get(k) || 0).toFixed(6)}}\\n`;
      out += `{HTTP_DURATION_HISTOGRAM}_count{{method="${{method}}",route="${{route}}"}} ${{count}}\\n`;
    }}
    return out;
  }}

  function metricsEndpoint(_req, res) {{
    res.setHeader('Content-Type', 'text/plain; version=0.0.4; charset=utf-8');
    res.end(generateMetrics());
  }}

  module.exports = {{ telemetryMiddleware, metricsEndpoint, generateMetrics }};
}}
"""


def get_python_monitoring_file_content(app_name: str = "") -> str:
    """Generate a Python monitoring.py module (prometheus_client with safe real-metrics fallback)."""
    buckets_repr = repr(HTTP_LATENCY_BUCKETS)
    return f'''# ======================================================================
# PYTHON OBSERVABILITY MODULE (Unified app_http_* Contract)
# Uses official `prometheus_client` if installed; otherwise falls back cleanly
# without crashing or emitting fake baseline series.
# Supports Flask and FastAPI / Starlette.
# ======================================================================
from __future__ import annotations

import os
import sys
import time

LATENCY_BUCKETS = {buckets_repr}

try:
    from prometheus_client import (
        CONTENT_TYPE_LATEST,
        Counter,
        Gauge,
        Histogram,
        REGISTRY,
        generate_latest,
        make_asgi_app,
    )
    HAS_PROM_CLIENT = True
except ImportError:
    HAS_PROM_CLIENT = False
    CONTENT_TYPE_LATEST = "text/plain; version=0.0.4; charset=utf-8"

if HAS_PROM_CLIENT:
    APP_HTTP_REQUESTS = Counter(
        "{HTTP_REQUESTS_COUNTER}",
        "Total HTTP requests processed by method, route template, and status code",
        ["method", "route", "status_code"],
    )
    APP_HTTP_ERRORS = Counter(
        "{HTTP_ERRORS_COUNTER}",
        "Total HTTP 5xx responses processed",
        ["method", "route", "status_code"],
    )
    APP_HTTP_DURATION = Histogram(
        "{HTTP_DURATION_HISTOGRAM}",
        "HTTP request duration in seconds",
        ["method", "route"],
        buckets=LATENCY_BUCKETS,
    )
    _FALLBACK_RSS_GAUGE = None
    if os.name == "nt":
        try:
            import psutil  # type: ignore
            _proc = psutil.Process(os.getpid())
            _FALLBACK_RSS_GAUGE = Gauge(
                "process_resident_memory_bytes",
                "Current process resident memory size in bytes (psutil)",
            )
            _FALLBACK_RSS_GAUGE.set_function(lambda: _proc.memory_info().rss)
        except Exception:
            _FALLBACK_RSS_GAUGE = None

    def record_http_request(method: str, route: str, status_code: int | str, duration_sec: float) -> None:
        status_str = str(status_code)
        APP_HTTP_REQUESTS.labels(method, route, status_str).inc()
        APP_HTTP_DURATION.labels(method, route).observe(max(0.0, float(duration_sec)))
        try:
            if int(status_code) >= 500:
                APP_HTTP_ERRORS.labels(method, route, status_str).inc()
        except (TypeError, ValueError):
            pass

    def _render_metrics() -> bytes:
        return generate_latest(REGISTRY)
else:
    _START_TIME = time.time()
    _REQ_COUNTS: dict[tuple[str, str, str], int] = {{}}
    _ERR_COUNTS: dict[tuple[str, str, str], int] = {{}}
    _DUR_SUM: dict[tuple[str, str], float] = {{}}
    _DUR_COUNT: dict[tuple[str, str], int] = {{}}
    _DUR_BUCKETS: dict[tuple[str, str], list[int]] = {{}}

    def _current_rss_bytes() -> int:
        try:
            with open("/proc/self/statm", "r", encoding="utf-8") as fh:
                pages = int(fh.read().split()[1])
                return pages * os.sysconf("SC_PAGE_SIZE")
        except Exception:
            pass
        try:
            import psutil  # type: ignore
            return int(psutil.Process(os.getpid()).memory_info().rss)
        except Exception:
            return 0

    def record_http_request(method: str, route: str, status_code: int | str, duration_sec: float) -> None:
        status_str = str(status_code)
        r_key = (method, route, status_str)
        d_key = (method, route)
        _REQ_COUNTS[r_key] = _REQ_COUNTS.get(r_key, 0) + 1
        try:
            if int(status_code) >= 500:
                _ERR_COUNTS[r_key] = _ERR_COUNTS.get(r_key, 0) + 1
        except (TypeError, ValueError):
            pass
        _DUR_SUM[d_key] = _DUR_SUM.get(d_key, 0.0) + max(0.0, float(duration_sec))
        _DUR_COUNT[d_key] = _DUR_COUNT.get(d_key, 0) + 1
        if d_key not in _DUR_BUCKETS:
            _DUR_BUCKETS[d_key] = [0] * len(LATENCY_BUCKETS)
        for idx, le in enumerate(LATENCY_BUCKETS):
            if duration_sec <= le:
                _DUR_BUCKETS[d_key][idx] += 1

    def _render_metrics() -> bytes:
        cpu = os.times()
        v = sys.version_info
        lines = [
            "# HELP process_cpu_seconds_total Total CPU time in seconds.",
            "# TYPE process_cpu_seconds_total counter",
            f"process_cpu_seconds_total {{cpu.user + cpu.system:.6f}}",
            "# HELP process_resident_memory_bytes Resident memory size in bytes.",
            "# TYPE process_resident_memory_bytes gauge",
            f"process_resident_memory_bytes {{_current_rss_bytes()}}",
            "# HELP process_start_time_seconds Start time of the process since unix epoch in seconds.",
            "# TYPE process_start_time_seconds gauge",
            f"process_start_time_seconds {{int(_START_TIME)}}",
            "# HELP python_info Python runtime info.",
            "# TYPE python_info gauge",
            f'python_info{{{{version="{{v.major}}.{{v.minor}}.{{v.micro}}"}}}} 1',
            "# HELP {HTTP_REQUESTS_COUNTER} Total HTTP requests.",
            "# TYPE {HTTP_REQUESTS_COUNTER} counter",
        ]
        for (method, route, status_str), cnt in _REQ_COUNTS.items():
            lines.append(f'{HTTP_REQUESTS_COUNTER}{{{{method="{{method}}",route="{{route}}",status_code="{{status_str}}"}}}} {{cnt}}')
        lines.extend([
            "# HELP {HTTP_ERRORS_COUNTER} Total HTTP 5xx responses.",
            "# TYPE {HTTP_ERRORS_COUNTER} counter",
        ])
        for (method, route, status_str), cnt in _ERR_COUNTS.items():
            lines.append(f'{HTTP_ERRORS_COUNTER}{{{{method="{{method}}",route="{{route}}",status_code="{{status_str}}"}}}} {{cnt}}')
        lines.extend([
            "# HELP {HTTP_DURATION_HISTOGRAM} HTTP request duration in seconds.",
            "# TYPE {HTTP_DURATION_HISTOGRAM} histogram",
        ])
        for d_key, cnt in _DUR_COUNT.items():
            method, route = d_key
            b = _DUR_BUCKETS.get(d_key, [0] * len(LATENCY_BUCKETS))
            for idx, le in enumerate(LATENCY_BUCKETS):
                lines.append(f'{HTTP_DURATION_HISTOGRAM}_bucket{{{{method="{{method}}",route="{{route}}",le="{{le}}"}}}} {{b[idx]}}')
            lines.append(f'{HTTP_DURATION_HISTOGRAM}_bucket{{{{method="{{method}}",route="{{route}}",le="+Inf"}}}} {{cnt}}')
            lines.append(f'{HTTP_DURATION_HISTOGRAM}_sum{{{{method="{{method}}",route="{{route}}"}}}} {{_DUR_SUM.get(d_key, 0.0):.6f}}')
            lines.append(f'{HTTP_DURATION_HISTOGRAM}_count{{{{method="{{method}}",route="{{route}}"}}}} {{cnt}}')
        return ("\\n".join(lines) + "\\n").encode("utf-8")


def init_monitoring(app) -> bool:
    """Attach unified Prometheus instrumentation to a Flask or FastAPI/Starlette app."""
    if hasattr(app, "before_request") and hasattr(app, "after_request") and hasattr(app, "route"):
        from flask import Response, request

        @app.before_request
        def _umb_before_request():
            request._umb_start_time = time.perf_counter()

        @app.after_request
        def _umb_after_request(response):
            if request.path != "/metrics":
                started = getattr(request, "_umb_start_time", None)
                duration = (time.perf_counter() - started) if started is not None else 0.0
                route = request.url_rule.rule if getattr(request, "url_rule", None) else "unmatched"
                record_http_request(request.method, route, response.status_code, duration)
            return response

        if "/metrics" not in {{rule.rule for rule in app.url_map.iter_rules()}}:
            @app.route("/metrics")
            def _umb_metrics():
                return Response(_render_metrics(), mimetype=CONTENT_TYPE_LATEST)
        return True

    if hasattr(app, "middleware") and hasattr(app, "mount"):
        @app.middleware("http")
        async def _umb_asgi_middleware(request, call_next):
            if request.url.path == "/metrics":
                return await call_next(request)
            started = time.perf_counter()
            status_code = 500
            try:
                response = await call_next(request)
                status_code = response.status_code
                return response
            finally:
                route_obj = request.scope.get("route")
                route_template = getattr(route_obj, "path", "unmatched")
                record_http_request(request.method, route_template, status_code, time.perf_counter() - started)

        if HAS_PROM_CLIENT:
            app.mount("/metrics", make_asgi_app(registry=REGISTRY))
        else:
            from starlette.responses import Response as StarletteResponse
            @app.get("/metrics")
            async def _umb_metrics():
                return StarletteResponse(_render_metrics(), media_type=CONTENT_TYPE_LATEST)
        return True

    return False


class UmbMetricsMiddleware:
    """Django middleware (new-style). Records the app_http_* contract and serves /metrics itself.

    /metrics is answered before Django validates the Host header, so Prometheus scraping
    host.docker.internal works even when ALLOWED_HOSTS does not list it.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path == "/metrics" and request.method in ("GET", "HEAD"):
            from django.http import HttpResponse
            return HttpResponse(_render_metrics(), content_type=CONTENT_TYPE_LATEST)
        started = time.perf_counter()
        status_code = 500
        try:
            response = self.get_response(request)
            status_code = response.status_code
            return response
        finally:
            match = getattr(request, "resolver_match", None)
            route = getattr(match, "route", None) if match is not None else None
            route = ("/" + str(route).lstrip("/")) if route is not None else "unmatched"
            record_http_request(request.method, route, status_code, time.perf_counter() - started)
'''


def get_go_monitoring_file_content(app_name: str = "") -> str:
    """Generate a Go monitoring.go module backed by official prometheus/client_golang."""
    buckets_go = ", ".join(str(b) for b in HTTP_LATENCY_BUCKETS)
    return f"""// ======================================================================
// GO OBSERVABILITY MODULE (Unified app_http_* Contract via prometheus/client_golang)
// Install dependency: go get github.com/prometheus/client_golang/prometheus
// ======================================================================
package main

import (
\t"net/http"
\t"strconv"
\t"time"

\t"github.com/prometheus/client_golang/prometheus"
\t"github.com/prometheus/client_golang/prometheus/collectors"
\t"github.com/prometheus/client_golang/prometheus/promhttp"
)

var (
\tMonitoringRegistry = prometheus.NewRegistry()

\tHTTPRequestsTotal = prometheus.NewCounterVec(
\t\tprometheus.CounterOpts{{
\t\t\tName: "{HTTP_REQUESTS_COUNTER}",
\t\t\tHelp: "Total HTTP requests processed by method, route template, and status code",
\t\t}},
\t\t[]string{{"method", "route", "status_code"}},
\t)

\tHTTPErrorsTotal = prometheus.NewCounterVec(
\t\tprometheus.CounterOpts{{
\t\t\tName: "{HTTP_ERRORS_COUNTER}",
\t\t\tHelp: "Total HTTP 5xx error responses",
\t\t}},
\t\t[]string{{"method", "route", "status_code"}},
\t)

\tHTTPRequestDuration = prometheus.NewHistogramVec(
\t\tprometheus.HistogramOpts{{
\t\t\tName:    "{HTTP_DURATION_HISTOGRAM}",
\t\t\tHelp:    "HTTP request duration in seconds",
\t\t\tBuckets: []float64{{{buckets_go}}},
\t\t}},
\t\t[]string{{"method", "route"}},
\t)
)

func init() {{
\tMonitoringRegistry.MustRegister(
\t\tcollectors.NewGoCollector(),
\t\tcollectors.NewProcessCollector(collectors.ProcessCollectorOpts{{}}),
\t\tHTTPRequestsTotal,
\t\tHTTPErrorsTotal,
\t\tHTTPRequestDuration,
\t)
}}

type telemetryStatusWriter struct {{
\thttp.ResponseWriter
\tstatus int
}}

func (w *telemetryStatusWriter) WriteHeader(status int) {{
\tw.status = status
\tw.ResponseWriter.WriteHeader(status)
}}

// TelemetryMiddleware instruments an http.Handler with a fixed route template.
func TelemetryMiddleware(routeTemplate string, next http.Handler) http.Handler {{
\treturn http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {{
\t\tif r.URL.Path == "/metrics" {{
\t\t\tnext.ServeHTTP(w, r)
\t\t\treturn
\t\t}}
\t\tstarted := time.Now()
\t\tsw := &telemetryStatusWriter{{ResponseWriter: w, status: http.StatusOK}}
\t\tnext.ServeHTTP(sw, r)

\t\tstatusStr := strconv.Itoa(sw.status)
\t\tHTTPRequestsTotal.WithLabelValues(r.Method, routeTemplate, statusStr).Inc()
\t\tif sw.status >= 500 {{
\t\t\tHTTPErrorsTotal.WithLabelValues(r.Method, routeTemplate, statusStr).Inc()
\t\t}}
\t\tHTTPRequestDuration.WithLabelValues(r.Method, routeTemplate).Observe(time.Since(started).Seconds())
\t}})
}}

// MetricsHandler serves Prometheus exposition metrics using promhttp.
func MetricsHandler() http.Handler {{
\treturn promhttp.HandlerFor(MonitoringRegistry, promhttp.HandlerOpts{{}})
}}
"""
