from django.contrib.auth import get_user_model
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from asgiref.sync import async_to_sync
from channels.testing import WebsocketCommunicator
from rest_framework_simplejwt.tokens import AccessToken
from rest_framework.test import APITestCase
from unittest.mock import patch

from dms.asgi import application
from .models import Conversation, Message, HiddenMessage, ConversationState, MessageReaction


User = get_user_model()


class APIAuthorizationTests(APITestCase):
    def setUp(self):
        self.alice = User.objects.create_user(
            username="alice"
        )
        self.bob = User.objects.create_user(
            username="bob"
        )
        self.outsider = User.objects.create_user(
            username="outsider"
        )
        self.conversation = Conversation.objects.create()
        self.conversation.participants.add(self.alice, self.bob)

    def test_registration_endpoint_is_not_public(self):
        response = self.client.post("/api/register/", {}, format="json")
        self.assertEqual(response.status_code, 404)

    def test_protected_employee_list_requires_authentication(self):
        response = self.client.get(reverse("employees"))
        self.assertEqual(response.status_code, 401)

    def test_non_participant_cannot_read_conversation_messages(self):
        Message.objects.create(
            conversation=self.conversation,
            sender=self.alice,
            content="private test message",
        )
        self.client.force_authenticate(self.outsider)

        response = self.client.get(reverse("messages", args=[self.conversation.id]))

        self.assertEqual(response.status_code, 404)

    def test_non_participant_cannot_create_message(self):
        self.client.force_authenticate(self.outsider)

        response = self.client.post(
            reverse("create_message", args=[self.conversation.id]),
            {"content": "unauthorized", "client_id": "outsider-attempt"},
            format="json",
        )

        self.assertEqual(response.status_code, 404)
        self.assertFalse(Message.objects.filter(content="unauthorized").exists())

    def test_idempotent_retry_returns_own_existing_message(self):
        self.client.force_authenticate(self.alice)
        url = reverse("create_message", args=[self.conversation.id])
        payload = {"content": "retry-safe", "client_id": "alice-message-1"}

        first = self.client.post(url, payload, format="json")
        retry = self.client.post(url, payload, format="json")

        self.assertEqual(first.status_code, 201)
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(first.data["id"], retry.data["id"])
        self.assertEqual(Message.objects.filter(client_id="alice-message-1").count(), 1)

    def test_client_id_collision_does_not_expose_another_users_message(self):
        private_message = Message.objects.create(
            conversation=self.conversation,
            sender=self.alice,
            content="private collision payload",
            client_id="shared-client-id",
        )
        self.client.force_authenticate(self.bob)

        response = self.client.post(
            reverse("create_message", args=[self.conversation.id]),
            {"content": "bob retry", "client_id": "shared-client-id"},
            format="json",
        )

        self.assertEqual(response.status_code, 409)
        self.assertNotIn("private collision payload", str(response.data))
        self.assertEqual(
            Message.objects.get(id=private_message.id).content,
            "private collision payload",
        )

    def test_message_content_type_and_length_are_validated(self):
        self.client.force_authenticate(self.alice)
        url = reverse("create_message", args=[self.conversation.id])
        wrong_type = self.client.post(url, {"content": ["bad"]}, format="json")
        too_long = self.client.post(url, {"content": "x" * 10001}, format="json")
        self.assertEqual(wrong_type.status_code, 400)
        self.assertEqual(too_long.status_code, 400)

    def test_reply_and_edit_are_scoped_to_sender_and_conversation(self):
        original = Message.objects.create(
            conversation=self.conversation, sender=self.bob, content="original"
        )
        self.client.force_authenticate(self.alice)
        response = self.client.post(
            reverse("create_message", args=[self.conversation.id]),
            {"content": "reply", "reply_to": original.id},
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["reply_to"], original.id)

        forbidden = self.client.post(
            reverse("edit_message", args=[original.id]),
            {"content": "tampered"},
            format="json",
        )
        self.assertEqual(forbidden.status_code, 403)
        self.assertEqual(original.content, "original")

    def test_edit_own_message_updates_content_and_timestamp(self):
        message = Message.objects.create(
            conversation=self.conversation, sender=self.alice, content="before"
        )
        self.client.force_authenticate(self.alice)
        response = self.client.post(
            reverse("edit_message", args=[message.id]),
            {"content": "after"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        message.refresh_from_db()
        self.assertEqual(message.content, "after")
        self.assertIsNotNone(message.edited_at)

    def test_delete_for_me_does_not_hide_message_for_other_member(self):
        message = Message.objects.create(
            conversation=self.conversation, sender=self.alice, content="private view"
        )
        self.client.force_authenticate(self.bob)
        response = self.client.post(
            reverse("delete_message", args=[message.id]),
            {"scope": "me"},
            format="json",
        )
        self.assertEqual(response.status_code, 204)
        self.assertTrue(HiddenMessage.objects.filter(message=message, user=self.bob).exists())
        self.assertTrue(
            Message.objects.filter(
                conversation=self.conversation, content="private view"
            ).exists()
        )

    def test_delete_for_everyone_requires_sender_and_keeps_tombstone(self):
        message = Message.objects.create(
            conversation=self.conversation, sender=self.alice, content="remove me"
        )
        self.client.force_authenticate(self.bob)
        forbidden = self.client.post(
            reverse("delete_message", args=[message.id]),
            {"scope": "everyone"},
            format="json",
        )
        self.assertEqual(forbidden.status_code, 403)
        self.client.force_authenticate(self.alice)
        allowed = self.client.post(
            reverse("delete_message", args=[message.id]),
            {"scope": "everyone"},
            format="json",
        )
        self.assertEqual(allowed.status_code, 200)
        message.refresh_from_db()
        self.assertTrue(message.deleted_for_everyone)
        self.assertEqual(message.content, "")

    def test_reaction_is_idempotent_and_can_be_removed(self):
        message = Message.objects.create(
            conversation=self.conversation, sender=self.alice, content="react"
        )
        self.client.force_authenticate(self.bob)
        url = reverse("react_to_message", args=[message.id])
        for _ in range(2):
            response = self.client.post(
                url, {"emoji": "👍", "active": True}, format="json"
            )
            self.assertEqual(response.status_code, 200)
        self.assertEqual(MessageReaction.objects.filter(message=message).count(), 1)
        removed = self.client.post(
            url, {"emoji": "👍", "active": False}, format="json"
        )
        self.assertEqual(removed.status_code, 200)
        self.assertFalse(MessageReaction.objects.filter(message=message).exists())

    def test_read_and_conversation_hide_are_user_scoped(self):
        incoming = Message.objects.create(
            conversation=self.conversation, sender=self.bob, content="unread"
        )
        outgoing = Message.objects.create(
            conversation=self.conversation, sender=self.alice, content="mine"
        )
        self.client.force_authenticate(self.alice)
        read = self.client.post(
            reverse("mark_messages_read", args=[self.conversation.id]), {}, format="json"
        )
        self.assertEqual(read.status_code, 200)
        self.assertEqual(read.data["message_ids"], [incoming.id])
        outgoing.refresh_from_db()
        self.assertFalse(outgoing.is_read)
        hidden = self.client.post(
            reverse("hide_conversation", args=[self.conversation.id]), {}, format="json"
        )
        self.assertEqual(hidden.status_code, 204)
        self.assertTrue(ConversationState.objects.filter(
            conversation=self.conversation, user=self.alice
        ).exists())

    @patch("users.views._publish_message")
    def test_rest_created_message_is_published(self, publish):
        self.client.force_authenticate(self.alice)
        response = self.client.post(
            reverse("create_message", args=[self.conversation.id]),
            {"content": "REST broadcast", "client_id": "rest-broadcast-1"},
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        publish.assert_called_once()
        self.assertEqual(publish.call_args.args[1], "message_created")

    def test_forward_requires_membership_in_destination(self):
        source = Message.objects.create(
            conversation=self.conversation, sender=self.alice, content="forwardable"
        )
        other_conversation = Conversation.objects.create()
        other_conversation.participants.add(self.bob, self.outsider)
        self.client.force_authenticate(self.alice)
        denied = self.client.post(
            reverse("forward_message", args=[source.id]),
            {"conversation_id": other_conversation.id},
            format="json",
        )
        self.assertEqual(denied.status_code, 404)


    def test_login_refresh_and_revocation(self):
        self.alice.set_password("local-qa-password")
        self.alice.save()
        pair = self.client.post("/api/login/",{"username":"alice","password":"local-qa-password"},format="json")
        self.assertEqual(pair.status_code,200)
        data = {"refresh":pair.data["refresh"]}
        self.assertEqual(self.client.post("/api/token/refresh/", data, format="json").status_code,200)
        self.assertEqual(self.client.post("/api/logout/",data,format="json").status_code,200)
        self.assertEqual(self.client.post("/api/token/refresh/",data,format="json").status_code,401)

    def test_receipts_and_hidden_preview(self):
        from .models import DeviceReceipt, MessageReceipt
        message = Message.objects.create(conversation=self.conversation,sender=self.bob,content="only once")
        self.client.force_authenticate(self.alice)
        for device in ("desktop","mobile"):
            self.client.post(reverse("mark_messages_read",args=[self.conversation.pk]),
                {"ids":[message.pk],"device_id":device,"read":device=="desktop"},format="json")
        self.assertEqual(DeviceReceipt.objects.count(),2)
        self.assertIsNotNone(MessageReceipt.objects.get().read_at)
        self.client.post(reverse("delete_message",args=[message.pk]),{"scope":"me"},format="json")
        self.assertIsNone(self.client.get("/api/conversations/").data[0]["last_message"])
        self.assertEqual(self.client.post(reverse("forward_message",args=[message.pk]),{"conversation_id":self.conversation.pk},format="json").status_code,404)

    def test_invalid_cursor_and_conversation_pair(self):
        self.client.force_authenticate(self.alice)
        self.assertEqual(self.client.get(reverse("messages",args=[self.conversation.pk])+"?before=abc").status_code,400)
        for _ in range(2):
            result = self.client.post("/api/conversations/create/",{"participants":[self.bob.pk]},format="json")
            self.assertEqual(result.data["id"],self.conversation.id)
        self.assertEqual(Conversation.objects.count(),1)


class WebSocketAuthorizationTests(TransactionTestCase):
    def setUp(self):
        self.alice = User.objects.create_user(
            username="ws-alice"
        )
        self.bob = User.objects.create_user(
            username="ws-bob"
        )
        self.outsider = User.objects.create_user(
            username="ws-outsider"
        )
        self.conversation = Conversation.objects.create()
        self.conversation.participants.add(self.alice, self.bob)

    def connect_as(self, user, conversation_id=None):
        token = str(AccessToken.for_user(user))
        conversation_id = conversation_id or self.conversation.id
        communicator = WebsocketCommunicator(
            application,
            f"/ws/chat/{conversation_id}/", subprotocols=["dms", "dms-auth." + token],
            headers=[(b"origin", b"https://mireziz-memmedov.github.io")],
        )
        connected, _ = async_to_sync(communicator.connect)()
        return communicator, connected

    def test_missing_websocket_token_is_rejected(self):
        communicator = WebsocketCommunicator(
            application,
            f"/ws/chat/{self.conversation.id}/",
            headers=[(b"origin", b"https://mireziz-memmedov.github.io")],
        )

        connected, _ = async_to_sync(communicator.connect)()

        self.assertFalse(connected)

    def test_untrusted_websocket_origin_is_rejected(self):
        token = str(AccessToken.for_user(self.alice))
        communicator = WebsocketCommunicator(
            application,
            f"/ws/chat/{self.conversation.id}/", subprotocols=["dms", "dms-auth." + token],
            headers=[(b"origin", b"https://untrusted.example")],
        )
        connected, _ = async_to_sync(communicator.connect)()
        self.assertFalse(connected)

    def test_websocket_subprotocol_auth_works_for_trusted_origin(self):
        async def exercise_websocket():
            token = str(AccessToken.for_user(self.alice))
            communicator = WebsocketCommunicator(
                application,
                f"/ws/chat/{self.conversation.id}/",
                subprotocols=["dms", "dms-auth." + token],
                headers=[(b"origin", b"https://mireziz-memmedov.github.io")],
            )
            connected, selected_protocol = await communicator.connect()
            self.assertTrue(connected)
            self.assertEqual(selected_protocol, "dms")
            await communicator.disconnect()

        async_to_sync(exercise_websocket)()

    def test_non_participant_websocket_is_rejected(self):
        communicator, connected = self.connect_as(self.outsider)

        self.assertFalse(connected)

    def test_participant_can_send_persisted_websocket_message(self):
        async def exercise_websocket():
            token = str(AccessToken.for_user(self.alice))
            communicator = WebsocketCommunicator(
                application,
                f"/ws/chat/{self.conversation.id}/", subprotocols=["dms", "dms-auth." + token],
                headers=[(b"origin", b"https://mireziz-memmedov.github.io")],
            )
            connected, _ = await communicator.connect()
            self.assertTrue(connected)
            await communicator.send_json_to(
                {"type": "message", "message": "websocket test", "client_id": "ws-1"}
            )
            event = await communicator.receive_json_from()
            self.assertEqual(event["message"]["content"], "websocket test")
            await communicator.disconnect()

        async_to_sync(exercise_websocket)()
        self.assertTrue(
            Message.objects.filter(
                conversation=self.conversation,
                sender=self.alice,
                client_id="ws-1",
            ).exists()
        )

    def test_websocket_global_client_id_collision_is_ignored(self):
        Message.objects.create(
            conversation=self.conversation,
            sender=self.alice,
            content="private collision payload",
            client_id="shared-ws-id",
        )

        async def exercise_websocket():
            token = str(AccessToken.for_user(self.bob))
            communicator = WebsocketCommunicator(
                application,
                f"/ws/chat/{self.conversation.id}/", subprotocols=["dms", "dms-auth." + token],
                headers=[(b"origin", b"https://mireziz-memmedov.github.io")],
            )
            connected, _ = await communicator.connect()
            self.assertTrue(connected)
            await communicator.send_json_to(
                {"type": "message", "message": "collision attempt", "client_id": "shared-ws-id"}
            )
            self.assertTrue(await communicator.receive_nothing(timeout=0.1))
            await communicator.disconnect()

        async_to_sync(exercise_websocket)()
        self.assertFalse(Message.objects.filter(content="collision attempt").exists())
