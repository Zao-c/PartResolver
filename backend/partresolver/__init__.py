# -*- coding: utf-8 -*-
"""PartResolver maintenance agent -- R01 baseline slice.

R01 scope (see PARTRESOLVER-DSH-TASK.md): a reproducible start-up + self-check
entry, a read-only evidence path that can actually run on this machine, an
explicit statement of which assets are authorised / synthetic / missing, and an
honest list of external dependencies that are NOT installed.

Deliberately NOT in R01:
  * no Case state machine, no LangGraph, no PostgreSQL (R03/R04 territory)
  * no write path of any kind (read-only by construction, see evidence.py)
"""

__all__ = ["config", "sources", "evidence", "selfcheck"]
__version__ = "0.1.0-r01"
