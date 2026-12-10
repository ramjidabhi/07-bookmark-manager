#!/usr/bin/env python3
"""Master Test Suite Runner for Universal Auto-Monitoring Platform (v4.2.0)."""

import os
import sys
import time
import unittest
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from monitoring_core.colors import Colors, header

def run_all_tests():
    header("🧪 RUNNING AUTOMATED UNIT & INTEGRATION TEST SUITE (v4.2.0)")
    try:
        import yaml  # noqa: F401 - required by YAML config tests and safe config editing
    except ImportError:
        print("\nPyYAML is required to run the complete test suite.")
        print("Do not install it into an externally-managed MSYS2/system Python.")
        print("Create the project's virtual environment and install requirements.txt first.")
        return False

    start_time = time.time()

    loader = unittest.TestLoader()
    suite = loader.discover(start_dir=str(BASE_DIR / "tests"), pattern="test_*.py")

    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)

    duration = time.time() - start_time
    total = result.testsRun
    failures = len(result.failures)
    errors = len(result.errors)
    passed = total - failures - errors

    print(f"\n{Colors.BOLD}{'=' * 70}{Colors.ENDC}")
    print(f"  {Colors.BOLD}TEST SUMMARY:{Colors.ENDC}")
    print(f"  Total Tests:    {total}")
    print(f"  Passed:         {Colors.GREEN}{passed}{Colors.ENDC}")
    print(f"  Failures:       {Colors.RED if failures else Colors.DIM}{failures}{Colors.ENDC}")
    print(f"  Errors:         {Colors.RED if errors else Colors.DIM}{errors}{Colors.ENDC}")
    print(f"  Duration:       {duration:.2f}s")
    print(f"  Success Rate:   {Colors.GREEN if passed == total else Colors.RED}{(passed / total * 100):.1f}%{Colors.ENDC}")
    print(f"{Colors.BOLD}{'=' * 70}{Colors.ENDC}\n")

    return result.wasSuccessful()

if __name__ == "__main__":
    success = run_all_tests()
    sys.exit(0 if success else 1)
