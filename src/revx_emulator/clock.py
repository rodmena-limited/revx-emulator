"""The emulator's venue clock: a base clock plus an operator-controlled offset (clock-skew fault).

Every timestamp the emulator emits or checks (signature window, ``metadata.timestamp``, error
bodies, order dates, buckets) goes through the same ``VenueClock`` so a skew fault moves the
whole venue, exactly as a mis-set venue clock would.
"""

from __future__ import annotations

from collections.abc import Callable


class VenueClock:
    def __init__(self, base: Callable[[], int]) -> None:
        self._base = base
        self.offset_ms = 0

    def __call__(self) -> int:
        return self._base() + self.offset_ms

    def base_now(self) -> int:
        return self._base()
