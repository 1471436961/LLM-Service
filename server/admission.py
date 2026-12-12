import asyncio
from collections import Counter, deque
from time import monotonic

from server.errors import ServiceError


class Admission:
    """FIFO permits. All state transitions run on the single gateway event loop."""

    def __init__(self, slots, waiting, timeout):
        if not (1 <= slots <= 64 and 0 <= waiting <= 112 and slots + waiting <= 120):
            raise ValueError("invalid gateway capacity")
        self.slots = slots
        self.waiting = waiting
        self.timeout = timeout
        self.active = 0
        self.queue = deque()
        self.counters = Counter(dict.fromkeys((
            "completed", "rejected", "cancelled", "timed_out", "failed", "abort_acknowledged",
        ), 0))
        self.queue_ms = 0.0
        self.request_ms = 0.0
        self.peak_active = 0
        self.peak_queued = 0

    async def take(self):
        if self.active < self.slots and not self.queue:
            self.active += 1
            self.peak_active = max(self.peak_active, self.active)
            return
        if len(self.queue) >= self.waiting:
            self.counters["rejected"] += 1
            raise ServiceError(429, "queue_full", "Gateway queue is full", headers={"Retry-After": "1"})
        permit = asyncio.get_running_loop().create_future()
        begin = monotonic()
        self.queue.append(permit)
        self.peak_queued = max(self.peak_queued, len(self.queue))
        try:
            await asyncio.wait_for(asyncio.shield(permit), timeout=self.timeout)
        except BaseException as error:
            if permit.done():
                self.release()
            else:
                self.queue.remove(permit)
            if isinstance(error, TimeoutError):
                self.counters["timed_out"] += 1
                raise ServiceError(504, "queue_timeout", "Gateway queue timed out") from None
            self.counters["cancelled"] += 1
            raise
        finally:
            self.queue_ms += (monotonic() - begin) * 1000

    def release(self):
        if self.queue:
            self.queue.popleft().set_result(None)
        else:
            self.active -= 1

    def snapshot(self):
        return {"active": self.active, "queued": len(self.queue), "counters": dict(self.counters),
                "peak_active": self.peak_active, "peak_queued": self.peak_queued,
                "queue_ms_total": round(self.queue_ms, 3), "request_ms_total": round(self.request_ms, 3)}
