#!/usr/bin/env python3
"""Build a clean release archive excluding .venv, __pycache__, .git, .bak, and secrets."""
from __future__ import annotations

import argparse
import os
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

EXCLUDE_DIRS = {
    ".venv",
    "venv",
    "__pycache__",
    ".git",
    ".pytest_cache",
    ".mypy_cache",
    "node_modules",
    "dist",
    "prom-grafana",  # never include a nested duplicate copy
}

EXCLUDE_SUFFIXES = {".pyc", ".pyo", ".pyd", ".bak"}


def is_excluded(rel_path: Path) -> bool:
    parts = rel_path.parts
    if any(p in EXCLUDE_DIRS for p in parts):
        return True
    if rel_path.suffix.lower() in EXCLUDE_SUFFIXES:
        return True
    if rel_path.name == ".env":
        return True
    # Exclude secret files inside prometheus/secrets/ except README.md and .gitkeep
    if len(parts) >= 3 and parts[0] == "prometheus" and parts[1] == "secrets":
        if rel_path.name not in {".gitkeep", "README.md"}:
            return True
    return False


def build_release_zip(output_dir: Path | None = None) -> Path:
    version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    out_dir = output_dir or (ROOT / "dist")
    out_dir.mkdir(parents=True, exist_ok=True)
    zip_path = out_dir / f"prom-grafana-v{version}.zip"

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for current, dirs, files in os.walk(ROOT):
            cur_path = Path(current)
            rel_dir = cur_path.relative_to(ROOT)
            dirs[:] = sorted(d for d in dirs if d not in EXCLUDE_DIRS and not (rel_dir == Path(".") and d == "prom-grafana"))
            for fname in sorted(files):
                fpath = cur_path / fname
                rel = fpath.relative_to(ROOT)
                if is_excluded(rel):
                    continue
                zf.write(fpath, arcname=f"prom-grafana/{rel.as_posix()}")

    return zip_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Create a clean prom-grafana release zip.")
    parser.add_argument("--output-dir", type=Path, default=None)
    args = parser.parse_args()
    out = build_release_zip(args.output_dir)
    print(f"Created clean release archive: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
