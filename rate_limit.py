# rate_limit.py - small, dependency-free in-memory rate limiting.
#
#   SlidingWindowLimiter — caps requests per key within a time window (stops loops
#                          / double-clicks hammering the trigger endpoints).
#   PhoneCooldown        — prevents dialing the SAME phone number again within a
#                          cooldown window (the real footgun: repeat-dialing one
#                          customer, and burning Twilio/OpenAI cost).
#
# Uses time.monotonic() for interval math (immune to clock changes). In-memory is
# fine for a single-instance service; move to Redis if you ever run multiple workers.

import time
from collections import defaultdict, deque
from threading import Lock
from typing import Optional


class SlidingWindowLimiter:
    def __init__(self, max_requests: int, window_seconds: float):
        self.max = max_requests
        self.window = window_seconds
        self._hits = defaultdict(deque)
        self._lock = Lock()

    def allow(self, key: str, now: Optional[float] = None) -> bool:
        """True if a request under `key` is allowed right now; records it if so."""
        now = time.monotonic() if now is None else now
        with self._lock:
            dq = self._hits[key]
            cutoff = now - self.window
            while dq and dq[0] < cutoff:
                dq.popleft()
            if len(dq) >= self.max:
                return False
            dq.append(now)
            return True


class PhoneCooldown:
    def __init__(self, cooldown_seconds: float):
        self.cooldown = cooldown_seconds
        self._last = {}
        self._lock = Lock()

    def try_reserve(self, phone: str, now: Optional[float] = None) -> bool:
        """
        Atomically check-and-mark: returns True and reserves the number if it hasn't
        been dialed within the cooldown, else False (blocked). Empty phone → allowed.
        """
        if not phone:
            return True
        now = time.monotonic() if now is None else now
        with self._lock:
            last = self._last.get(phone)
            if last is not None and (now - last) < self.cooldown:
                return False
            self._last[phone] = now
            return True

    def seconds_left(self, phone: str, now: Optional[float] = None) -> float:
        now = time.monotonic() if now is None else now
        last = self._last.get(phone)
        if last is None:
            return 0.0
        return max(0.0, self.cooldown - (now - last))

    def clear(self, phone: str) -> None:
        with self._lock:
            self._last.pop(phone, None)
