import json
import logging
import time

from django.utils import timezone
from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from redis.exceptions import RedisError

from .delivery import Rejected, persist_text
from .models import Conversation, Message
from .push import fanout
from .serializers import MessageSerializer
from .session_auth import SessionSocket

logger = logging.getLogger(__name__)


class ChatConsumer(SessionSocket, AsyncWebsocketConsumer):

    # =========================================================
    # CONNECT
    # =========================================================

    async def connect(self):
        if not await self.subscribe_session():
            return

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

        if "dms" in self.scope.get("subprotocols", []):
            await self.accept(subprotocol="dms")
        else:
            await self.accept()

        self.last_presence = 0
    # =========================================================
    # DISCONNECT
    # =========================================================

    async def disconnect(self, close_code):
        await self.leave_groups(close_code, getattr(self, "room_group_name", None))
    # =========================================================
    # RECEIVE
    # =========================================================

    async def receive(self, text_data):

        try:
            data = json.loads(text_data)

        except (json.JSONDecodeError, TypeError, RecursionError):
            return

        if not isinstance(data, dict):
            return

        message_type = data.get("type")

        # =====================================================
        # PRESENCE
        # =====================================================

        if message_type in ("ping", "presence"):
            if message_type == "ping":
                await self.send(text_data='{"type":"pong"}')
            if time.monotonic() - self.last_presence > 25:
                self.last_presence = time.monotonic()
                await self.update_last_seen()
            return
        if message_type not in (None, "message"):
            return

        message_text = data.get("message", "")

        if not isinstance(message_text, str):
            return

        message_text = message_text.strip()

        if not message_text or len(message_text) > 10000:
            return

        client_id = data.get("client_id")

        if client_id is not None:

            client_id = str(client_id).strip()

            if not client_id:
                client_id = None
            elif len(client_id) > 100:
                return

        reply_to_id = data.get("reply_to")
        if reply_to_id is not None:
            try:
                reply_to_id = int(reply_to_id)
                if not 0 < reply_to_id < 2**63:
                    return
            except (TypeError, ValueError, OverflowError):
                return

        try:
            message, created, payload = await self.create_message(message_text, client_id, reply_to_id)
        except Rejected as exc:
            if data.get("ack") is True:
                await self.send(text_data=json.dumps({"event": "message_rejected",
                    "status": exc.status, "client_id": client_id}))
            return

        # The database commit is the acknowledgement. Redis delivery and
        # notifications are independent and must not hold up this response.
        await self.send(text_data=json.dumps({"event": "message_ack", "message": payload}))
        if not created:
            return
        try:
            await self.channel_layer.group_send(self.room_group_name, {
                "type": "chat_message", "message": payload, "except_channel": self.channel_name,
            })
        except (RedisError, OSError):
            logger.warning("Chat broadcast unavailable after commit")
        await database_sync_to_async(fanout)(message, True)

    @database_sync_to_async
    def visible(self, pk):
        return Message.objects.filter(pk=pk, conversation_id=self.conversation_id,
            conversation__participants=self.user, conversation__participants__is_active=True
        ).exclude(hidden_for_users__user=self.user).exists()

    async def chat_message(self, event):
        if event.get("except_channel") == self.channel_name:
            return
        if not await self.visible(event["message"]["id"]):
            return

        await self.send(
            text_data=json.dumps(
                {
                    "message": event["message"],
                }
            )
        )

    @database_sync_to_async
    def visible_receipts(self, ids):
        return list(Message.objects.filter(pk__in=ids, conversation_id=self.conversation_id,
            conversation__participants=self.user, conversation__participants__is_active=True
        ).exclude(hidden_for_users__user=self.user).values_list("pk", flat=True))

    async def chat_event(self, event):
        payload = {
            "event": event.get("event"),
        }
        if event["event"] == "message_hidden":
            if event["user_id"] != self.user.pk:
                return
            payload["message_id"] = event["message_id"]
        if "message" in event:
            if not await self.visible(event["message"]["id"]):
                return
            payload["message"] = event["message"]
        if "message_ids" in event:
            ids = await self.visible_receipts(event["message_ids"])
            if not ids:
                return
            payload["message_ids"] = ids
            payload["at"] = event.get("at")
            payload["reader_id"] = event.get("reader_id")
        await self.send(text_data=json.dumps(payload))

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
    def create_message(self, content, client_id=None, reply_to_id=None):
        message, created = persist_text(self.user, self.conversation_id, content, client_id, reply_to_id)
        return message, created, dict(MessageSerializer(message, context={"fresh": created}).data)
