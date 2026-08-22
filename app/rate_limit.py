from __future__ import annotations

import asyncio
import time


class TokenBucket:
    def __init__(self, capacity: int, refill_per_second: float) -> None:
        self.capacity = float(capacity)
        self.tokens = float(capacity)
        self.refill_per_second = refill_per_second
        self.updated = time.monotonic()
        self.lock = asyncio.Lock()

    async def consume(self) -> tuple[bool, int]:
        async with self.lock:
            now = time.monotonic()
            elapsed = now - self.updated
            self.updated = now
            self.tokens = min(self.capacity, self.tokens + elapsed * self.refill_per_second)
            if self.tokens >= 1.0:
                self.tokens -= 1.0
                return True, 0
            wait = max(1, int((1.0 - self.tokens) / self.refill_per_second + 0.999))
            return False, wait
