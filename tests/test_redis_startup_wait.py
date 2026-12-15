"""
DEE-34 tests for the import-time Redis probe in `core/memory.py`.

`USE_REDIS` is latched once per process. With Redis running as a container on
the same host, the app can boot a moment before Redis accepts connections (a
host reboot restarts containers without `depends_on` ordering), so
`_redis_ok` must be able to wait instead of latching the in-process fallback.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import List

import pytest

from core import memory as memory_mod


class _FakeClock:
    """Deterministic stand-in for the `time` module: sleeping advances it."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: List[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class _FlakyClient:
    """`ping()` raises until `failures` attempts have been made."""

    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.pings = 0

    def ping(self) -> bool:
        self.pings += 1
        if self.pings <= self.failures:
            raise ConnectionError("redis not accepting connections yet")
        return True


@pytest.fixture
def clock(monkeypatch) -> _FakeClock:
    fake = _FakeClock()
    monkeypatch.setattr(
        memory_mod, "time", SimpleNamespace(monotonic=fake.monotonic, sleep=fake.sleep)
    )
    return fake


def _patch_client(monkeypatch, client: _FlakyClient) -> None:
    monkeypatch.setattr(memory_mod.redis, "from_url", lambda *args, **kwargs: client)


def test_waits_for_redis_that_starts_late(monkeypatch, clock):
    client = _FlakyClient(failures=3)
    _patch_client(monkeypatch, client)

    assert memory_mod._redis_ok("redis://redis:6379/0", wait_seconds=15) is True
    assert client.pings == 4
    assert len(clock.sleeps) == 3


def test_gives_up_once_the_wait_expires(monkeypatch, clock):
    client = _FlakyClient(failures=10_000)
    _patch_client(monkeypatch, client)

    assert memory_mod._redis_ok("redis://redis:6379/0", wait_seconds=2) is False
    # Bounded by the deadline, not an unbounded retry loop.
    assert sum(clock.sleeps) == pytest.approx(2.0)


def test_no_wait_means_a_single_attempt(monkeypatch, clock):
    """Default (local dev, tests): an absent Redis must not slow startup."""
    client = _FlakyClient(failures=10_000)
    _patch_client(monkeypatch, client)

    assert memory_mod._redis_ok("redis://127.0.0.1:1/0") is False
    assert client.pings == 1
    assert clock.sleeps == []
