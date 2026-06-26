import asyncio
from dataclasses import dataclass


@dataclass(frozen=True)
class LimitDecision:
    acquired: bool
    in_flight: int
    limit: int


class LocalConcurrencyLimiter:
    def __init__(self, limit: int):
        if limit < 1:
            raise ValueError("limit must be >= 1")
        self._limit = limit
        self._in_flight = 0
        self._lock = asyncio.Lock()

    @property
    def in_flight(self) -> int:
        return self._in_flight

    @property
    def limit(self) -> int:
        return self._limit

    async def try_acquire(self) -> LimitDecision:
        async with self._lock:
            if self._in_flight >= self._limit:
                return LimitDecision(False, self._in_flight, self._limit)
            self._in_flight += 1
            return LimitDecision(True, self._in_flight, self._limit)

    async def release(self) -> None:
        async with self._lock:
            if self._in_flight > 0:
                self._in_flight -= 1
