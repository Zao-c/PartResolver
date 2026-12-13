"""Compatibility entry point for the relocated backend."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from backend._compat import forward_script

forward_script(globals(), "__main__.py")
