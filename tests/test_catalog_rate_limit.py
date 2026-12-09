from __future__ import annotations

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from catalog_gate.catalog_rate_limit import CrossProcessIntervalLimiter


def test_cross_process_interval_slots_are_atomic_and_deadline_bounded() -> None:
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "catalog_limits.sqlite3"
        first = CrossProcessIntervalLimiter(path)
        second = CrossProcessIntervalLimiter(path)
        first._initialize_sync()
        first_slot, first_wait = first._try_acquire_sync("tns", 4.0, 100.0)
        blocked_slot, blocked_wait = second._try_acquire_sync("tns", 4.0, 100.0)
        second_slot, second_wait = second._try_acquire_sync("tns", 4.0, 104.0)

        assert first_slot is not None
        assert first_slot.reserved_at == 100.0
        assert first_wait == 0.0
        assert blocked_slot is None
        assert blocked_wait == 4.0
        assert second_slot is not None
        assert second_slot.reserved_at == 104.0
        assert second_wait == 0.0


def test_async_limiter_failure_is_fail_closed() -> None:
    async def run() -> None:
        with TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "not-a-directory"
            blocker.write_text("file", encoding="utf-8")
            limiter = CrossProcessIntervalLimiter(blocker / "limits.sqlite3")
            try:
                await limiter.acquire(
                    "tns",
                    min_interval_seconds=4.0,
                    max_wait_seconds=1.0,
                )
            except Exception as exc:
                assert "limiter" in str(exc)
            else:
                raise AssertionError("limiter storage failure must not fail open")

    asyncio.run(run())
