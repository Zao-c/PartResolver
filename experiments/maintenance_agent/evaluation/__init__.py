"""Compatibility entry point for the relocated evaluation package."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from backend._compat import forward_package

forward_package(globals(), "evaluation")
