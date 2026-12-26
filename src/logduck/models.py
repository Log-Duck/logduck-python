"""Data returned by the LogDuck API."""

from __future__ import annotations

from dataclasses import dataclass

__all__ = ["LogDuckResponse"]


@dataclass(frozen=True)
class LogDuckResponse:
    """An accepted event, as the API describes it back to us."""

    success: bool
    event_id: str
    time: str
