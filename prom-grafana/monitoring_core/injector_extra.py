"""Opt-in source injection for Go, Django, Spring Boot, ASP.NET Core and ESM/TypeScript Express.

Every edit is:
  * validated (gofmt -e for Go, ast.parse for Python, XML parse for pom.xml / csproj),
  * wrapped in BEGIN/END auto-monitoring markers (or the self-describing `umbWrap(` call for Go),
  * recorded in `<project>/.monitoring/injection.json` so `--revert` removes exactly what was added.
Nothing here touches secrets or .env files, and a failed validation rolls every file back.
"""
from __future__ import annotations

import ast
import json
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .colors import Colors, error, log, success, warn
from .telemetry_extra import GO_CORE_FILES, GO_GIN_FILES, render_go_files

MARK_BEGIN = "BEGIN auto-monitoring"
MARK_END = "END auto-monitoring"
INJECTION_MANIFEST = Path(".monitoring") / "injection.json"
OUR_PYTHON_MODULE_MARKER = "Unified app_http_* Contract"
SKIP_DIRS = {"vendor", "node_modules", ".git", ".venv", "venv", "__pycache__", "dist", "build", "target", "bin", "obj", ".monitoring", "prom-grafana"}

PROMETHEUS_NET_VERSION = "8.2.1"


# --------------------------------------------------------------------------------------
# manifest helpers
# --------------------------------------------------------------------------------------
def _manifest_path(project_dir: Path) -> Path:
    return project_dir / INJECTION_MANIFEST


def load_injection_manifest(project_dir: Path) -> Dict[str, List[str]]:
    path = _manifest_path(project_dir)
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {"edited": list(data.get("edited", [])), "created": list(data.get("created", []))}
        except (OSError, json.JSONDecodeError):
            pass
    return {"edited": [], "created": []}


def record_injection(project_dir: Path, edited: Iterable[Path] = (), created: Iterable[Path] = ()) -> None:
    data = load_injection_manifest(project_dir)

    def rel(p: Path) -> str:
        try:
            return p.resolve().relative_to(project_dir.resolve()).as_posix()
        except ValueError:
            return str(p)

    for p in edited:
        if rel(p) not in data["edited"]:
            data["edited"].append(rel(p))
    for p in created:
        if rel(p) not in data["created"]:
            data["created"].append(rel(p))
    path = _manifest_path(project_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


_MARKER_BLOCK_RES = (
    re.compile(r"[ \t]*//[ \t]*BEGIN auto-monitoring.*?//[ \t]*END auto-monitoring[ \t]*\r?\n?", re.S),
    re.compile(r"[ \t]*#[ \t]*BEGIN auto-monitoring.*?#[ \t]*END auto-monitoring[ \t]*\r?\n?", re.S),
    re.compile(r"[ \t]*<!--[ \t]*BEGIN auto-monitoring[ \t]*-->.*?<!--[ \t]*END auto-monitoring[ \t]*-->[ \t]*\r?\n?", re.S),
)


def strip_marker_blocks(text: str) -> str:
    for rx in _MARKER_BLOCK_RES:
        text = rx.sub("", text)
    return re.sub(r"\n{3,}", "\n\n", text)


def _scan_balanced(text: str, open_idx: int, open_ch: str = "(", close_ch: str = ")") -> Optional[int]:
    """Return the index of the matching close for text[open_idx] == open_ch; skips strings/comments."""
    depth = 0
    i = open_idx
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            j = text.find("\n", i)
            i = n if j == -1 else j
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            j = text.find("*/", i + 2)
            i = n if j == -1 else j + 2
            continue
        if ch in "\"'`":
            quote = ch
            i += 1
            while i < n and text[i] != quote:
                if text[i] == "\\" and quote != "`":
                    i += 1
                i += 1
            i += 1
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return None


def _split_top_level_args(text: str, start: int, end: int) -> List[Tuple[int, int]]:
    """Spans (start, end) of top-level comma separated arguments inside text[start:end]."""
    spans: List[Tuple[int, int]] = []
    depth = 0
    arg_start = start
    i = start
    while i < end:
        ch = text[i]
        if ch in "\"'`":
            quote = ch
            i += 1
            while i < end and text[i] != quote:
                if text[i] == "\\" and quote != "`":
                    i += 1
                i += 1
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == "," and depth == 0:
            spans.append((arg_start, i))
            arg_start = i + 1
        i += 1
    if text[arg_start:end].strip():
        spans.append((arg_start, end))
    return spans


# --------------------------------------------------------------------------------------
# Go
# --------------------------------------------------------------------------------------
def _go_files(root: Path) -> List[Path]:
    out: List[Path] = []
    for path in sorted(root.rglob("*.go")):
        if any(part in SKIP_DIRS or part.startswith(".") for part in path.relative_to(root).parts[:-1]):
            continue
        if path.name.endswith("_test.go"):
            continue
        out.append(path)
    return out


def find_go_main(root: Path) -> Optional[Path]:
    best: Optional[Tuple[int, Path]] = None
    for path in _go_files(root):
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if not re.search(r"(?m)^package\s+main\b", text) or not re.search(r"(?m)^func\s+main\s*\(\s*\)", text):
            continue
        score = 0
        if "ListenAndServe" in text or "http.Server" in text:
            score += 10
        if "gin." in text:
            score += 10
        score -= len(path.relative_to(root).parts)
        if best is None or score > best[0]:
            best = (score, path)
    return best[1] if best else None


def _wrap_listen_and_serve(text: str) -> Tuple[str, int]:
    """Wrap the handler argument of http.ListenAndServe / http.ListenAndServeTLS with umbWrap()."""
    count = 0
    pos = 0
    while True:
        m = re.compile(r"\bhttp\.ListenAndServe(TLS)?\(").search(text, pos)
        if not m:
            break
        open_idx = m.end() - 1
        close_idx = _scan_balanced(text, open_idx)
        if close_idx is None:
            break
        args = _split_top_level_args(text, open_idx + 1, close_idx)
        handler_pos = 3 if m.group(1) else 1
        if len(args) > handler_pos:
            a_start, a_end = args[handler_pos]
            handler = text[a_start:a_end].strip()
            if not handler.startswith("umbWrap("):
                lead = text[a_start:a_end][: len(text[a_start:a_end]) - len(text[a_start:a_end].lstrip())]
                text = text[:a_start] + f"{lead}umbWrap({handler})" + text[a_end:]
                count += 1
                close_idx = _scan_balanced(text, open_idx) or close_idx
        pos = close_idx + 1
    return text, count


def _depth0_key_positions(body: str, key: str) -> List[Tuple[int, int]]:
    """(match_start, value_start) of `key:` occurrences that sit at nesting depth 0 of a composite literal body."""
    found: List[Tuple[int, int]] = []
    rx = re.compile(rf"\b{re.escape(key)}\s*:\s*")
    depth_at: List[int] = []
    depth = 0
    i = 0
    n = len(body)
    while i < n:
        ch = body[i]
        depth_at.append(depth)
        if ch in "\"'`":
            quote = ch
            j = i + 1
            while j < n and body[j] != quote:
                if body[j] == "\\" and quote != "`":
                    j += 1
                j += 1
            for _ in range(i + 1, min(j + 1, n)):
                depth_at.append(depth)
            i = j + 1
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        i += 1
    for m in rx.finditer(body):
        if m.start() < len(depth_at) and depth_at[m.start()] == 0:
            found.append((m.start(), m.end()))
    return found


def _wrap_http_server_handlers(text: str) -> Tuple[str, int]:
    """Wrap `Handler:` inside http.Server{...} literals (or add one that serves DefaultServeMux)."""
    count = 0
    pos = 0
    rx = re.compile(r"\bhttp\.Server\s*\{")
    while True:
        m = rx.search(text, pos)
        if not m:
            break
        open_idx = m.end() - 1
        close_idx = _scan_balanced(text, open_idx, "{", "}")
        if close_idx is None:
            break
        body = text[open_idx + 1:close_idx]
        hits = _depth0_key_positions(body, "Handler")
        if hits:
            v_start = open_idx + 1 + hits[0][1]
            i = v_start
            depth = 0
            while i < close_idx:
                ch = text[i]
                if ch in "([{":
                    depth += 1
                elif ch in ")]}":
                    depth -= 1
                elif (ch == "," and depth == 0) or (ch == "\n" and depth == 0):
                    break
                i += 1
            value = text[v_start:i].strip()
            if value and not value.startswith("umbWrap("):
                text = text[:v_start] + f"umbWrap({value})" + text[i:]
                count += 1
                close_idx = _scan_balanced(text, open_idx, "{", "}") or close_idx
        elif _depth0_key_positions(body, r"\w+") or re.search(r"\w+\s*:", body):
            text = text[:open_idx + 1] + "\n\t\tHandler: umbWrap(nil)," + text[open_idx + 1:]
            count += 1
            close_idx = _scan_balanced(text, open_idx, "{", "}") or close_idx
        pos = close_idx + 1
    return text, count


def _inject_gin_engine(text: str) -> Tuple[str, int]:
    m = re.search(r"(?m)^([ \t]*)(\w+)\s*:=\s*gin\.(?:Default|New)\(\s*\)[ \t]*$", text)
    if not m or "umbGinMiddleware" in text:
        return text, 0
    indent, engine = m.group(1), m.group(2)
    block = (
        f"\n{indent}// {MARK_BEGIN}\n"
        f"{indent}{engine}.Use(umbGinMiddleware())\n"
        f"{indent}{engine}.GET(\"/metrics\", umbGinMetrics)\n"
        f"{indent}// {MARK_END}"
    )
    return text[:m.end()] + block + text[m.end():], 1


def _gofmt_ok(path: Path) -> Tuple[bool, str]:
    exe = shutil.which("gofmt")
    if not exe:
        return True, "gofmt not installed; syntax check skipped"
    proc = subprocess.run([exe, "-e", str(path)], capture_output=True, text=True, timeout=30, check=False)
    return proc.returncode == 0, (proc.stderr or "").strip()


def inject_go(info: Dict[str, Any], force_upgrade: bool = False, dry_run: bool = False) -> bool:
    project_dir = Path(info.get("path", "."))
    search_root = Path(info.get("backend_dir", project_dir))
    main_file = find_go_main(search_root) or find_go_main(project_dir)
    if main_file is None:
        error("Go injection: no `package main` file with `func main()` found.")
        return False
    pkg_dir = main_file.parent
    go_files = [p for p in pkg_dir.glob("*.go") if not p.name.endswith("_test.go") and not p.name.startswith("umb_monitoring")]
    texts = {p: p.read_text(encoding="utf-8", errors="ignore") for p in go_files}

    if any("umbWrap(" in t or "umbGinMiddleware" in t for t in texts.values()):
        if not force_upgrade:
            log(f"Telemetry already active in {pkg_dir.name}/", Colors.GREEN, "✓")
            return True
    if not force_upgrade and any("promhttp." in t and '"/metrics"' in t for t in texts.values()):
        log("Existing Prometheus /metrics handler found in Go code. Skipping injection.", Colors.YELLOW, "ℹ️")
        return True

    uses_gin = any("github.com/gin-gonic/gin" in t for t in texts.values())
    new_texts: Dict[Path, str] = {}
    edits = 0
    gin_done = False
    for path, text in texts.items():
        updated = text
        if uses_gin:
            updated, n = _inject_gin_engine(updated)
            edits += n
            gin_done = gin_done or n > 0
        if not gin_done:
            updated, n1 = _wrap_listen_and_serve(updated)
            updated, n2 = _wrap_http_server_handlers(updated)
            edits += n1 + n2
        if updated != text:
            new_texts[path] = updated

    if edits == 0:
        if uses_gin or any(("labstack/echo" in t or "gofiber/fiber" in t) for t in texts.values()):
            error("Go injection: this router is not net/http based or its engine variable was not found. "
                  "Generated nothing; follow .monitoring/instrumentation/ (wrap your handler with umbWrap).")
        else:
            error("Go injection: no http.ListenAndServe(...) / http.Server{...} / gin.Default() found to hook safely.")
        return False

    pkg_name = "main"
    rendered = render_go_files(pkg_name, with_gin=gin_done)
    if dry_run:
        log(f"[DRY-RUN] Would add {len(rendered)} umb_monitoring*.go files and hook {len(new_texts)} file(s) in {pkg_dir.name}/", Colors.CYAN)
        return True

    previous: Dict[Path, Optional[str]] = {}
    created: List[Path] = []
    try:
        for path, updated in new_texts.items():
            previous[path] = texts[path]
            path.write_text(updated, encoding="utf-8")
            ok, msg = _gofmt_ok(path)
            if not ok:
                raise ValueError(f"gofmt rejected {path.name}: {msg}")
        for name, content in rendered.items():
            target = pkg_dir / name
            previous.setdefault(target, target.read_text(encoding="utf-8") if target.exists() else None)
            target.write_text(content, encoding="utf-8")
            created.append(target)
            ok, msg = _gofmt_ok(target)
            if not ok:
                raise ValueError(f"gofmt rejected {name}: {msg}")
    except (OSError, ValueError) as exc:
        error(f"Go injection failed validation, rolling back: {exc}")
        for path, old in previous.items():
            if old is None:
                path.unlink(missing_ok=True)
            else:
                path.write_text(old, encoding="utf-8")
        return False

    record_injection(project_dir, edited=new_texts.keys(), created=created)
    info["has_native_metrics"] = True
    info["scrape_mode"] = "native"
    success(f"Added dependency-free Go instrumentation ({len(created)} files) and hooked {', '.join(p.name for p in new_texts)}")
    return True


# --------------------------------------------------------------------------------------
# Django
# --------------------------------------------------------------------------------------
def find_django_settings(project_dir: Path) -> Optional[Path]:
    manage = project_dir / "manage.py"
    if manage.is_file():
        m = re.search(r"DJANGO_SETTINGS_MODULE['\"]\s*,\s*['\"]([\w.]+)['\"]", manage.read_text(encoding="utf-8", errors="ignore"))
        if m:
            candidate = project_dir.joinpath(*m.group(1).split(".")).with_suffix(".py")
            if candidate.is_file():
                return candidate
    for path in sorted(project_dir.rglob("settings.py")):
        if any(part in SKIP_DIRS for part in path.relative_to(project_dir).parts[:-1]):
            continue
        if re.search(r"(?m)^MIDDLEWARE\s*=", path.read_text(encoding="utf-8", errors="ignore")):
            return path
    return None


def inject_django(info: Dict[str, Any], force_upgrade: bool = False, dry_run: bool = False) -> bool:
    from .telemetry_templates import get_python_monitoring_file_content

    project_dir = Path(info.get("path", "."))
    settings = find_django_settings(project_dir)
    if settings is None:
        error("Django injection: could not find a settings.py that defines MIDDLEWARE.")
        return False
    text = settings.read_text(encoding="utf-8", errors="ignore")
    if "monitoring.UmbMetricsMiddleware" in text:
        log("Telemetry already active in Django settings", Colors.GREEN, "✓")
        if force_upgrade and not dry_run:
            (project_dir / "monitoring.py").write_text(get_python_monitoring_file_content(info.get("short_name", "app")), encoding="utf-8")
        return True
    if not re.search(r"(?m)^MIDDLEWARE\s*=", text):
        error(f"Django injection: MIDDLEWARE is not defined in {settings.name} (split settings?). Add "
              "'monitoring.UmbMetricsMiddleware' as the FIRST entry manually.")
        return False

    helper = (project_dir / "monitoring.py") if (project_dir / "manage.py").is_file() else (settings.parent.parent / "monitoring.py")
    if helper.exists() and OUR_PYTHON_MODULE_MARKER not in helper.read_text(encoding="utf-8", errors="ignore"):
        error(f"Refusing to overwrite your own {helper.name}. Rename it or add 'monitoring.UmbMetricsMiddleware' manually.")
        return False

    block = (
        f"# {MARK_BEGIN}\n"
        'MIDDLEWARE = ["monitoring.UmbMetricsMiddleware", *MIDDLEWARE]\n'
        f"# {MARK_END}\n"
    )
    # No blank-line padding: removing the marker block then restores the file byte-for-byte.
    candidate = text + ("" if text.endswith("\n") else "\n") + block
    try:
        ast.parse(candidate)
        ast.parse(get_python_monitoring_file_content("app"))
    except SyntaxError as exc:
        error(f"Django injection AST validation failed: {exc}")
        return False
    if dry_run:
        log(f"[DRY-RUN] Would create {helper.name} and prepend monitoring.UmbMetricsMiddleware in {settings.name}", Colors.CYAN)
        return True

    prev_helper = helper.read_text(encoding="utf-8") if helper.exists() else None
    try:
        helper.write_text(get_python_monitoring_file_content(info.get("short_name", "app")), encoding="utf-8")
        settings.write_text(candidate, encoding="utf-8")
        ast.parse(settings.read_text(encoding="utf-8"))
    except (OSError, SyntaxError) as exc:
        error(f"Django injection failed, rolling back: {exc}")
        settings.write_text(text, encoding="utf-8")
        if prev_helper is None:
            helper.unlink(missing_ok=True)
        else:
            helper.write_text(prev_helper, encoding="utf-8")
        return False
    record_injection(project_dir, edited=[settings], created=[helper] if prev_helper is None else [])
    info["has_native_metrics"] = True
    info["scrape_mode"] = "native"
    success(f"Added monitoring.UmbMetricsMiddleware to {settings.name} (serves /metrics itself)")
    return True


# --------------------------------------------------------------------------------------
# Spring Boot (Maven / Gradle)
# --------------------------------------------------------------------------------------
SPRING_PROPERTIES_BLOCK = (
    f"# {MARK_BEGIN}\n"
    "management.endpoints.web.exposure.include=health,info,prometheus\n"
    "management.metrics.distribution.percentiles-histogram.http.server.requests=true\n"
    f"# {MARK_END}\n"
)
SPRING_YAML_BLOCK = (
    f"# {MARK_BEGIN}\n"
    "management:\n"
    "  endpoints:\n"
    "    web:\n"
    "      exposure:\n"
    "        include: health,info,prometheus\n"
    "  metrics:\n"
    "    distribution:\n"
    "      percentiles-histogram:\n"
    "        http.server.requests: true\n"
    f"# {MARK_END}\n"
)


def _pom_dependency_insert_index(pom: str) -> Optional[int]:
    masked = pom
    for tag in ("dependencyManagement", "plugins", "pluginManagement", "profiles", "build"):
        masked = re.sub(
            rf"<{tag}\b.*?</{tag}>",
            lambda m: " " * len(m.group(0)),
            masked,
            flags=re.S,
        )
    m = re.search(r"</dependencies>", masked)
    return m.start() if m else None


def _inject_pom(pom_path: Path) -> Tuple[Optional[str], List[str]]:
    text = pom_path.read_text(encoding="utf-8", errors="ignore")
    notes: List[str] = []
    needs = []
    if "spring-boot-starter-actuator" not in text:
        needs.append(("org.springframework.boot", "spring-boot-starter-actuator"))
    if "micrometer-registry-prometheus" not in text:
        needs.append(("io.micrometer", "micrometer-registry-prometheus"))
    if not needs:
        return None, ["pom.xml already has actuator + micrometer-registry-prometheus"]
    managed = "spring-boot-starter-parent" in text or "spring-boot-dependencies" in text
    if not managed:
        notes.append("pom.xml does not import the Spring Boot BOM; add explicit <version> tags to the new dependencies.")
    body = "".join(
        f"    <dependency>\n      <groupId>{g}</groupId>\n      <artifactId>{a}</artifactId>\n    </dependency>\n"
        for g, a in needs
    )
    block = f"    <!-- {MARK_BEGIN} -->\n{body}    <!-- {MARK_END} -->\n  "
    idx = _pom_dependency_insert_index(text)
    if idx is not None:
        head = text[:idx]
        indent = head[len(head.rstrip(" \t")):]
        head = head.rstrip(" \t")
        if not head.endswith("\n"):
            head += "\n"
        # Marker block sits on its own lines and the original indent is re-appended, so revert is byte-exact.
        new = head + block.rstrip(" ") + indent + text[idx:]
    else:
        wrapped = f"  <dependencies>\n{block}</dependencies>\n"
        close = text.rfind("</project>")
        if close < 0:
            return None, ["pom.xml has no </project>"]
        new = text[:close] + wrapped + text[close:]
    try:
        ET.fromstring(new)
    except ET.ParseError as exc:
        return None, [f"pom.xml edit failed XML validation: {exc}"]
    return new, notes


def _inject_gradle(path: Path) -> Tuple[Optional[str], List[str]]:
    text = path.read_text(encoding="utf-8", errors="ignore")
    kts = path.suffix == ".kts"
    needs = []
    if "spring-boot-starter-actuator" not in text:
        needs.append("org.springframework.boot:spring-boot-starter-actuator")
    if "micrometer-registry-prometheus" not in text:
        needs.append("io.micrometer:micrometer-registry-prometheus")
    if not needs:
        return None, ["build file already has actuator + micrometer-registry-prometheus"]
    m = re.search(r"(?m)^dependencies\s*\{[ \t]*$", text)
    if not m:
        return None, ["No top-level `dependencies {` block found in the Gradle file."]
    lines = "".join(
        f"    implementation({chr(34)}{dep}{chr(34)})\n" if kts else f"    implementation '{dep}'\n" for dep in needs
    )
    block = f"    // {MARK_BEGIN}\n{lines}    // {MARK_END}\n"
    return text[:m.end()] + "\n" + block.rstrip("\n") + text[m.end():], []


def inject_spring(info: Dict[str, Any], force_upgrade: bool = False, dry_run: bool = False) -> bool:
    project_dir = Path(info.get("path", "."))
    root = Path(info.get("backend_dir", project_dir))
    pom = root / "pom.xml" if (root / "pom.xml").is_file() else project_dir / "pom.xml"
    gradle = next((p for p in (root / "build.gradle.kts", root / "build.gradle", project_dir / "build.gradle.kts", project_dir / "build.gradle") if p.is_file()), None)

    edits: Dict[Path, str] = {}
    created: List[Path] = []
    notes: List[str] = []
    if pom.is_file():
        new, n = _inject_pom(pom)
        notes += n
        if new is not None:
            edits[pom] = new
    elif gradle is not None:
        new, n = _inject_gradle(gradle)
        notes += n
        if new is not None:
            edits[gradle] = new
    else:
        error("Spring injection: no pom.xml or build.gradle found.")
        return False

    resources = root / "src" / "main" / "resources"
    props, yml = resources / "application.properties", None
    for cand in (resources / "application.yml", resources / "application.yaml"):
        if cand.is_file():
            yml = cand
    new_resource: Optional[Tuple[Path, str]] = None
    if yml is not None and not props.is_file():
        ytext = yml.read_text(encoding="utf-8", errors="ignore")
        if MARK_BEGIN in ytext:
            pass
        elif re.search(r"(?m)^management\s*:", ytext):
            notes.append(f"{yml.name} already has a `management:` section: add `prometheus` to management.endpoints.web.exposure.include and enable percentiles-histogram manually.")
        else:
            new_resource = (yml, ytext + ("" if ytext.endswith("\n") or not ytext else "\n") + SPRING_YAML_BLOCK)
    else:
        ptext = props.read_text(encoding="utf-8", errors="ignore") if props.is_file() else ""
        if MARK_BEGIN in ptext:
            pass
        elif "management.endpoints.web.exposure.include" in ptext:
            notes.append("application.properties already sets management.endpoints.web.exposure.include: make sure it contains `prometheus`.")
        else:
            new_resource = (props, ptext + ("" if ptext.endswith("\n") or not ptext else "\n") + SPRING_PROPERTIES_BLOCK)
            if not props.is_file():
                created.append(props)
    if new_resource:
        edits[new_resource[0]] = new_resource[1]

    for n in notes:
        warn(n)
    if not edits:
        log("Spring Boot monitoring already configured; nothing to change.", Colors.GREEN, "✓")
        return True
    if dry_run:
        log(f"[DRY-RUN] Would edit {', '.join(p.name for p in edits)} (actuator + Micrometer Prometheus registry)", Colors.CYAN)
        return True

    previous = {p: (p.read_text(encoding="utf-8") if p.exists() else None) for p in edits}
    try:
        for path, content in edits.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
    except OSError as exc:
        error(f"Spring injection failed, rolling back: {exc}")
        for path, old in previous.items():
            if old is None:
                path.unlink(missing_ok=True)
            else:
                path.write_text(old, encoding="utf-8")
        return False
    record_injection(project_dir, edited=[p for p in edits if p not in created], created=created)
    info["has_native_metrics"] = True
    info["scrape_mode"] = "native"
    info["metrics_path"] = "/actuator/prometheus"
    success(f"Spring Boot: added actuator + Micrometer Prometheus registry ({', '.join(p.name for p in edits)}). "
            "Scrape path is /actuator/prometheus; rebuild the app to activate.")
    return True


# --------------------------------------------------------------------------------------
# ASP.NET Core (prometheus-net.AspNetCore)
# --------------------------------------------------------------------------------------
def inject_dotnet(info: Dict[str, Any], force_upgrade: bool = False, dry_run: bool = False) -> bool:
    project_dir = Path(info.get("path", "."))
    root = Path(info.get("backend_dir", project_dir))
    program = root / "Program.cs"
    csproj = next(iter(sorted(root.glob("*.csproj"))), None)
    if not program.is_file() or csproj is None:
        error("ASP.NET injection: Program.cs / *.csproj not found.")
        return False
    ptext = program.read_text(encoding="utf-8-sig", errors="ignore")
    ctext = csproj.read_text(encoding="utf-8-sig", errors="ignore")
    if "UseHttpMetrics" in ptext or MARK_BEGIN in ptext:
        log("Telemetry already active in Program.cs", Colors.GREEN, "✓")
        return True
    m = re.search(r"(?m)^([ \t]*)var\s+app\s*=\s*builder\.Build\(\)\s*;[ \t]*$", ptext)
    if not m:
        error("ASP.NET injection: only top-level `var app = builder.Build();` programs are supported (Startup.cs style: add "
              "app.UseHttpMetrics(); and endpoints.MapMetrics(); manually).")
        return False
    indent = m.group(1)
    hook = (
        f"\n{indent}// {MARK_BEGIN}\n"
        f"{indent}app.UseHttpMetrics();\n"
        f"{indent}app.MapMetrics(\"/metrics\");\n"
        f"{indent}// {MARK_END}"
    )
    new_program = f"// {MARK_BEGIN}\nusing Prometheus;\n// {MARK_END}\n" + ptext[:m.end()] + hook + ptext[m.end():]
    if "prometheus-net" in ctext:
        new_csproj = None
    else:
        item = (
            f"  <!-- {MARK_BEGIN} -->\n  <ItemGroup>\n"
            f"    <PackageReference Include=\"prometheus-net.AspNetCore\" Version=\"{PROMETHEUS_NET_VERSION}\" />\n"
            f"  </ItemGroup>\n  <!-- {MARK_END} -->\n"
        )
        close = ctext.rfind("</Project>")
        if close < 0:
            error("ASP.NET injection: malformed csproj.")
            return False
        if not ctext[:close].endswith("\n"):
            item = "\n" + item
        new_csproj = ctext[:close] + item + ctext[close:]
        try:
            ET.fromstring(new_csproj)
        except ET.ParseError as exc:
            error(f"csproj edit failed XML validation: {exc}")
            return False
    if dry_run:
        log("[DRY-RUN] Would add prometheus-net.AspNetCore and app.UseHttpMetrics()/MapMetrics()", Colors.CYAN)
        return True
    program.write_text(new_program, encoding="utf-8")
    if new_csproj is not None:
        csproj.write_text(new_csproj, encoding="utf-8")
    record_injection(project_dir, edited=[program] + ([csproj] if new_csproj else []))
    info["has_native_metrics"] = True
    info["scrape_mode"] = "native"
    success("ASP.NET Core: added prometheus-net.AspNetCore + UseHttpMetrics()/MapMetrics(\"/metrics\"). Run `dotnet restore` and rebuild.")
    return True


# --------------------------------------------------------------------------------------
# Node variants (ESM / TypeScript)
# --------------------------------------------------------------------------------------
def _read_json_loose(path: Path) -> Dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8-sig", errors="ignore")
        text = re.sub(r"(?m)^\s*//.*$", "", text)
        text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
        text = re.sub(r",(\s*[}\]])", r"\1", text)
        data = json.loads(text)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def node_variant(entry_file: Path, project_dir: Path) -> str:
    """cjs | esm | ts | ts-esm (ts-esm is not auto-injectable)."""
    pkg = {}
    for base in (entry_file.parent, project_dir):
        if (base / "package.json").is_file():
            pkg = _read_json_loose(base / "package.json")
            tsconfig_dir = base
            break
    else:
        tsconfig_dir = project_dir
    is_module = pkg.get("type") == "module" or entry_file.suffix in {".mjs", ".mts"}
    if entry_file.suffix in {".ts", ".tsx", ".mts"}:
        tsmod = str(_read_json_loose(tsconfig_dir / "tsconfig.json").get("compilerOptions", {}).get("module", "")).lower()
        if is_module or tsmod in {"esnext", "es2015", "es2020", "es2022", "nodenext", "node16", "preserve"}:
            return "ts-esm"
        return "ts"
    return "esm" if is_module else "cjs"


def node_variant_helper(variant: str) -> Tuple[str, str]:
    """(helper file name, import snippet) for a Node variant."""
    if variant == "esm":
        return "monitoring.cjs", "import monitoring from './monitoring.cjs';"
    if variant == "ts":
        return "monitoring.ts", "import * as monitoring from './monitoring';"
    return "monitoring.js", "const monitoring = require('./monitoring');"


def node_helper_source(variant: str, base_js: str) -> str:
    if variant != "ts":
        return base_js
    body = base_js
    return (
        "// @ts-nocheck\n/* eslint-disable */\n"
        "// Generated by Universal Auto-Monitoring Platform (TypeScript wrapper around the CommonJS telemetry module).\n"
        "const __umb = (function () {\n  const module: any = { exports: {} };\n"
        f"{body}\n  return module.exports;\n}})();\n"
        "export const telemetryMiddleware: any = __umb.telemetryMiddleware;\n"
        "export const metricsEndpoint: any = __umb.metricsEndpoint;\n"
        "export const registry: any = __umb.registry;\n"
    )


# --------------------------------------------------------------------------------------
# revert
# --------------------------------------------------------------------------------------
def _unwrap_umb(text: str) -> str:
    """Undo `umbWrap(X)` -> `X` (Go) using balanced scanning."""
    out = text
    while True:
        i = out.find("umbWrap(")
        if i < 0:
            return out
        open_idx = i + len("umbWrap")
        close_idx = _scan_balanced(out, open_idx)
        if close_idx is None:
            return out
        inner = out[open_idx + 1:close_idx]
        out = out[:i] + inner + out[close_idx + 1:]


def revert_injection(project_dir: Path, dry_run: bool = False) -> bool:
    data = load_injection_manifest(project_dir)
    if not data["edited"] and not data["created"]:
        return False
    for rel in data["edited"]:
        path = project_dir / rel
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        cleaned = strip_marker_blocks(text)
        if path.suffix == ".go":
            cleaned = _unwrap_umb(cleaned)
            cleaned = re.sub(r"\n\t\tHandler: nil,", "", cleaned)
        if path.suffix == ".cs":
            cleaned = cleaned.lstrip("\n")
        if cleaned != text and not dry_run:
            if path.suffix == ".py":
                try:
                    ast.parse(cleaned)
                except SyntaxError as exc:
                    warn(f"Skipped reverting {rel}: result would not parse ({exc})")
                    continue
            path.write_text(cleaned, encoding="utf-8")
            success(f"Removed auto-monitoring edits from {rel}")
    for rel in data["created"]:
        path = project_dir / rel
        if path.is_file() and not dry_run:
            path.unlink()
            success(f"Removed {rel}")
    if not dry_run:
        _manifest_path(project_dir).unlink(missing_ok=True)
        try:
            (project_dir / ".monitoring").rmdir()
        except OSError:
            pass
    return True
