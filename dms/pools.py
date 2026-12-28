"""Bound Redis concurrency per ASGI event loop and per cache process."""
from functools import lru_cache
from threading import Lock

from channels_redis.core import RedisChannelLayer
from redis import BlockingConnectionPool
from redis.asyncio import BlockingConnectionPool as AsyncPool


class QueuedChannelLayer(RedisChannelLayer):
    def create_pool(self, index):
        # channels_redis already caches one pool per host per event loop.
        # Its default ConnectionPool raises immediately during a join/leave burst.
        options = self.hosts[index].copy()
        return AsyncPool.from_url(options.pop("address"), timeout=3, **options)


class SharedCachePool:
    # Django cache wrappers are context-local under ASGI. Share the thread-safe
    # redis-py pool, never a checked-out connection or a pipeline.
    _lock = Lock()

    @classmethod
    def from_url(cls, url, **options):
        with cls._lock:
            return cls._pool(url, **options)

    @staticmethod
    @lru_cache(maxsize=4)
    def _pool(url, **options):
        return BlockingConnectionPool.from_url(url, **options)
