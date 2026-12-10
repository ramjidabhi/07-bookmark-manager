"""Terminal styling and structured logging utilities."""

import os
import sys

# Enable Windows 10/11 native VT100 ANSI color support
if os.name == 'nt':
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        # ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
        kernel32.SetConsoleMode(kernel32.GetStdHandle(-11), 7)
    except Exception:
        os.system('')

class Colors:
    HEADER = '\033[95m'
    BLUE = '\033[94m'
    CYAN = '\033[96m'
    GREEN = '\033[92m'
    YELLOW = '\033[93m'
    RED = '\033[91m'
    BOLD = '\033[1m'
    DIM = '\033[2m'
    UNDERLINE = '\033[4m'
    ENDC = '\033[0m'

def log(msg: str, color: str = Colors.ENDC, icon: str = "•"):
    print(f"  {color}{icon} {msg}{Colors.ENDC}")

def success(msg: str):
    print(f"  {Colors.GREEN}✅ {msg}{Colors.ENDC}")

def warn(msg: str):
    print(f"  {Colors.YELLOW}⚠️  {msg}{Colors.ENDC}")

def error(msg: str):
    print(f"  {Colors.RED}❌ {msg}{Colors.ENDC}")

def header(title: str):
    print(f"\n{Colors.HEADER}{Colors.BOLD}{'=' * 70}")
    print(f"  {title}")
    print(f"{'=' * 70}{Colors.ENDC}\n")
