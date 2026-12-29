"""Normalize harness-reported terminal activity without inferring completion."""
from __future__ import annotations

from typing import Literal

Activity = Literal["working", "idle", "unknown"]


def normalize_activity(harness: str, status_value: object) -> Activity:
    """Map a harness status value to a conservative activity observation.

    ``done`` from Pi means the agent finished its current turn, not that a task
    report was delivered or reconciled.  Unknown harnesses and values are never
    treated as idle candidates.
    """
    kind = str(harness or "").strip().lower()
    value = str(status_value or "").strip().lower()
    if kind in {"pi", "pi-cli", "pi_coding_agent"}:
        if value == "working":
            return "working"
        if value in {"done", "idle"}:
            return "idle"
        return "unknown"
    return "unknown"
