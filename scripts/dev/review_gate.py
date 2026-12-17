#!/usr/bin/env python3
"""Temporary root-only compatibility shim until dev is released to master."""
from __future__ import annotations

import os
import sys
from pathlib import Path

target = Path(__file__).resolve().parents[1] / "check" / "review_gate.py"
os.execv(sys.executable, [sys.executable, str(target), *sys.argv[1:]])
