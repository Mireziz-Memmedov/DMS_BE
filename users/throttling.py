"""Redis-resilient DRF throttles."""

import logging

from django.core.cache import caches
from redis.exceptions import RedisError
from rest_framework.throttling import ScopedRateThrottle, UserRateThrottle


logger = logging.getLogger(__name__)


class RedisFallbackThrottleMixin:
    """Keep a bounded local rate limit when the shared Redis cache fails."""

    fallback_cache_alias = "throttle_fallback"

    def allow_request(self, request, view):
        try:
            return super().allow_request(request, view)
        except (RedisError, OSError):
            # Never emit the exception text: it may contain connection details.
            logger.warning(
                "Redis throttle store unavailable; using local fallback (%s).",
                self.__class__.__name__,
            )
            return self._allow_with_fallback(request, view)

    def _allow_with_fallback(self, request, view):
        key = self.get_cache_key(request, view)
        if key is None:
            return True

        cache = caches[self.fallback_cache_alias]
        cache_key = f"dms:throttle:fallback:{self.__class__.__name__}:{key}"
        now = self.timer()
        history = list(cache.get(cache_key, []))
        history = [timestamp for timestamp in history if timestamp > now - self.duration]

        self.history = history
        self.now = now
        if len(history) >= self.num_requests:
            return False

        history.insert(0, now)
        cache.set(cache_key, history, self.duration)
        return True


class ResilientUserRateThrottle(RedisFallbackThrottleMixin, UserRateThrottle):
    """User throttle with a local fallback when Redis is exhausted/unavailable."""


class ResilientScopedRateThrottle(RedisFallbackThrottleMixin, ScopedRateThrottle):
    """Scoped throttle with a local fallback when Redis is exhausted/unavailable."""
