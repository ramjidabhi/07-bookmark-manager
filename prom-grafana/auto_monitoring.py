#!/usr/bin/env python3
"""Universal Auto-Monitoring CLI Runner.

Resolves `monitoring_cli.py` from the current platform directory first,
then searches parent/sibling `prom-grafana` folders.
"""
import sys
from pathlib import Path

cur = Path(__file__).resolve().parent
prom_dirs = [cur, cur / "prom-grafana", cur.parent / "prom-grafana", cur.parent.parent / "prom-grafana"]
found = next((d for d in prom_dirs if (d / "monitoring_cli.py").is_file()), None)

if found:
    if str(found) not in sys.path:
        sys.path.insert(0, str(found))
    from monitoring_cli import main

    if __name__ == "__main__":
        res = main()
        if isinstance(res, int):
            sys.exit(res)
else:
    print("Error: Could not locate monitoring_cli.py", file=sys.stderr)
    sys.exit(1)
