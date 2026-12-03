# -*- coding: utf-8 -*-
"""R06 evaluation package.

This package holds the EXECUTOR and the CONTRACTS. It deliberately does not hold
the truth values for the formal suite: per the task book, the frozen truth stays
outside DSH's reach and is supplied by the owner.
"""
from . import contract, correction, freeze, runner  # noqa: F401

__all__ = ["contract", "runner", "correction", "freeze"]
