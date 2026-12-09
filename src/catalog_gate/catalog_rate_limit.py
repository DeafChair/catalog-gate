from __future__ import annotations

"""Cross-process interval reservations for external astronomy catalogs."""

import asyncio
import os
import socket
import sqlite3
import time
import uuid
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from .paths import state_dir


DEFAULT_RATE_LIMIT_DB = Path(
    os.environ.get(
        "CATALOG_RATE_LIMIT_DB",
        str(state_dir() / "catalog_rate_limits.sqlite3"),
    )
).expanduser()


class CatalogRateLimitError(RuntimeError):
    """The shared limiter could not safely allocate a request slot."""


@dataclass(frozen=True, slots=True)
class RateLimitReservation:
    namespace: str
    reserved_at: float
    wait_seconds: float
    owner: str


class CrossProcessIntervalLimiter:
    def __init__(self, path: Path = DEFAULT_RATE_LIMIT_DB) -> None:
        self.path = Path(path)
        self.owner = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:12]}"
        self._initialized = False
        self._init_lock = asyncio.Lock()

    async def acquire(
        self,
        namespace: str,
        *,
        min_interval_seconds: float,
        max_wait_seconds: float,
    ) -> RateLimitReservation:
        await self._ensure_initialized()
        namespace = str(namespace)
        interval = max(0.0, float(min_interval_seconds))
        deadline = time.monotonic() + max(0.0, float(max_wait_seconds))
        while True:
            try:
                reservation, wait_seconds = await asyncio.to_thread(
                    self._try_acquire_sync,
                    namespace,
                    interval,
                    time.time(),
                )
            except (OSError, sqlite3.Error) as exc:
                raise CatalogRateLimitError(
                    f"shared catalog limiter unavailable: {type(exc).__name__}: {exc}"
                ) from exc
            if reservation is not None:
                return reservation
            remaining = max(0.0, deadline - time.monotonic())
            if wait_seconds > remaining:
                raise CatalogRateLimitError(
                    f"shared catalog limiter wait exceeds deadline for {namespace}"
                )
            await asyncio.sleep(max(0.001, wait_seconds))

    async def _ensure_initialized(self) -> None:
        if self._initialized:
            return
        async with self._init_lock:
            if self._initialized:
                return
            try:
                await asyncio.to_thread(self._initialize_sync)
            except (OSError, sqlite3.Error) as exc:
                raise CatalogRateLimitError(
                    f"cannot initialize shared catalog limiter: {type(exc).__name__}: {exc}"
                ) from exc
            self._initialized = True

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def _initialize_sync(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn, conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS interval_limits (
                    namespace TEXT PRIMARY KEY,
                    next_allowed_at REAL NOT NULL,
                    last_reserved_at REAL NOT NULL,
                    owner TEXT NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )

    def _try_acquire_sync(
        self,
        namespace: str,
        min_interval_seconds: float,
        now: float,
    ) -> tuple[RateLimitReservation | None, float]:
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT next_allowed_at FROM interval_limits WHERE namespace=?",
                    (namespace,),
                ).fetchone()
                next_allowed = float(row["next_allowed_at"] or 0.0) if row else 0.0
                wait_seconds = max(0.0, next_allowed - float(now))
                if wait_seconds > 0:
                    conn.rollback()
                    return None, wait_seconds
                reserved_at = float(now)
                conn.execute(
                    """
                    INSERT INTO interval_limits(
                        namespace,next_allowed_at,last_reserved_at,owner,updated_at
                    ) VALUES (?,?,?,?,?)
                    ON CONFLICT(namespace) DO UPDATE SET
                        next_allowed_at=excluded.next_allowed_at,
                        last_reserved_at=excluded.last_reserved_at,
                        owner=excluded.owner,
                        updated_at=excluded.updated_at
                    """,
                    (
                        namespace,
                        reserved_at + min_interval_seconds,
                        reserved_at,
                        self.owner,
                        now,
                    ),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return RateLimitReservation(
            namespace=namespace,
            reserved_at=reserved_at,
            wait_seconds=wait_seconds,
            owner=self.owner,
        ), 0.0
