"""Additional instrumentation generators: dependency-free Go (net/http + Gin adapter)."""
from __future__ import annotations

from pathlib import Path
from typing import Dict

from .telemetry_contract import (
    HTTP_DURATION_HISTOGRAM,
    HTTP_ERRORS_COUNTER,
    HTTP_LATENCY_BUCKETS,
    HTTP_REQUESTS_COUNTER,
)

GO_TEMPLATE_DIR = Path(__file__).resolve().parent / "templates" / "go"

# Rendered file name -> template file name.
GO_CORE_FILES = {
    "umb_monitoring.go": "umb_monitoring.go.tmpl",
    "umb_monitoring_proc_unix.go": "umb_monitoring_proc_unix.go.tmpl",
    "umb_monitoring_proc_windows.go": "umb_monitoring_proc_windows.go.tmpl",
    "umb_monitoring_pattern.go": "umb_monitoring_pattern.go.tmpl",
    "umb_monitoring_pattern_old.go": "umb_monitoring_pattern_old.go.tmpl",
}
GO_GIN_FILES = {"umb_monitoring_gin.go": "umb_monitoring_gin.go.tmpl"}


def _render(template: str, package: str) -> str:
    buckets = ", ".join(repr(float(b)) if float(b) != int(b) else f"{float(b):.1f}" for b in HTTP_LATENCY_BUCKETS)
    return (
        template
        .replace("__PKG__", package)
        .replace("__BUCKETS__", buckets)
        .replace("__REQ__", HTTP_REQUESTS_COUNTER)
        .replace("__ERR__", HTTP_ERRORS_COUNTER)
        .replace("__DUR__", HTTP_DURATION_HISTOGRAM)
    )


def render_go_files(package: str = "main", with_gin: bool = False) -> Dict[str, str]:
    """Return {filename: go source} for the dependency-free Go monitoring module."""
    files = dict(GO_CORE_FILES)
    if with_gin:
        files.update(GO_GIN_FILES)
    return {
        name: _render((GO_TEMPLATE_DIR / tmpl).read_text(encoding="utf-8"), package)
        for name, tmpl in files.items()
    }
