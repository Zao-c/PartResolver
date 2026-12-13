# -*- coding: utf-8 -*-
"""Make the evaluation scripts runnable both installed and from a checkout.

Wave 5 removed the `sys.path.insert` boilerplate that used to sit at the top of
every script in this directory. That was right -- the package metadata now
declares where the packages are -- but it made these scripts depend on someone
having run `pip install -e .` first. `python backend/evaluation/foo.py` used to
work on a bare checkout and should keep working.

So this module does the one thing the old boilerplate did, and only when it is
actually needed: if `partresolver` cannot be imported, put backend/ on the path.
When the package IS installed this is a no-op that costs one failed import.
"""
from __future__ import annotations

import sys
from pathlib import Path


def ensure_importable():
    """Add backend/ to sys.path only if the packages are not already importable."""
    try:
        import partresolver  # noqa: F401
        return False
    except ImportError:
        pass
    backend = Path(__file__).resolve().parents[1]
    if str(backend) not in sys.path:
        sys.path.insert(0, str(backend))
    return True
