"""Market-data feeds: fixtures (static), synthetic (seeded random walk), replay (recorded
tapes), redis (the crypto-trader recorder's last-value keys and streams). None of them ever
contacts the venue."""

from __future__ import annotations

from revx_emulator.config import FeedConfig
from revx_emulator.feeds.base import Feed, FeedUpdate, Level, Print, Snapshot
from revx_emulator.feeds.fixtures import FixturesFeed
from revx_emulator.feeds.redis_feed import RedisFeed
from revx_emulator.feeds.replay import ReplayFeed
from revx_emulator.feeds.synthetic import SyntheticFeed


def build_feed(config: FeedConfig, start_mids: dict[str, tuple[Level, Level]]) -> Feed:
    """``start_mids``: pair -> (best bid, best ask) seeds for the synthetic walk."""
    if config.kind == "synthetic":
        return SyntheticFeed(config.seed, start_mids, step_ms=config.step_ms)
    if config.kind == "replay":
        assert config.replay_dir is not None
        return ReplayFeed(config.replay_dir, speed=config.replay_speed)
    if config.kind == "redis":
        return RedisFeed(config.redis_url, config.symbols)
    return FixturesFeed()


__all__ = [
    "Feed",
    "FeedUpdate",
    "FixturesFeed",
    "Level",
    "Print",
    "RedisFeed",
    "ReplayFeed",
    "Snapshot",
    "SyntheticFeed",
    "build_feed",
]
