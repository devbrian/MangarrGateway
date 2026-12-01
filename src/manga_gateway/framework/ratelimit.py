"""Per-source rate-limiter seam.

Thin wrapper over ``aiolimiter.AsyncLimiter`` (token bucket). One limiter per
``sourceKey``, keyed to that source's ``rateLimitPerMinute`` from ``/caps``.
Phase 1 establishes the seam; no limits are exercised until Phase 2.
"""

from __future__ import annotations

from aiolimiter import AsyncLimiter


class RateLimiter:
    """Lazily provisions one ``AsyncLimiter`` per source key (Phase 2 use)."""

    def __init__(self) -> None:
        self._limiters: dict[str, AsyncLimiter] = {}

    def for_source(
        self, source_key: str, max_rate: int, *, time_period: float = 60
    ) -> AsyncLimiter:
        """Return (creating if needed) the limiter for ``source_key``.

        ``time_period`` defaults to 60 s (a per-minute bucket, every existing caller).
        261201-ej5: the image bucket passes ``time_period=1`` — an ``AsyncLimiter``
        starts FULL, so a 60 s bucket allows a burst of a whole minute's budget at once,
        far over a short-window (~120 req / 10 s) upstream throttle.
        """
        limiter = self._limiters.get(source_key)
        if limiter is None:
            limiter = AsyncLimiter(max_rate, time_period=time_period)
            self._limiters[source_key] = limiter
        return limiter
