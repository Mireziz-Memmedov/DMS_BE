import base64
import hashlib
import hmac
import os
import time
from unittest.mock import AsyncMock, patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.test import TransactionTestCase
from channels.db import database_sync_to_async
from channels.testing import WebsocketCommunicator
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from .middleware import JWTAuthMiddleware
from .models import (
    CallSession,
    Conversation,
    ConversationState,
    Message,
    MessageReceipt,
    PushDevice,
)
from .push import _send_apns, _send_fcm, notify_user
from .views import turn_credentials
from dms.asgi import application


class TurnCredentialTests(SimpleTestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.user = get_user_model()(pk=73)

    def get_credentials(self):
        request = self.factory.get("/api/turn-credentials/")
        force_authenticate(request, user=self.user)
        return turn_credentials(request)

    def test_requires_authentication(self):
        response = turn_credentials(self.factory.get("/api/turn-credentials/"))

        self.assertEqual(response.status_code, 401)

    @patch.dict(os.environ, {"TURN_SHARED_SECRET": "test-secret", "TURN_URLS": "turns:turn.example.test:443"})
    def test_returns_short_lived_turn_credentials(self):
        response = self.get_credentials()

        self.assertEqual(response.status_code, 200)
        turn = response.data["ice_servers"][-1]
        self.assertEqual(turn["urls"], ["turns:turn.example.test:443"])
        self.assertGreater(response.data["expires_at"], int(time.time()))
        expected = base64.b64encode(
            hmac.new(
                b"test-secret",
                turn["username"].encode("utf-8"),
                hashlib.sha1,
            ).digest()
        ).decode("ascii")
        self.assertEqual(turn["credential"], expected)
        self.assertNotIn("test-secret", str(response.data))

    @patch.dict(os.environ, {"TURN_SHARED_SECRET": "", "TURN_URLS": ""})
    def test_stun_fallback_does_not_return_static_turn_credentials(self):
        response = self.get_credentials()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data["ice_servers"],
            [{"urls": "stun:stun.l.google.com:19302"}],
        )


class WebSocketTokenTests(SimpleTestCase):
    async def test_reads_token_from_websocket_subprotocol(self):
        app = AsyncMock()
        middleware = JWTAuthMiddleware(app)
        scope = {"type": "websocket", "subprotocols": ["jwt", "access-token"]}

        with patch.object(middleware, "get_user", new=AsyncMock(return_value=object())) as get_user:
            await middleware(scope, AsyncMock(), AsyncMock())

        get_user.assert_awaited_once_with("access-token")
        self.assertIn("user", scope)

    async def test_ignores_query_string_tokens(self):
        app = AsyncMock()
        middleware = JWTAuthMiddleware(app)
        scope = {"type": "websocket", "query_string": b"token=should-not-be-used", "subprotocols": []}

        with patch.object(middleware, "get_user", new=AsyncMock(return_value=object())) as get_user:
            await middleware(scope, AsyncMock(), AsyncMock())

        get_user.assert_awaited_once_with(None)


class MessageFeatureTests(TestCase):
    def setUp(self):
        self.alice = get_user_model().objects.create_user(
            username="alice", password="A-test-password-123!"
        )
        self.bob = get_user_model().objects.create_user(
            username="bob", password="B-test-password-123!"
        )
        self.conversation = Conversation.objects.create()
        self.conversation.participants.set([self.alice, self.bob])
        ConversationState.objects.bulk_create(
            [
                ConversationState(conversation=self.conversation, user=self.alice),
                ConversationState(conversation=self.conversation, user=self.bob),
            ]
        )
        self.client = APIClient()
        # Render terminates TLS before forwarding requests to Daphne. Keep the
        # production SSL redirect enabled and model Render's proxy header in API tests.
        self.client.defaults["HTTP_X_FORWARDED_PROTO"] = "https"
        self.client.force_authenticate(self.alice)

    def create_message(self, client_id="message-client-1", content="Hello"):
        return self.client.post(
            f"/api/conversations/{self.conversation.id}/messages/create/",
            {"content": content, "client_id": client_id},
            format="json",
        )

    def test_idempotency_and_client_id_cannot_be_reused_by_another_user(self):
        first = self.create_message()
        retry = self.create_message()

        self.assertEqual(first.status_code, 201)
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(Message.objects.count(), 1)

        self.client.force_authenticate(self.bob)
        conflict = self.create_message()
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(Message.objects.count(), 1)

    def test_delivery_and_read_status_are_per_recipient(self):
        sent = self.create_message()
        message_id = sent.data["id"]
        receipt = MessageReceipt.objects.get(message_id=message_id, user=self.bob)
        self.assertIsNone(receipt.delivered_at)

        self.client.force_authenticate(self.bob)
        fetched = self.client.get(f"/api/conversations/{self.conversation.id}/messages/")
        self.assertEqual(fetched.status_code, 200)
        receipt.refresh_from_db()
        self.assertIsNotNone(receipt.delivered_at)

        read = self.client.post(
            f"/api/conversations/{self.conversation.id}/messages/read/",
            {"message_ids": [message_id]},
            format="json",
        )
        self.assertEqual(read.data["updated"], 1)

        self.client.force_authenticate(self.alice)
        refreshed = self.client.get(f"/api/conversations/{self.conversation.id}/messages/")
        self.assertEqual(refreshed.data[0]["delivery_status"], "read")

    def test_reaction_toggles_and_is_visible_to_both_users(self):
        message_id = self.create_message().data["id"]
        self.client.force_authenticate(self.bob)
        endpoint = f"/api/conversations/{self.conversation.id}/messages/{message_id}/reaction/"

        added = self.client.post(endpoint, {"emoji": "👍"}, format="json")
        self.assertTrue(added.data["reacted"])
        self.assertEqual(added.data["reactions"][0]["count"], 1)

        removed = self.client.post(endpoint, {"emoji": "👍"}, format="json")
        self.assertFalse(removed.data["reacted"])
        self.assertEqual(removed.data["reactions"], [])

    def test_hide_message_is_private_but_delete_everyone_is_global(self):
        message_id = self.create_message().data["id"]
        hide_url = f"/api/conversations/{self.conversation.id}/messages/{message_id}/hide/"
        self.client.post(hide_url, {}, format="json")
        self.assertEqual(self.client.get(f"/api/conversations/{self.conversation.id}/messages/").data, [])

        self.client.force_authenticate(self.bob)
        visible = self.client.get(f"/api/conversations/{self.conversation.id}/messages/")
        self.assertEqual(len(visible.data), 1)

        delete_url = f"/api/conversations/{self.conversation.id}/messages/{message_id}/delete-everyone/"
        forbidden = self.client.post(delete_url, {}, format="json")
        self.assertEqual(forbidden.status_code, 403)

        self.client.force_authenticate(self.alice)
        deleted = self.client.post(delete_url, {}, format="json")
        self.assertTrue(deleted.data["deleted_for_everyone"])
        self.client.force_authenticate(self.bob)
        globally_visible = self.client.get(f"/api/conversations/{self.conversation.id}/messages/")
        self.assertTrue(globally_visible.data[0]["deleted_for_everyone"])
        self.assertEqual(globally_visible.data[0]["content"], "")

    def test_conversation_hide_only_affects_current_users_list(self):
        url = f"/api/conversations/{self.conversation.id}/hide/"
        hidden = self.client.delete(url)
        self.assertEqual(hidden.status_code, 204)
        self.assertEqual(self.client.get("/api/conversations/").data, [])

        self.client.force_authenticate(self.bob)
        self.assertEqual(len(self.client.get("/api/conversations/").data), 1)

    def test_conversation_mute_is_private_to_current_user(self):
        url = f"/api/conversations/{self.conversation.id}/mute/"
        muted = self.client.put(url, {"muted": True}, format="json")
        self.assertTrue(muted.data["muted"])
        self.assertTrue(self.client.get("/api/conversations/").data[0]["is_muted"])

        self.client.force_authenticate(self.bob)
        self.assertFalse(self.client.get("/api/conversations/").data[0]["is_muted"])

    def test_direct_conversation_creation_reuses_existing_pair_and_unhides_it(self):
        self.client.delete(f"/api/conversations/{self.conversation.id}/hide/")
        response = self.client.post(
            "/api/conversations/create/",
            {"participants": [self.bob.id]},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["id"], self.conversation.id)
        self.assertEqual(Conversation.objects.count(), 1)
        self.assertEqual(len(self.client.get("/api/conversations/").data), 1)

    def test_web_push_device_registration_updates_and_is_user_scoped(self):
        body = {
            "device_id": "browser-1",
            "platform": "web",
            "endpoint": "https://push.example.test/sub/1",
            "p256dh": "public-key",
            "auth": "auth-secret",
        }
        endpoint = "/api/push/devices/"
        first = self.client.post(endpoint, body, format="json")
        second = self.client.post(endpoint, {**body, "auth": "updated"}, format="json")
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 201)
        self.assertEqual(PushDevice.objects.count(), 1)
        self.assertEqual(PushDevice.objects.get().auth, "updated")

        self.client.force_authenticate(self.bob)
        missing = self.client.delete("/api/push/devices/browser-1/")
        self.assertEqual(missing.status_code, 404)

    def test_ios_standard_and_voip_tokens_update_the_same_device_independently(self):
        endpoint = "/api/push/devices/"
        standard = self.client.post(
            endpoint,
            {"device_id": "ios-device-1", "platform": "ios", "token": "standard-apns"},
            format="json",
        )
        voip = self.client.post(
            endpoint,
            {"device_id": "ios-device-1", "platform": "ios", "voip_token": "voip-apns"},
            format="json",
        )
        self.assertEqual(standard.status_code, 201)
        self.assertEqual(voip.status_code, 201)
        device = PushDevice.objects.get(device_id="ios-device-1")
        self.assertEqual(device.token, "standard-apns")
        self.assertEqual(device.voip_token, "voip-apns")

    def test_notification_preferences_are_saved_per_user(self):
        endpoint = "/api/notification-preferences/"
        response = self.client.get(endpoint)
        self.assertTrue(response.data["messages_enabled"])
        updated = self.client.put(
            endpoint,
            {"messages_enabled": False, "calls_enabled": True},
            format="json",
        )
        self.assertFalse(updated.data["messages_enabled"])
        self.client.force_authenticate(self.bob)
        self.assertTrue(self.client.get(endpoint).data["messages_enabled"])

    @patch("users.push._send_device")
    def test_push_delivery_is_deduplicated_and_respects_mute(self, send_device):
        PushDevice.objects.create(
            user=self.bob,
            device_id="browser-push-1",
            platform="web",
            endpoint="https://push.example.test/sub/unique",
            p256dh="p256dh",
            auth="auth",
        )
        result = notify_user(
            self.bob.id, "Alice", "Hello", "message-1-bob",
            self.conversation.id, "message",
        )
        self.assertEqual(result["sent"], 1)
        self.assertEqual(send_device.call_count, 1)
        second = notify_user(
            self.bob.id, "Alice", "Hello", "message-1-bob",
            self.conversation.id, "message",
        )
        self.assertEqual(second["sent"], 0)
        self.assertEqual(send_device.call_count, 1)

        ConversationState.objects.filter(
            user=self.bob, conversation=self.conversation
        ).update(is_muted=True)
        muted = notify_user(
            self.bob.id, "Alice", "New", "message-2-bob",
            self.conversation.id, "message",
        )
        self.assertEqual(muted["skipped"], "muted")
        self.assertEqual(send_device.call_count, 1)

    @patch.dict(os.environ, {"FCM_SERVICE_ACCOUNT_FILE": "test-service-account.json", "FCM_PROJECT_ID": "dms-test"})
    @patch("users.push.requests.post")
    @patch("users.push.service_account.Credentials.from_service_account_file")
    def test_fcm_call_is_data_only_for_native_callstyle(self, from_file, post):
        credentials = from_file.return_value
        credentials.token = "test-access-token"
        response = post.return_value
        response.raise_for_status.return_value = None
        device = PushDevice(
            platform="android", token="device-token", user=self.bob, device_id="android-1"
        )
        payload = {
            "title": "Alice zəng edir",
            "body": "DMS-də sizə səsli zəng gəlir",
            "notification_id": "dms-call-call-1-2",
            "conversation_id": str(self.conversation.id),
            "kind": "call",
            "call_id": "call-1",
            "from_user_id": str(self.alice.id),
        }
        _send_fcm(device, payload)

        message = post.call_args.kwargs["json"]["message"]
        self.assertNotIn("notification", message)
        self.assertEqual(message["data"]["kind"], "call")
        self.assertEqual(message["data"]["call_id"], "call-1")
        self.assertEqual(message["android"]["priority"], "HIGH")
        self.assertEqual(message["android"]["ttl"], "30s")

    @patch.dict(os.environ, {
        "APNS_BUNDLE_ID": "az.mireziz.dms",
        "APNS_USE_SANDBOX": "1",
        "APNS_KEY_ID": "test-key-id",
        "APNS_TEAM_ID": "test-team",
        "APNS_AUTH_KEY_PATH": "test-key.p8",
    })
    @patch("users.push._apns_provider_token", return_value="provider-token")
    @patch("users.push.httpx.Client")
    def test_apns_calls_use_voip_token_topic_and_push_type(self, client_class, provider_token):
        response = client_class.return_value.__enter__.return_value.post.return_value
        response.raise_for_status.return_value = None
        device = PushDevice(
            platform="ios", token="standard-token", voip_token="voip-device-token",
            user=self.bob, device_id="ios-1",
        )
        _send_apns(device, {
            "title": "Alice zəng edir",
            "body": "DMS-də sizə səsli zəng gəlir",
            "notification_id": "dms-call-call-1-2",
            "conversation_id": str(self.conversation.id),
            "kind": "call",
            "call_id": "call-1",
            "from_user_id": str(self.alice.id),
        })

        post = client_class.return_value.__enter__.return_value.post
        self.assertIn("/3/device/voip-device-token", post.call_args.args[0])
        self.assertEqual(post.call_args.kwargs["headers"]["apns-topic"], "az.mireziz.dms.voip")
        self.assertEqual(post.call_args.kwargs["headers"]["apns-push-type"], "voip")
        self.assertEqual(post.call_args.kwargs["json"]["call_id"], "call-1")

    @patch("users.views.notify_user")
    def test_call_history_does_not_send_a_second_incoming_call_push(self, notify):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                f"/api/conversations/{self.conversation.id}/calls/create/",
                {"call_duration": 18},
                format="json",
            )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["message_type"], "call")
        notify.assert_not_called()

    def test_message_pages_are_chronological_and_reject_invalid_cursor(self):
        first = self.create_message("chronological-1", "one").data["id"]
        second = self.create_message("chronological-2", "two").data["id"]
        third = self.create_message("chronological-3", "three").data["id"]

        response = self.client.get(f"/api/conversations/{self.conversation.id}/messages/")
        self.assertEqual([item["id"] for item in response.data], [first, second, third])
        older = self.client.get(
            f"/api/conversations/{self.conversation.id}/messages/?before={third}"
        )
        self.assertEqual([item["id"] for item in older.data], [first, second])
        invalid = self.client.get(
            f"/api/conversations/{self.conversation.id}/messages/?before=nope"
        )
        self.assertEqual(invalid.status_code, 400)


class ChatWebSocketTests(TransactionTestCase):
    def setUp(self):
        self.alice = get_user_model().objects.create_user(
            username="socket-alice", password="A-test-password-123!"
        )
        self.bob = get_user_model().objects.create_user(
            username="socket-bob", password="B-test-password-123!"
        )
        self.conversation = Conversation.objects.create()
        self.conversation.participants.set([self.alice, self.bob])
        self.alice_token = str(RefreshToken.for_user(self.alice).access_token)
        self.bob_token = str(RefreshToken.for_user(self.bob).access_token)

    async def test_authenticated_websocket_message_delivers_and_deduplicates(self):
        path = f"/ws/chat/{self.conversation.id}/"
        alice = WebsocketCommunicator(
            application, path, subprotocols=["jwt", self.alice_token]
        )
        bob = WebsocketCommunicator(
            application, path, subprotocols=["jwt", self.bob_token]
        )
        alice_connected, alice_protocol = await alice.connect()
        bob_connected, bob_protocol = await bob.connect()
        self.assertTrue(alice_connected)
        self.assertTrue(bob_connected)
        self.assertEqual(alice_protocol, "jwt")
        self.assertEqual(bob_protocol, "jwt")

        await alice.send_json_to({
            "type": "message", "message": "socket hello", "client_id": "socket-1"
        })
        alice_event = await alice.receive_json_from()
        bob_event = await bob.receive_json_from()
        self.assertEqual(alice_event["message"]["content"], "socket hello")
        self.assertEqual(bob_event["message"]["content"], "socket hello")

        await alice.send_json_to({
            "type": "message", "message": "socket hello", "client_id": "socket-1"
        })
        retry_event = await alice.receive_json_from()
        self.assertEqual(retry_event["message"]["id"], alice_event["message"]["id"])
        message_count = await database_sync_to_async(
            Message.objects.filter(client_id="socket-1").count
        )()
        self.assertEqual(message_count, 1)

        await alice.disconnect()
        await bob.disconnect()

    async def test_websocket_without_token_is_rejected(self):
        communicator = WebsocketCommunicator(
            application, f"/ws/chat/{self.conversation.id}/"
        )
        connected, _ = await communicator.connect()
        self.assertFalse(connected)

    @patch("users.call_consumers.notify_user")
    async def test_call_signals_reach_only_conversation_participants(self, notify):
        outsider = await database_sync_to_async(get_user_model().objects.create_user)(
            username="socket-outsider", password="C-test-password-123!"
        )
        outsider_token = str(await database_sync_to_async(
            lambda: str(RefreshToken.for_user(outsider).access_token)
        )())
        alice_socket = WebsocketCommunicator(
            application, "/ws/call/", subprotocols=["jwt", self.alice_token]
        )
        bob_socket = WebsocketCommunicator(
            application, "/ws/call/", subprotocols=["jwt", self.bob_token]
        )
        outsider_socket = WebsocketCommunicator(
            application, "/ws/call/", subprotocols=["jwt", outsider_token]
        )
        self.assertTrue((await alice_socket.connect())[0])
        self.assertTrue((await bob_socket.connect())[0])
        self.assertTrue((await outsider_socket.connect())[0])

        offer = {
            "type": "call_offer",
            "conversation_id": self.conversation.id,
            "description": {"type": "offer", "sdp": "v=0 test offer"},
        }
        await alice_socket.send_json_to({**offer, "to_user_id": outsider.id})
        self.assertTrue(await outsider_socket.receive_nothing(timeout=0.05))

        await alice_socket.send_json_to({
            **offer, "to_user_id": self.bob.id, "call_id": "call-test-1"
        })
        received = await bob_socket.receive_json_from()
        self.assertEqual(received["type"], "call_offer")
        self.assertEqual(received["call_id"], "call-test-1")
        self.assertEqual(received["from_user_id"], self.alice.id)
        notify.assert_called_once()

        await alice_socket.disconnect()
        await bob_socket.disconnect()
        await outsider_socket.disconnect()

    async def test_ringing_offer_is_replayed_when_callee_reconnects_and_cleared_on_answer(self):
        alice_socket = WebsocketCommunicator(
            application, "/ws/call/", subprotocols=["jwt", self.alice_token]
        )
        self.assertTrue((await alice_socket.connect())[0])
        offer = {
            "type": "call_offer",
            "call_id": "call-reconnect-1",
            "conversation_id": self.conversation.id,
            "to_user_id": self.bob.id,
            "description": {"type": "offer", "sdp": "v=0 persisted offer"},
        }
        await alice_socket.send_json_to(offer)
        candidate = {"candidate": "candidate:1 1 UDP 2122260223 192.0.2.1 5000 typ host", "sdpMid": "0", "sdpMLineIndex": 0}
        await alice_socket.send_json_to({
            "type": "ice_candidate", "call_id": "call-reconnect-1",
            "conversation_id": self.conversation.id, "to_user_id": self.bob.id,
            "candidate": candidate,
        })
        await alice_socket.receive_nothing(timeout=0.05)

        bob_socket = WebsocketCommunicator(
            application, "/ws/call/", subprotocols=["jwt", self.bob_token]
        )
        self.assertTrue((await bob_socket.connect())[0])
        replayed = await bob_socket.receive_json_from()
        self.assertEqual(replayed["call_id"], "call-reconnect-1")
        self.assertEqual(replayed["description"]["sdp"], "v=0 persisted offer")
        self.assertEqual(replayed["candidates"], [candidate])

        await bob_socket.send_json_to({
            "type": "call_answer",
            "call_id": "call-reconnect-1",
            "conversation_id": self.conversation.id,
            "to_user_id": self.alice.id,
            "description": {"type": "answer", "sdp": "v=0 answer"},
        })
        await alice_socket.receive_json_from()
        status, stored_offer = await database_sync_to_async(
            lambda: (
                CallSession.objects.get(call_id="call-reconnect-1").status,
                CallSession.objects.get(call_id="call-reconnect-1").offer_sdp,
            )
        )()
        self.assertEqual(status, "accepted")
        self.assertEqual(stored_offer, "")

        await alice_socket.disconnect()
        await bob_socket.disconnect()
