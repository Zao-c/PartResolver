"""Compatibility entry point for the relocated backend."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from backend._compat import forward_package

forward_package(globals(), "compat/w6jsonrpc")
