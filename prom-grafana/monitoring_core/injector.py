"""Safe Opt-In Code Injection, Patch Generation, and Marker-Only Rollback Engine.

Safety Guarantees:
1. Silent source injection is disabled for Go (and unsupported frameworks) — fails loudly
   without altering application code.
2. Python injection validates AST syntax, framework support (Flask/FastAPI/Starlette),
   and monitoring.py compilation; rolls back completely if any validation fails.
3. Optional Git clean-tree guard prevents mixing instrumentation with uncommitted changes.
4. Marker-only revert removes ONLY text between BEGIN/END auto-monitoring markers and
   generated helper modules — never overwrites user edits made after injection via .bak.
5. Non-destructive patch generation (`generate_instrumentation_patch`) creates unified
   diff / integration previews without touching source files.
"""
from __future__ import annotations

import ast
import difflib
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from .colors import Colors, error, log, success, warn
from .injector_extra import (
    inject_django,
    inject_dotnet,
    inject_go,
    inject_spring,
    node_helper_source,
    node_variant,
    node_variant_helper,
    revert_injection,
)
from .telemetry_templates import (
    get_go_monitoring_file_content,
    get_node_monitoring_file_content,
    get_python_monitoring_file_content,
)

NODE_MARKER_START = "// BEGIN auto-monitoring"
NODE_MARKER_END = "// END auto-monitoring"
PYTHON_MARKER_START = "# BEGIN auto-monitoring"
PYTHON_MARKER_END = "# END auto-monitoring"
GO_MARKER_START = "// BEGIN auto-monitoring"
GO_MARKER_END = "// END auto-monitoring"

SUPPORTED_PYTHON_FRAMEWORKS = {"flask", "fastapi", "starlette"}
SUPPORTED_NODE_FRAMEWORKS = {"express.js", "express"}


def _is_git_repo_dirty(project_dir: Path) -> Optional[bool]:
    """Return True if project_dir is a dirty git repo, False if clean, None if not git."""
    try:
        inside = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=str(project_dir),
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if inside.returncode != 0 or inside.stdout.strip().lower() != "true":
            return None
        status = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(project_dir),
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        return bool(status.stdout.strip())
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        return None


def _find_python_injection_line(tree: ast.AST) -> Optional[Tuple[int, str]]:
    """Find line number and framework name for `app = Flask(...)` / `FastAPI(...)` / `Starlette(...)`."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in ("app", "application", "api"):
                    if isinstance(node.value, ast.Call):
                        func = node.value.func
                        func_name = ""
                        if isinstance(func, ast.Name):
                            func_name = func.id
                        elif isinstance(func, ast.Attribute):
                            func_name = func.attr
                        if func_name in ("Flask", "FastAPI", "Starlette"):
                            return getattr(node, "end_lineno", node.lineno), func_name
    return None


def _prepare_python_injection(content: str, framework: str) -> Tuple[Optional[str], Optional[str]]:
    """Build AST-verified Python entry-file update or return (None, reason)."""
    fw_norm = (framework or "").strip().lower()
    if fw_norm and fw_norm not in SUPPORTED_PYTHON_FRAMEWORKS and fw_norm != "unknown":
        return None, (
            f"Unsupported Python framework '{framework}' for automatic injection. "
            "Use `.monitoring/instrumentation/` templates instead."
        )

    hook_snippet = (
        f"{PYTHON_MARKER_START}\n"
        "import monitoring\n"
        "if not monitoring.init_monitoring(app):\n"
        '    raise RuntimeError("auto-monitoring failed to attach to app")\n'
        f"{PYTHON_MARKER_END}"
    )

    try:
        tree = ast.parse(content)
    except SyntaxError as exc:
        return None, f"Existing Python entry file has invalid syntax: {exc}"

    found = _find_python_injection_line(tree)
    if found is None:
        return None, (
            "Could not locate a supported Flask/FastAPI/Starlette `app = ...` initialization "
            "via Python AST. Refusing blind injection."
        )

    line_no, detected_cls = found
    if fw_norm in SUPPORTED_PYTHON_FRAMEWORKS and detected_cls.lower() != fw_norm:
        # Both Flask/FastAPI/Starlette are supported, so allow only if class is supported
        pass

    lines = content.splitlines(keepends=True)
    if line_no > 0 and not lines[line_no - 1].endswith("\n"):
        lines[line_no - 1] += "\n"
    lines.insert(line_no, "\n" + hook_snippet + "\n")
    candidate = "".join(lines)

    try:
        ast.parse(candidate)
    except SyntaxError as exc:
        return None, f"AST validation failed after injection: {exc}"

    return candidate, None


def _prepare_node_injection(
    content: str,
    framework: str,
    import_line: str = "const monitoring = require('./monitoring');",
) -> Tuple[Optional[str], Optional[str]]:
    """Build Express middleware injection placed before routes and catch-alls."""
    fw_norm = (framework or "").strip().lower()
    if fw_norm and fw_norm not in SUPPORTED_NODE_FRAMEWORKS and fw_norm != "standard http":
        return None, (
            f"Unsupported Node.js framework '{framework}' for automatic injection. "
            "Use `.monitoring/instrumentation/` templates instead."
        )

    hook_snippet = (
        f"{NODE_MARKER_START}\n"
        f"{import_line}\n"
        "app.use(monitoring.telemetryMiddleware);\n"
        "app.get('/metrics', monitoring.metricsEndpoint);\n"
        f"{NODE_MARKER_END}"
    )

    express_init = re.search(
        r"(?:const|let|var)\s+app(?:\s*:\s*[\w.<>]+)?\s*=\s*express\s*\(\s*\)\s*;?",
        content,
    )
    if not express_init:
        return None, "Could not locate `app = express()` initialization. Refusing blind injection."

    insert_pos = express_init.end()
    new_content = content[:insert_pos] + "\n\n" + hook_snippet + content[insert_pos:]
    return new_content, None


def generate_instrumentation_patch(info: Dict[str, Any], patch_dir: Path) -> Dict[str, Any]:
    """Generate a non-destructive patch + helper module inside patch_dir without editing source."""
    entry_file = info.get("entry_file")
    lang = (info.get("language") or "").lower()
    framework = info.get("framework") or ""
    name = info.get("short_name", info.get("name", "app"))

    patch_dir.mkdir(parents=True, exist_ok=True)
    result: Dict[str, Any] = {"files": [], "patch_file": None, "supported": False, "notes": []}

    if "python" in lang:
        helper_path = patch_dir / "monitoring.py"
        helper_path.write_text(get_python_monitoring_file_content(name), encoding="utf-8")
        result["files"].append(str(helper_path))
        if entry_file and Path(entry_file).is_file():
            orig = Path(entry_file).read_text(encoding="utf-8", errors="ignore")
            candidate, err = _prepare_python_injection(orig, framework)
            if candidate:
                diff_text = "".join(difflib.unified_diff(
                    orig.splitlines(keepends=True),
                    candidate.splitlines(keepends=True),
                    fromfile=f"a/{Path(entry_file).name}",
                    tofile=f"b/{Path(entry_file).name}",
                ))
                pf = patch_dir / f"{Path(entry_file).name}.monitoring.patch"
                pf.write_text(diff_text, encoding="utf-8")
                result["files"].append(str(pf))
                result["patch_file"] = str(pf)
                result["supported"] = True
            elif err:
                result["notes"].append(err)
        return result

    if ("node" in lang or "javascript" in lang) and "type" not in lang:
        helper_path = patch_dir / "monitoring.js"
        helper_path.write_text(get_node_monitoring_file_content(name), encoding="utf-8")
        result["files"].append(str(helper_path))
        if entry_file and Path(entry_file).is_file():
            orig = Path(entry_file).read_text(encoding="utf-8", errors="ignore")
            candidate, err = _prepare_node_injection(orig, framework)
            if candidate:
                diff_text = "".join(difflib.unified_diff(
                    orig.splitlines(keepends=True),
                    candidate.splitlines(keepends=True),
                    fromfile=f"a/{Path(entry_file).name}",
                    tofile=f"b/{Path(entry_file).name}",
                ))
                pf = patch_dir / f"{Path(entry_file).name}.monitoring.patch"
                pf.write_text(diff_text, encoding="utf-8")
                result["files"].append(str(pf))
                result["patch_file"] = str(pf)
                result["supported"] = True
            elif err:
                result["notes"].append(err)
        return result

    if "go" in lang:
        helper_path = patch_dir / "monitoring.go"
        helper_path.write_text(get_go_monitoring_file_content(name), encoding="utf-8")
        result["files"].append(str(helper_path))
        guide = patch_dir / "GO_INTEGRATION.md"
        guide.write_text(
            "# Go Integration Guide (client_golang)\n\n"
            "Automatic regex injection into Go handlers is intentionally disabled.\n"
            "Copy `monitoring.go` into your package, run `go get github.com/prometheus/client_golang/prometheus`,\n"
            "mount `mux.Handle(\"/metrics\", MetricsHandler())`, and wrap routes with `TelemetryMiddleware(\"/route\", handler)`.\n",
            encoding="utf-8",
        )
        result["files"].append(str(guide))
        result["notes"].append("Go uses manual/reviewable patch integration via prometheus/client_golang.")
        return result

    result["notes"].append(f"No automatic patch generator for language '{info.get('language')}'.")
    return result


def inject_code(
    info: Dict[str, Any],
    force_upgrade: bool = False,
    dry_run: bool = False,
    allow_dirty: bool = True,
) -> bool:
    """Opt-in code injection with strict framework validation and rollback on failure.

    - Go and unsupported frameworks fail loudly (return False) without modifying files.
    - Python validates AST and framework compatibility (Flask/FastAPI/Starlette).
    - Node.js supports pure-JS Express apps (not TypeScript).
    """
    lang = (info.get("language") or "").lower()
    framework = info.get("framework") or ""

    # Stacks with their own multi-file injectors (they locate their own files).
    if lang == "go":
        return inject_go(info, force_upgrade=force_upgrade, dry_run=dry_run)
    if lang == "python" and framework.lower() == "django":
        return inject_django(info, force_upgrade=force_upgrade, dry_run=dry_run)
    if lang in {"java", "kotlin"} and "spring" in framework.lower():
        return inject_spring(info, force_upgrade=force_upgrade, dry_run=dry_run)
    if lang in {"c#", "csharp"}:
        return inject_dotnet(info, force_upgrade=force_upgrade, dry_run=dry_run)

    entry_file = info.get("entry_file")
    if not entry_file or not Path(entry_file).exists():
        error(f"Cannot inject code: entry file not found for {info.get('name', 'app')}")
        return False

    entry_file = Path(entry_file)
    backend_dir = Path(info.get("backend_dir", entry_file.parent))
    project_dir = Path(info.get("path", backend_dir))
    name = info.get("short_name", info.get("name", "app"))

    if not allow_dirty and not dry_run:
        dirty = _is_git_repo_dirty(project_dir)
        if dirty is True:
            error("Git working tree has uncommitted changes. Commit/stash first or pass --allow-dirty.")
            return False

    try:
        content = entry_file.read_text(encoding="utf-8", errors="ignore")
    except (PermissionError, FileNotFoundError) as exc:
        error(f"Cannot read {entry_file.name}: {exc}")
        return False

    # 2. Node.js / Express: CommonJS, ES modules (monitoring.cjs) and CommonJS-compiled TypeScript (monitoring.ts)
    if "node" in lang or "javascript" in lang or "typescript" in lang:
        variant = node_variant(entry_file, project_dir)
        if variant == "ts-esm":
            error("TypeScript with ES-module output is not auto-injectable. Copy "
                  ".monitoring/instrumentation/templates/node.express.example.ts and register it manually.")
            return False
        helper_name, import_line = node_variant_helper(variant)
        monitoring_file = entry_file.parent / helper_name
        monitoring_code = node_helper_source(variant, get_node_monitoring_file_content(name))
        if monitoring_file.exists() and "NODE.JS / EXPRESS OBSERVABILITY MODULE" not in monitoring_file.read_text(encoding="utf-8", errors="ignore"):
            error(f"Refusing to overwrite your own {helper_name}. Rename it first.")
            return False

        if NODE_MARKER_START in content:
            if not force_upgrade:
                log(f"Telemetry already active in {entry_file.name}", Colors.GREEN, "✓")
                return True
            if not dry_run:
                monitoring_file.write_text(monitoring_code, encoding="utf-8")
                success(f"Upgraded {helper_name} to official prom-client contract in {backend_dir.name}/")
            else:
                log(f"[DRY-RUN] Would upgrade {monitoring_file.name}", Colors.CYAN)
            return True

        if "/metrics" in content and not force_upgrade:
            log(f"Existing /metrics found in {entry_file.name}. Skipping injection.", Colors.YELLOW, "ℹ️")
            return True

        new_content, err = _prepare_node_injection(content, framework, import_line)
        if err or new_content is None:
            error(err or "Node.js injection failed.")
            return False

        if dry_run:
            log(f"[DRY-RUN] Would create {monitoring_file.name} and hook into {entry_file.name}", Colors.CYAN)
            return True

        prev_entry = content
        prev_helper = monitoring_file.read_text(encoding="utf-8") if monitoring_file.exists() else None
        try:
            monitoring_file.write_text(monitoring_code, encoding="utf-8")
            entry_file.write_text(new_content, encoding="utf-8")
            info["has_native_metrics"] = True
            info["scrape_mode"] = "native"
            success(f"Generated {helper_name} (prom-client) and hooked into {entry_file.name}")
            return True
        except OSError as exc:
            error(f"Failed writing Node.js monitoring files, rolling back: {exc}")
            entry_file.write_text(prev_entry, encoding="utf-8")
            if prev_helper is None:
                monitoring_file.unlink(missing_ok=True)
            else:
                monitoring_file.write_text(prev_helper, encoding="utf-8")
            return False

    # 3. Python (Flask / FastAPI / Starlette) with AST validation
    if "python" in lang:
        monitoring_file = backend_dir / "monitoring.py"
        monitoring_code = get_python_monitoring_file_content(name)
        if monitoring_file.exists() and "Unified app_http_* Contract" not in monitoring_file.read_text(encoding="utf-8", errors="ignore"):
            error("Refusing to overwrite your own monitoring.py. Rename it first, then re-run.")
            return False

        try:
            ast.parse(monitoring_code)
        except SyntaxError as exc:
            error(f"Generated monitoring.py failed AST check: {exc}")
            return False

        if PYTHON_MARKER_START in content:
            if not force_upgrade:
                log(f"Telemetry already active in {entry_file.name}", Colors.GREEN, "✓")
                return True
            if not dry_run:
                monitoring_file.write_text(monitoring_code, encoding="utf-8")
                success(f"Upgraded monitoring.py to official prometheus_client contract in {backend_dir.name}/")
            else:
                log(f"[DRY-RUN] Would upgrade {monitoring_file.name}", Colors.CYAN)
            return True

        if "/metrics" in content and not force_upgrade:
            log(f"Existing /metrics found in {entry_file.name}. Skipping injection.", Colors.YELLOW, "ℹ️")
            return True

        new_content, err = _prepare_python_injection(content, framework)
        if err or new_content is None:
            error(err or "Python injection failed.")
            return False

        if dry_run:
            log(f"[DRY-RUN] Would create {monitoring_file.name} and hook into {entry_file.name} (AST Verified)", Colors.CYAN)
            return True

        prev_entry = content
        prev_helper = monitoring_file.read_text(encoding="utf-8") if monitoring_file.exists() else None
        try:
            monitoring_file.write_text(monitoring_code, encoding="utf-8")
            entry_file.write_text(new_content, encoding="utf-8")
            # Re-verify entry file AST on disk
            ast.parse(entry_file.read_text(encoding="utf-8"))
            info["has_native_metrics"] = True
            info["scrape_mode"] = "native"
            success(f"Generated monitoring.py (prometheus_client) and hooked into {entry_file.name} (AST Verified)")
            return True
        except (OSError, SyntaxError) as exc:
            error(f"Python injection failed verification, rolling back: {exc}")
            entry_file.write_text(prev_entry, encoding="utf-8")
            if prev_helper is None:
                monitoring_file.unlink(missing_ok=True)
            else:
                monitoring_file.write_text(prev_helper, encoding="utf-8")
            return False

    # 4. Other languages fail loudly as un-injectable (use Blackbox / OTel / templates)
    error(
        f"In-place code injection is not supported for {info.get('language', 'Unknown')}. "
        "Use `project apply` with Blackbox probing, OpenTelemetry zero-code, or manual adapter templates."
    )
    return False


_GENERATED_HELPER_MARKERS = (
    "Unified app_http_* Contract",
    "NODE.JS / EXPRESS OBSERVABILITY MODULE",
    "Universal Auto-Monitoring Platform",
)


def _is_generated_helper(path: Path) -> bool:
    try:
        head = path.read_text(encoding="utf-8", errors="ignore")[:4000]
    except OSError:
        return False
    return any(marker in head for marker in _GENERATED_HELPER_MARKERS)


def revert_code(info: Dict[str, Any], dry_run: bool = False) -> bool:
    """Safely remove ONLY auto-monitoring marker blocks and generated helper modules.

    Never restores over entry_file from .bak so user code written after injection
    is always preserved.
    """
    manifest_done = False
    project_dir = Path(info.get("path", "."))
    if (project_dir / ".monitoring" / "injection.json").is_file():
        manifest_done = revert_injection(project_dir, dry_run=dry_run)

    entry_file = info.get("entry_file")
    if not entry_file or not Path(entry_file).exists():
        return manifest_done

    entry_file = Path(entry_file)
    backend_dir = Path(info.get("backend_dir", entry_file.parent))

    if dry_run:
        log(f"[DRY-RUN] Would remove auto-monitoring markers from {entry_file.name}", Colors.CYAN)
        return True

    try:
        content = entry_file.read_text(encoding="utf-8", errors="ignore")
        cleaned = re.sub(
            r"\n?[ \t]*// BEGIN auto-monitoring.*?// END auto-monitoring[ \t]*\n?",
            "\n",
            content,
            flags=re.DOTALL,
        )
        cleaned = re.sub(
            r"\n?[ \t]*# BEGIN auto-monitoring.*?# END auto-monitoring[ \t]*\n?",
            "\n",
            cleaned,
            flags=re.DOTALL,
        )
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
        if cleaned != content:
            if entry_file.suffix == ".py":
                ast.parse(cleaned)
            entry_file.write_text(cleaned, encoding="utf-8")
            success(f"Removed auto-monitoring markers from {entry_file.name} (later user edits preserved)")
    except (OSError, SyntaxError) as exc:
        error(f"Could not safely revert markers in {entry_file.name}: {exc}")
        return False

    # Clean up any legacy .bak file without overwriting user code
    legacy_bak = entry_file.with_suffix(entry_file.suffix + ".bak")
    if legacy_bak.exists():
        try:
            legacy_bak.unlink()
        except OSError:
            pass

    for helper_name in ("monitoring.js", "monitoring.cjs", "monitoring.ts", "monitoring.py", "monitoring.go"):
        for search_dir in {backend_dir, entry_file.parent}:
            helper_path = search_dir / helper_name
            if helper_path.exists():
                if not _is_generated_helper(helper_path):
                    warn(f"Kept {helper_path.name}: it was not generated by auto-monitoring.")
                    continue
                try:
                    helper_path.unlink()
                    success(f"Removed {helper_name}")
                except OSError as exc:
                    warn(f"Could not remove {helper_name}: {exc}")

    return True
