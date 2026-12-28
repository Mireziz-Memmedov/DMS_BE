import asyncio
from socketserver import StreamRequestHandler, ThreadingTCPServer
from threading import Thread
from unittest.mock import AsyncMock, patch

from asgiref.sync import sync_to_async
from channels.testing import WebsocketCommunicator
from django.core.cache import cache
from django.core.cache.backends.redis import RedisCache
from django.test import SimpleTestCase, TransactionTestCase
from redis.exceptions import MaxConnectionsError
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from dms.asgi import application
from dms.pools import QueuedChannelLayer, SharedCachePool
from .models import Conversation, HiddenMessage, Message, User


class PoolTests(SimpleTestCase):
    def test_cache_wrappers_reuse_real_tcp_connections(self):
        # A minimal loopback RESP2 peer records socket opens, not wrapper count.
        # Keep all wrappers alive so GC cannot hide an accidental pool per request.
        class PingPeer(StreamRequestHandler):
            def handle(self):
                self.server.clients.add(self.client_address)
                while header := self.rfile.readline():
                    parts = []
                    for _ in range(int(header[1:])):
                        size = int(self.rfile.readline()[1:])
                        parts.append(self.rfile.read(size + 2)[:-2])
                    self.wfile.write(b"+PONG\r\n" if parts[0].upper() == b"PING" else b"+OK\r\n")

        with ThreadingTCPServer(("127.0.0.1", 0), PingPeer) as server:
            server.clients = set()
            server.daemon_threads = True
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                url = f"redis://127.0.0.1:{server.server_address[1]}"
                def sample(pool_class):
                    server.clients.clear()
                    options = {"pool_class": pool_class, "protocol": 2, "max_connections": 2,
                               "timeout": 1, "socket_timeout": 2}
                    wrappers = [RedisCache(url, {"OPTIONS":options}) for _ in range(12)]
                    clients = [w._cache.get_client() for w in wrappers]
                    try:
                        self.assertTrue(all(client.ping() for client in clients))
                        return len(server.clients)
                    finally:
                        for client in clients:
                            client.connection_pool.disconnect()

                self.assertEqual(sample("redis.BlockingConnectionPool"), 12)
                self.assertEqual(sample("dms.pools.SharedCachePool"), 1)
            finally:
                server.shutdown()
                worker.join()

    def test_wrappers_share_pool_without_mixing_hosts(self):
        url = "redis://127.0.0.1:1/0"
        first = SharedCachePool.from_url(url, max_connections=2)
        self.assertIs(first, SharedCachePool.from_url(url, max_connections=2))
        self.assertIsNot(first, SharedCachePool.from_url(url+"1", max_connections=2))

    async def test_full_pool_waits_for_release_and_cancellation_does_not_leak(self):
        layer = QueuedChannelLayer(hosts=[{"address":"redis://127.0.0.1:1", "max_connections":4}])
        pool = layer.create_pool(0)
        # Exercise real redis-py allocation and cancellation, with no network.
        with patch.object(pool, "ensure_connection", AsyncMock()):
            held = [await pool.get_connection() for _ in range(4)]
            waiter = asyncio.create_task(pool.get_connection())
            cancelled = asyncio.create_task(pool.get_connection())
            await asyncio.sleep(0)
            self.assertFalse(waiter.done())
            cancelled.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await cancelled
            await pool.release(held.pop())
            held.append(await asyncio.wait_for(waiter, timeout=1))
            for conn in held:
                await pool.release(conn)
            self.assertEqual(len(pool._in_use_connections), 0)
        await pool.disconnect()


class DeliveryTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.a = User.objects.create(username="delivery-a")
        self.b = User.objects.create(username="delivery-b")
        self.room = Conversation.objects.create()
        self.room.participants.add(self.a, self.b)
        self.api = APIClient()
        self.api.force_authenticate(self.a)
        self.url = f"/api/conversations/{self.room.pk}/messages/"

    def ws(self, user, call=False):
        path = "/ws/call/" if call else f"/ws/chat/{self.room.pk}/"
        return WebsocketCommunicator(application, path,
            subprotocols=["dms", "dms-auth." + str(AccessToken.for_user(user))],
            headers=[(b"origin", b"https://localhost")])

    def test_catch_up_excludes_hidden_and_pages_forward(self):
        Message.objects.bulk_create([Message(conversation=self.room, sender=self.b, content=str(i))
                                     for i in range(105)])
        hidden = self.room.messages.order_by("pk").first()
        HiddenMessage.objects.create(message=hidden, user=self.a)
        first = self.api.get(self.url, {"after":"0"}).data
        self.assertEqual(len(first), 100)
        last = self.api.get(self.url, {"after":first[-1]["id"]}).data
        self.assertEqual([m["content"] for m in first+last], list(map(str,range(1,105))))
        for params in [{"after":"-1"}, {"after":"0","before":"3"}, {"after":str(2**63)}]:
            self.assertEqual(self.api.get(self.url,params).status_code,400)

    async def test_ack_survives_channel_failure_and_rest_replay(self):
        socket = self.ws(self.a)
        self.assertTrue((await socket.connect(timeout=5))[0])
        with patch("channels.layers.InMemoryChannelLayer.group_send", side_effect=MaxConnectionsError()):
            await socket.send_json_to({"message":"one", "client_id":"qa-1", "ack":True})
            ack = await socket.receive_json_from(timeout=5)
            self.assertEqual(ack["event"],"message_ack")
            await socket.send_json_to({"type":"ping"})
            self.assertEqual(await socket.receive_json_from(timeout=5),{"type":"pong"})
        retry = await sync_to_async(self.api.post)(self.url+"create/",
            {"content":"one","client_id":"qa-1"},format="json")
        self.assertEqual(retry.status_code,200)
        self.assertEqual(retry.data["id"],ack["message"]["id"])
        self.assertEqual(await self.room.messages.acount(),1)
        await socket.disconnect()

    def test_rest_receipts_and_hide_survive_redis_failure(self):
        with patch("channels.layers.InMemoryChannelLayer.group_send", side_effect=MaxConnectionsError()):
            post = self.api.post(self.url+"create/", {"content":"offline","client_id":"offline"},format="json")
            self.assertEqual(post.status_code,201)
            self.api.force_authenticate(self.b)
            mid = post.data["id"]
            r = self.api.post(f"/api/conversations/{self.room.pk}/read/",{"ids":[mid]},format="json")
            self.assertEqual(r.status_code,200)
            self.assertTrue(self.api.get(self.url).data[0]["read_at"])
            r = self.api.post(f"/api/messages/{mid}/delete/", {"scope":"me"},format="json")
            self.assertEqual(r.status_code,204)
            self.assertEqual(self.api.get(self.url).data,[])

    async def test_closed_channel_layer_refuses_handshake(self):
        with patch("channels.layers.InMemoryChannelLayer.group_add", side_effect=MaxConnectionsError()):
            for call in (False,True):
                socket = self.ws(self.a,call)
                self.assertEqual(await socket.connect(timeout=5),(False,1013))
                await socket.wait(timeout=3)

    async def test_heartbeat_both_channels_and_no_duplicate_echo(self):
        sender, peer, call = self.ws(self.a), self.ws(self.b), self.ws(self.a,True)
        for ws in (sender,peer,call):
            self.assertTrue((await ws.connect(timeout=5))[0])
            await ws.send_json_to({"type":"ping"})
            self.assertEqual((await ws.receive_json_from(timeout=5))["type"],"pong")
        await sender.send_json_to({"message":"test", "client_id":"qa-2", "ack":True})
        ack = await sender.receive_json_from(timeout=5)
        self.assertEqual((await peer.receive_json_from(timeout=5))["message"]["id"],ack["message"]["id"])
        self.assertTrue(await sender.receive_nothing(timeout=.1))
        await peer.send_json_to({"message":"collision","client_id":"qa-2","ack":True})
        self.assertEqual(await peer.receive_json_from(timeout=5),
                         {"event":"message_rejected","status":409,"client_id":"qa-2"})
        for ws in (sender,peer,call):
            await ws.disconnect()
