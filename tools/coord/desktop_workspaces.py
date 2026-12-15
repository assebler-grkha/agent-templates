"""Desktop workspace management actions (P2)."""

from __future__ import annotations

from collections.abc import Callable

# AGENT:STUB P0 desktop API contract; domain handlers are implemented in later phases.
ACTIONS: dict[str, Callable[[object, dict], dict]] = {}
