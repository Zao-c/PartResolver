# -*- coding: utf-8 -*-
"""Run the product CLI with `python -m backend`."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend.run import main

raise SystemExit(main())
