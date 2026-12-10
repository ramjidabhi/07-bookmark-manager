"""Grafana Dashboards-as-Code Builder (Prometheus + Grafana Core).

Generates parameterized Grafana schemaVersion 39 JSON dashboards with:
- `$project` and `$environment` template variables
- Unified `app_http_*` contract (or auto-detected Micrometer/OTel/Flask/Django)
- Process CPU & RSS memory panels
"""
from __future__ import annotations

import re

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from .telemetry_contract import promql_for_contract

PROM_DATASOURCE = {"type": "prometheus", "uid": "prometheus"}


@dataclass
class PromTarget:
    expr: str
    legend_format: str = "{{project_id}}"
    ref_id: str = "A"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "refId": self.ref_id,
            "datasource": PROM_DATASOURCE,
            "editorMode": "code",
            "expr": self.expr,
            "legendFormat": self.legend_format,
            "range": True,
        }


@dataclass
class TemplateVariable:
    name: str
    label: str
    query: str
    current_text: str = "All"
    current_value: str = "$__all"
    include_all: bool = True
    multi: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "allValue": ".*" if self.include_all else "",
            "current": {"selected": True, "text": self.current_text, "value": self.current_value},
            "datasource": PROM_DATASOURCE,
            "definition": self.query,
            "hide": 0,
            "includeAll": self.include_all,
            "label": self.label,
            "multi": self.multi,
            "name": self.name,
            "options": [],
            "query": {"query": self.query, "refId": "StandardVariableQuery"},
            "refresh": 1,
            "regex": "",
            "sort": 1,
            "type": "query",
        }


@dataclass
class PanelBuilder:
    panel_id: int
    title: str
    kind: str = "timeseries"
    unit: str = "short"
    x: int = 0
    y: int = 0
    w: int = 12
    h: int = 7
    description: str = ""
    targets: List[PromTarget] = field(default_factory=list)
    thresholds: Optional[List[Dict[str, Any]]] = None
    mappings: Optional[List[Dict[str, Any]]] = None

    def to_dict(self) -> Dict[str, Any]:
        defaults: Dict[str, Any] = {
            "unit": self.unit,
            "color": {"mode": "thresholds" if self.thresholds else "palette-classic"},
        }
        if self.thresholds:
            defaults["thresholds"] = {"mode": "absolute", "steps": self.thresholds}
        if self.mappings:
            defaults["mappings"] = self.mappings

        if self.kind == "stat":
            options: Dict[str, Any] = {
                "reduceOptions": {"values": False, "calcs": ["lastNotNull"], "fields": ""},
                "orientation": "auto",
                "textMode": "auto",
                "colorMode": "background" if self.mappings else "value",
                "graphMode": "none" if self.mappings else "area",
                "justifyMode": "auto",
            }
        else:
            defaults["custom"] = {
                "drawStyle": "line",
                "lineInterpolation": "smooth",
                "lineWidth": 2,
                "fillOpacity": 15,
            }
            options = {
                "legend": {"displayMode": "list", "placement": "bottom"},
                "tooltip": {"mode": "single"},
            }

        return {
            "id": self.panel_id,
            "type": self.kind,
            "title": self.title,
            "description": self.description,
            "datasource": PROM_DATASOURCE,
            "gridPos": {"h": self.h, "w": self.w, "x": self.x, "y": self.y},
            "targets": [t.to_dict() for t in self.targets],
            "fieldConfig": {"defaults": defaults, "overrides": []},
            "options": options,
        }


@dataclass
class DashboardBuilder:
    title: str
    uid: str
    tags: List[str] = field(default_factory=list)
    description: str = ""
    refresh: str = "10s"
    time_from: str = "now-1h"
    time_to: str = "now"
    variables: List[TemplateVariable] = field(default_factory=list)
    panels: List[Dict[str, Any]] = field(default_factory=list)
    _next_id: int = 1
    _cursor_y: int = 0

    def add_row(self, title: str) -> None:
        self.panels.append({
            "id": self._next_id,
            "type": "row",
            "title": title,
            "collapsed": False,
            "gridPos": {"h": 1, "w": 24, "x": 0, "y": self._cursor_y},
        })
        self._next_id += 1
        self._cursor_y += 1

    def add_panel(self, panel: PanelBuilder) -> None:
        panel.panel_id = self._next_id
        self._next_id += 1
        self.panels.append(panel.to_dict())

    def advance_y(self, rows: int) -> int:
        y = self._cursor_y
        self._cursor_y += rows
        return y

    def build(self) -> Dict[str, Any]:
        return {
            "__requires": [
                {"type": "grafana", "id": "grafana", "name": "Grafana", "version": "11.0.0"},
                {"type": "datasource", "id": "prometheus", "name": "Prometheus", "version": "1.0.0"},
            ],
            "annotations": {
                "list": [
                    {
                        "builtIn": 1,
                        "datasource": {"type": "grafana", "uid": "-- Grafana --"},
                        "enable": True,
                        "hide": True,
                        "iconColor": "rgba(0, 211, 255, 1)",
                        "name": "Annotations & Alerts",
                        "type": "dashboard",
                    }
                ]
            },
            "description": self.description,
            "editable": True,
            "fiscalYearStartMonth": 0,
            "graphTooltip": 1,
            "id": None,
            "links": [],
            "liveNow": False,
            "panels": self.panels,
            "refresh": self.refresh,
            "schemaVersion": 39,
            "style": "dark",
            "tags": self.tags,
            "templating": {"list": [v.to_dict() for v in self.variables]},
            "time": {"from": self.time_from, "to": self.time_to},
            "timepicker": {"refresh_intervals": ["5s", "10s", "30s", "1m", "5m"]},
            "timezone": "browser",
            "title": self.title,
            "uid": self.uid,
            "version": 1,
        }


def _up_status_mappings() -> List[Dict[str, Any]]:
    return [
        {
            "type": "value",
            "options": {
                "0": {"color": "red", "text": "DOWN"},
                "1": {"color": "green", "text": "UP"},
            },
        }
    ]


def _up_thresholds() -> List[Dict[str, Any]]:
    return [{"color": "red", "value": None}, {"color": "green", "value": 1}]


def build_project_dashboard(
    report: Dict[str, Any],
    *,
    environment: str = "development",
    metrics_target: Optional[str] = None,
    detected_contract: str = "umb",
    readiness: Optional[Dict[str, Any]] = None,
    hide_unavailable_panels: bool = False,
    db_specs: Optional[List[Dict[str, Any]]] = None,
    **_ignored: Any,
) -> Dict[str, Any]:
    """Generate a clean Prometheus + Grafana project dashboard with $project and $environment."""
    pid = report["project_id"]
    pname = report["project_name"]
    contract = detected_contract if detected_contract != "none" else "umb"
    selector = 'project_id=~"$project", environment=~"$environment"'
    q = promql_for_contract(contract, selector)
    panel_states = (readiness or {}).get("panels", {})

    def is_panel_allowed(key: str) -> bool:
        if not hide_unavailable_panels or key not in panel_states:
            return True
        return panel_states[key].get("state") == "Available"

    db = DashboardBuilder(
        title=f"{pname} - Project Monitoring",
        uid=f"umb-{pid[:36]}",
        tags=["universal-monitoring-builder", pid],
        description=f"Prometheus + Grafana dashboard for {pname} (contract={contract}).",
        variables=[
            TemplateVariable(
                name="project",
                label="Project",
                query="label_values(up, project_id)",
                current_text=pid,
                current_value=pid,
                include_all=False,
            ),
            TemplateVariable(
                name="environment",
                label="Environment",
                query='label_values(up{project_id=~"$project"}, environment)',
                current_text=environment,
                current_value=environment,
                include_all=True,
            ),
        ],
    )

    db.add_row("1. Target Availability & Scrape Health")
    y = db.advance_y(5)
    db.add_panel(PanelBuilder(
        panel_id=0,
        title="Metrics endpoint status (1 = UP)",
        kind="stat",
        x=0, y=y, w=8, h=5,
        description="Shows whether Prometheus can scrape the application /metrics target.",
        targets=[PromTarget(f'max(up{{{selector},component="application"}})')],
        thresholds=_up_thresholds(),
        mappings=_up_status_mappings(),
    ))
    db.add_panel(PanelBuilder(
        panel_id=0,
        title="Scrape duration",
        kind="stat",
        unit="s",
        x=8, y=y, w=8, h=5,
        targets=[PromTarget(f'max(scrape_duration_seconds{{{selector},component="application"}})')],
    ))
    db.add_panel(PanelBuilder(
        panel_id=0,
        title="Samples scraped",
        kind="stat",
        x=16, y=y, w=8, h=5,
        targets=[PromTarget(f'max(scrape_samples_scraped{{{selector},component="application"}})')],
    ))

    if metrics_target and is_panel_allowed("http_requests"):
        db.add_row(f"2. Application RED Metrics ({contract} contract)")
        y = db.advance_y(7)
        db.add_panel(PanelBuilder(
            panel_id=0,
            title="Application HTTP requests / second",
            kind="timeseries",
            unit="reqps",
            x=0, y=y, w=12, h=7,
            targets=[PromTarget(q["rps"])],
        ))
        db.add_panel(PanelBuilder(
            panel_id=0,
            title="Application HTTP 5xx / second",
            kind="timeseries",
            unit="reqps",
            x=12, y=y, w=12, h=7,
            targets=[PromTarget(q["error_rps"])],
        ))
        if is_panel_allowed("p95_latency"):
            y = db.advance_y(7)
            db.add_panel(PanelBuilder(
                panel_id=0,
                title="Application p95 request latency",
                kind="timeseries",
                unit="s",
                x=0, y=y, w=12, h=7,
                targets=[
                    PromTarget(q["p95_latency"], legend_format="p95", ref_id="A"),
                    PromTarget(q["p50_latency"], legend_format="p50", ref_id="B"),
                ],
            ))
            db.add_panel(PanelBuilder(
                panel_id=0,
                title="Requests by route template",
                kind="timeseries",
                unit="reqps",
                x=12, y=y, w=12, h=7,
                targets=[PromTarget(q["rps_by_route"], legend_format="{{" + q["route_label"] + "}}")],
            ))

    if metrics_target and is_panel_allowed("process_resources"):
        db.add_row("3. Process CPU & Memory")
        y = db.advance_y(7)
        db.add_panel(PanelBuilder(
            panel_id=0,
            title="Process CPU usage (%)",
            kind="timeseries",
            unit="percent",
            x=0, y=y, w=12, h=7,
            targets=[PromTarget(f'sum(rate(process_cpu_seconds_total{{{selector},component="application"}}[2m])) * 100')],
        ))
        db.add_panel(PanelBuilder(
            panel_id=0,
            title="Process resident memory (RSS)",
            kind="timeseries",
            unit="bytes",
            x=12, y=y, w=12, h=7,
            targets=[PromTarget(f'max(process_resident_memory_bytes{{{selector},component="application"}})')],
        ))

    for spec in db_specs or []:
        db.add_row(f"4. Database: {spec['label']} (exporter)")
        y = db.advance_y(7)
        panels = spec["panels"]
        width = max(3, (20 // max(1, len(panels))))
        db.add_panel(PanelBuilder(
            panel_id=0,
            title=f"{spec['label']} exporter status",
            kind="stat",
            x=0, y=y, w=4, h=7,
            description=f"{spec['up_metric']} from the {spec['label']} exporter (1 = database reachable).",
            targets=[PromTarget(f'max({spec["up_metric"]}{{{selector},component="database"}})')],
            thresholds=_up_thresholds(),
            mappings=_up_status_mappings(),
        ))
        for index, (title, expr, unit, kind) in enumerate(panels):
            selected = _inject_selector(expr, f'{selector},component="database"')
            by = re.search(r"by \((\w+)\)", expr)
            db.add_panel(PanelBuilder(
                panel_id=0,
                title=title,
                kind=kind,
                unit=unit,
                x=4 + index * width, y=y, w=width, h=7,
                targets=[PromTarget(selected, legend_format="{{" + by.group(1) + "}}" if by else "")],
            ))

    return db.build()


_METRIC_TOKEN = re.compile(r"\b((?:redis|pg|mysql|mongodb|memcached)_[a-zA-Z0-9_]+)(\{[^}]*\})?")


def _inject_selector(expr: str, selector: str) -> str:
    """Add a label selector to every exporter metric in `expr`, merging with existing matchers."""
    def repl(m: "re.Match[str]") -> str:
        name, existing = m.group(1), m.group(2)
        if existing:
            return f"{name}{{{selector},{existing[1:-1]}}}"
        return f"{name}{{{selector}}}"
    return _METRIC_TOKEN.sub(repl, expr)


def build_master_universal_dashboard() -> Dict[str, Any]:
    """Build the central Universal Multi-Project Dashboard using $project and $environment."""
    selector = 'project_id=~"$project", environment=~"$environment"'
    q = promql_for_contract("umb", selector)
    db = DashboardBuilder(
        title="Universal Multi-Project Prometheus Dashboard",
        uid="universal-app-dashboard",
        tags=["universal", "unified-contract", "prometheus"],
        description="Unified Golden Signals dashboard parameterized by $project and $environment.",
        refresh="10s",
        time_from="now-30m",
        variables=[
            TemplateVariable(
                name="project",
                label="Project",
                query="label_values(up, project_id)",
                current_text="All",
                current_value="$__all",
                include_all=True,
            ),
            TemplateVariable(
                name="environment",
                label="Environment",
                query='label_values(up{project_id=~"$project"}, environment)',
                current_text="All",
                current_value="$__all",
                include_all=True,
            ),
        ],
    )

    db.add_row("1. Golden Signals & Availability")
    y = db.advance_y(5)
    db.add_panel(PanelBuilder(
        panel_id=0, title="Metrics Target Status", kind="stat", x=0, y=y, w=8, h=5,
        targets=[PromTarget(f'max(up{{{selector},component="application"}})')],
        thresholds=_up_thresholds(), mappings=_up_status_mappings(),
    ))
    db.add_panel(PanelBuilder(
        panel_id=0, title="Total Request Rate (RPS)", kind="stat", unit="reqps", x=8, y=y, w=8, h=5,
        targets=[PromTarget(q["rps"])],
    ))
    db.add_panel(PanelBuilder(
        panel_id=0, title="5xx Error Rate (%)", kind="stat", unit="percent", x=16, y=y, w=8, h=5,
        targets=[PromTarget(q["error_rate_pct"])],
        thresholds=[{"color": "green", "value": None}, {"color": "yellow", "value": 1}, {"color": "red", "value": 5}],
    ))

    db.add_row("2. HTTP Traffic & Latency (Unified app_http_* Contract)")
    y = db.advance_y(7)
    db.add_panel(PanelBuilder(
        panel_id=0, title="Request Rate by Route", kind="timeseries", unit="reqps", x=0, y=y, w=12, h=7,
        targets=[PromTarget(q["rps_by_route"], legend_format="{{project_id}} {{route}}")],
    ))
    db.add_panel(PanelBuilder(
        panel_id=0, title="Latency Quantiles (p95 & p50)", kind="timeseries", unit="s", x=12, y=y, w=12, h=7,
        targets=[
            PromTarget(q["p95_latency"], legend_format="p95", ref_id="A"),
            PromTarget(q["p50_latency"], legend_format="p50", ref_id="B"),
        ],
    ))

    db.add_row("3. Process Resources")
    y = db.advance_y(7)
    db.add_panel(PanelBuilder(
        panel_id=0, title="Process CPU (%)", kind="timeseries", unit="percent", x=0, y=y, w=12, h=7,
        targets=[PromTarget(f'sum by (project_id) (rate(process_cpu_seconds_total{{{selector}}}[2m])) * 100')],
    ))
    db.add_panel(PanelBuilder(
        panel_id=0, title="Process Resident Memory (RSS)", kind="timeseries", unit="bytes", x=12, y=y, w=12, h=7,
        targets=[PromTarget(f'max by (project_id) (process_resident_memory_bytes{{{selector}}})')],
    ))

    return db.build()


def build_nodejs_dashboard() -> Dict[str, Any]:
    """Build parameterized Node.js runtime dashboard (no hardcoded app names)."""
    selector = 'project_id=~"$project", instance=~"$instance"'
    db = DashboardBuilder(
        title="Node.js Runtime & HTTP Dashboard",
        uid="PTSqcpJWk",
        tags=["nodejs", "unified-contract"],
        description="Parameterized Node.js V8 heap, event loop, and unified app_http_* RED dashboard.",
        variables=[
            TemplateVariable(
                name="project",
                label="Project",
                query="label_values(nodejs_version_info, project_id)",
                current_text="All",
                current_value="$__all",
                include_all=True,
            ),
            TemplateVariable(
                name="instance",
                label="Instance",
                query='label_values(nodejs_version_info{project_id=~"$project"}, instance)',
                current_text="All",
                current_value="$__all",
                include_all=True,
                multi=True,
            ),
        ],
    )
    db.add_row("1. Node.js Availability & Event Loop")
    y = db.advance_y(5)
    db.add_panel(PanelBuilder(
        panel_id=0, title="Service Status", kind="stat", x=0, y=y, w=6, h=5,
        targets=[PromTarget(f'max(up{{{selector}}})')],
        thresholds=_up_thresholds(), mappings=_up_status_mappings(),
    ))
    db.add_panel(PanelBuilder(
        panel_id=0, title="Total HTTP Requests", kind="stat", x=6, y=y, w=6, h=5,
        targets=[PromTarget(f'sum(app_http_requests_total{{{selector}}})')],
    ))
    db.add_panel(PanelBuilder(
        panel_id=0, title="Event Loop Lag", kind="timeseries", unit="s", x=12, y=y, w=12, h=5,
        targets=[PromTarget(f'nodejs_eventloop_lag_seconds{{{selector}}}', legend_format="{{instance}}")],
    ))

    db.add_row("2. Process CPU, RSS & V8 Heap")
    y = db.advance_y(7)
    db.add_panel(PanelBuilder(
        panel_id=0, title="Process CPU Usage (%)", kind="timeseries", unit="percent", x=0, y=y, w=12, h=7,
        targets=[
            PromTarget(f'rate(process_cpu_user_seconds_total{{{selector}}}[2m]) * 100', legend_format="User - {{instance}}", ref_id="A"),
            PromTarget(f'rate(process_cpu_system_seconds_total{{{selector}}}[2m]) * 100', legend_format="Sys - {{instance}}", ref_id="B"),
        ],
    ))
    db.add_panel(PanelBuilder(
        panel_id=0, title="Memory & V8 Heap Used", kind="timeseries", unit="bytes", x=12, y=y, w=12, h=7,
        targets=[
            PromTarget(f'process_resident_memory_bytes{{{selector}}}', legend_format="RSS - {{instance}}", ref_id="A"),
            PromTarget(f'nodejs_heap_size_used_bytes{{{selector}}}', legend_format="Heap Used - {{instance}}", ref_id="B"),
        ],
    ))
    return db.build()


def sync_central_dashboards(dashboards_dir: Path) -> List[Path]:
    """Write the central provisioned dashboards cleanly from Python Dashboard-as-Code builders."""
    dashboards_dir.mkdir(parents=True, exist_ok=True)
    written: List[Path] = []
    for path, payload in (
        (dashboards_dir / "universal-app-dashboard.json", build_master_universal_dashboard()),
        (dashboards_dir / "nodejs-dashboard.json", build_nodejs_dashboard()),
    ):
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        written.append(path)
    return written
