from unittest.mock import Mock, patch

from django.conf import settings
from django.test import SimpleTestCase
from redis.exceptions import ConnectionError as RedisConnectionError

from .management.commands.dms_preflight import _redis_preflight


class RedisLifecycleTests(SimpleTestCase):
    @patch("redis.Redis.from_url")
    def test_preflight_uses_one_connection_and_closes_it(self, from_url):
        client = Mock()
        client.ping.return_value = True
        client.info.return_value = {
            "connected_clients": 2,
            "maxclients": 100,
            "blocked_clients": 0,
        }
        from_url.return_value = client

        clients, degraded = _redis_preflight("redis://example.invalid/0")

        self.assertFalse(degraded)
        self.assertEqual(clients["connected_clients"], 2)
        self.assertEqual(from_url.call_args.kwargs["max_connections"], 1)
        client.close.assert_called_once_with()

    @patch("redis.Redis.from_url")
    def test_client_limit_is_degraded_but_connection_is_closed(self, from_url):
        client = Mock()
        client.ping.side_effect = RedisConnectionError("max number of clients reached")
        from_url.return_value = client

        clients, degraded = _redis_preflight("redis://example.invalid/0")

        self.assertEqual(clients, {})
        self.assertTrue(degraded)
        client.close.assert_called_once_with()

    @patch("redis.Redis.from_url")
    def test_info_client_limit_is_also_degraded(self, from_url):
        client = Mock()
        client.ping.return_value = True
        client.info.side_effect = RedisConnectionError("max number of clients reached")
        from_url.return_value = client

        clients, degraded = _redis_preflight("redis://example.invalid/0")

        self.assertEqual(clients, {})
        self.assertTrue(degraded)
        client.close.assert_called_once_with()

    @patch("redis.Redis.from_url")
    def test_non_limit_redis_failure_remains_fatal(self, from_url):
        client = Mock()
        client.ping.side_effect = RedisConnectionError("connection refused")
        from_url.return_value = client

        with self.assertRaises(RedisConnectionError):
            _redis_preflight("redis://example.invalid/0")
        client.close.assert_called_once_with()

    def test_default_pool_budget_is_conservative(self):
        self.assertEqual(settings.REDIS_CACHE_MAX_CONNECTIONS, 2)
        self.assertEqual(settings.REDIS_CHANNELS_MAX_CONNECTIONS, 4)
