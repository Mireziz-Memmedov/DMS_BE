import json

from django.utils import timezone
from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer

from .models import Conversation, Message, MessageReceipt
from .views import _create_message_record


class ChatConsumer(AsyncWebsocketConsumer):

    # =========================================================
    # CONNECT
    # =========================================================

    async def connect(self):

        self.user = self.scope["user"]
        self.conversation_id = self.scope["url_route"]["kwargs"]["conversation_id"]

        if not self.user.is_authenticated:
            await self.close()
            return

        if not await self.is_conversation_participant():
            await self.close()
            return

        self.room_group_name = f"chat_{self.conversation_id}"

        await self.channel_layer.group_add(
            self.room_group_name,
            self.channel_name,
        )

        await self.accept(subprotocol="jwt")

        await self.update_last_seen()

    # =========================================================
    # DISCONNECT
    # =========================================================

    async def disconnect(self, close_code):

        if hasattr(self, "room_group_name"):

            await self.channel_layer.group_discard(
                self.room_group_name,
                self.channel_name,
            )

    # =========================================================
    # RECEIVE
    # =========================================================

    async def receive(self, text_data):

        try:
            data = json.loads(text_data)

        except (json.JSONDecodeError, TypeError):
            return

        if not isinstance(data, dict):
            return

        message_type = data.get("type")

        # =====================================================
        # PRESENCE
        # =====================================================

        if message_type == "presence":

            await self.update_last_seen()

            return

        if message_type == "typing":
            await self.channel_layer.group_send(
                self.room_group_name,
                {
                    "type": "typing_status",
                    "user_id": self.user.id,
                    "is_typing": bool(data.get("is_typing")),
                },
            )
            return

        # =====================================================
        # CHAT MESSAGE
        # =====================================================

        if message_type not in (None, "message"):
            return

        message_text = data.get("message", "")

        if not isinstance(message_text, str):
            return

        message_text = message_text.strip()

        if not message_text:
            return

        client_id = data.get("client_id")

        if client_id is not None:
            if not isinstance(client_id, str):
                return
            client_id = client_id.strip()
            if not client_id or len(client_id) > 100:
                return

        message, created, matches = await self.create_message(
            message_text,
            client_id,
        )

        if message is None or not matches:
            return

        await self.update_last_seen()

        event = {"type": "chat_message", "message": message}
        if created:
            await self.channel_layer.group_send(self.room_group_name, event)
        else:
            await self.send(text_data=json.dumps({"message": message}))

    # =========================================================
    # CHAT MESSAGE EVENT
    # =========================================================

    async def chat_message(self, event):

        message = event["message"]
        sender = message.get("sender") or {}
        changed = False
        if sender.get("id") != self.user.id:
            changed = await self.mark_delivered(message.get("id"))

        await self.send(
            text_data=json.dumps(
                {
                    "message": event["message"],
                }
            )
        )
        if changed:
            await self.channel_layer.group_send(
                self.room_group_name,
                {
                    "type": "message_status",
                    "message_id": message.get("id"),
                    "status": "delivered",
                    "user_id": self.user.id,
                },
            )

    async def message_status(self, event):
        await self.send(
            text_data=json.dumps(
                {
                    "type": "message_status",
                    "message_id": event["message_id"],
                    "status": event["status"],
                    "user_id": event["user_id"],
                }
            )
        )

    async def typing_status(self, event):
        if event["user_id"] != self.user.id:
            await self.send(
                text_data=json.dumps(
                    {
                        "type": "typing",
                        "user_id": event["user_id"],
                        "is_typing": event["is_typing"],
                    }
                )
            )

    async def message_reactions(self, event):
        await self.send(
            text_data=json.dumps(
                {
                    "type": "message_reactions",
                    "message_id": event["message_id"],
                    "reactions": event["reactions"],
                }
            )
        )

    async def message_hidden(self, event):
        if event["user_id"] == self.user.id:
            await self.send(
                text_data=json.dumps(
                    {"type": "message_hidden", "message_id": event["message_id"]}
                )
            )

    async def message_deleted(self, event):
        await self.send(
            text_data=json.dumps(
                {"type": "message_deleted", "message": event["message"]}
            )
        )

    # =========================================================
    # UPDATE LAST SEEN
    # =========================================================

    @database_sync_to_async
    def update_last_seen(self):

        user = self.scope["user"]

        if user.is_authenticated:

            user.last_seen = timezone.now()

            user.save(update_fields=["last_seen"])

    # =========================================================
    # CONVERSATION PERMISSION
    # =========================================================

    @database_sync_to_async
    def is_conversation_participant(self):

        return Conversation.objects.filter(
            id=self.conversation_id,
            participants=self.user,
        ).exists()

    # =========================================================
    # CREATE MESSAGE
    # =========================================================

    @database_sync_to_async
    def create_message(self, content, client_id=None):

        conversation = Conversation.objects.get(id=self.conversation_id)

        user = self.scope["user"]

        message, created, matches = _create_message_record(
            conversation,
            user,
            content,
            client_id=client_id,
        )
        if not message:
            return None, created, matches
        return self.serialize_message(message), created, matches

    @database_sync_to_async
    def mark_delivered(self, message_id):
        if not message_id:
            return False
        message = Message.objects.filter(
            pk=message_id,
            conversation_id=self.conversation_id,
            conversation__participants=self.user,
        ).exclude(sender=self.user).first()
        if not message:
            return False
        receipt, _ = MessageReceipt.objects.get_or_create(
            message=message,
            user=self.user,
        )
        if receipt.delivered_at:
            return False
        receipt.delivered_at = timezone.now()
        receipt.save(update_fields=["delivered_at"])
        return True

    # =========================================================
    # SERIALIZE MESSAGE
    # =========================================================

    def serialize_message(self, message):

        sender = message.sender

        return {
            "id": message.id,
            "client_id": message.client_id,
            "content": message.content,
            "sender": {
                "id": sender.id,
                "username": sender.username,
                "first_name": sender.first_name,
                "last_name": sender.last_name,
                "position": sender.position,
                "last_seen": (
                    sender.last_seen.isoformat() if sender.last_seen else None
                ),
            },
            "message_type": message.message_type,
            "call_duration": message.call_duration,
            "created_at": message.created_at.isoformat(),
            "deleted_for_everyone": message.deleted_for_everyone,
            "delivery_status": "sent",
            "reactions": [],
        }
