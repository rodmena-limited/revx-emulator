"""The static feed: the books and tape loaded from the fixtures directory never move.

Books and prints can still be pushed by hand through ``POST /_admin/feed`` (the conformance
suite seeds recorded fixtures that way).
"""

from __future__ import annotations

from typing import Any

from revx_emulator.feeds.base import FeedUpdate


class FixturesFeed:
    name = "fixtures"

    def __init__(self) -> None:
        self.pumps = 0

    async def start(self, now_ms: int) -> None:
        return None

    async def pump(self, now_ms: int) -> FeedUpdate:
        self.pumps += 1
        return FeedUpdate()

    async def close(self) -> None:
        return None

    def describe(self) -> dict[str, Any]:
        return {"kind": self.name, "pumps": self.pumps, "static": True}
