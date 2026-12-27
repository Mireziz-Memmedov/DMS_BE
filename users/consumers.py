from .session_auth import SessionSocket
import json

from django.utils import timezone
from django.db import IntegrityError, transaction
from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer

from .models import Conversation, Message, ConversationState
from .serializers import MessageSerializer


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

        await self.update_last_seen()

    # =========================================================
    # DISCONNECT
    # =========================================================

    async def disconnect(self, close_code):
        await self.unsubscribe_session()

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

        except (json.JSONDecodeError, TypeError, RecursionError):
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

        # =====================================================
        # CHAT MESSAGE
        # =====================================================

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

        self.is_new = False
        message = await self.create_message(
            message_text,
            client_id,
            reply_to_id,
        )

        if message is None:
            return

        if not self.is_new:
            await self.chat_message({"message":message})
            return
        await self.update_last_seen()

        await self.channel_layer.group_send(
            self.room_group_name,
            {
                "type": "chat_message",
                "message": message,
            },
        )

    # =========================================================
    # CHAT MESSAGE EVENT
    # =========================================================

    @database_sync_to_async
    def visible(self, pk):
        return Message.objects.filter(pk=pk, conversation_id=self.conversation_id,
            conversation__participants=self.user, conversation__participants__is_active=True
        ).exclude(hidden_for_users__user=self.user).exists()

    async def chat_message(self, event):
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

        conversation = Conversation.objects.filter(id=self.conversation_id, participants=self.user, participants__is_active=True).first()
        if not conversation:
            return None

        user = self.scope["user"]

        # =====================================================
        # IDEMPOTENCY
        # =====================================================

        if client_id:

            existing_message = (
                Message.objects.select_related("sender")
                .filter(
                    conversation=conversation,
                    sender=user,
                    client_id=client_id,
                )
                .first()
            )

            if existing_message:

                return self.serialize_message(existing_message)

            if Message.objects.filter(client_id=client_id).exists():
                return None

        # =====================================================
        # CREATE MESSAGE
        # =====================================================

        reply_to = None
        if reply_to_id is not None:
            reply_to = Message.objects.filter(
                id=reply_to_id, conversation=conversation, deleted_for_everyone=False
            ).exclude(hidden_for_users__user=user).first()
            if not reply_to:
                return None

        try:
            with transaction.atomic():
                message = Message.objects.create(
                    conversation=conversation,
                    sender=user,
                    content=content,
                    client_id=client_id,
                    reply_to=reply_to,
                )
        except IntegrityError:
            if client_id:
                existing_message = Message.objects.filter(
                    conversation=conversation, sender=user, client_id=client_id
                ).first()
                if existing_message:
                    return self.serialize_message(existing_message)
            return None

        ConversationState.objects.filter(conversation=conversation,is_hidden=True).update(is_hidden=False)
        conversation.save()
        self.is_new = True
        from .push import fanout
        fanout(message,True)

        return self.serialize_message(message)

    # =========================================================
    # SERIALIZE MESSAGE
    # =========================================================

    def serialize_message(self, message):

        return dict(MessageSerializer(message).data)
