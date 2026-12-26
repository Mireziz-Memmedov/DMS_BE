import json
import uuid
from datetime import timedelta

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from django.utils import timezone

from .models import CallSession, Conversation, User
from .push import notify_user


class CallConsumer(AsyncWebsocketConsumer):

    # =========================================================
    # CONNECT
    # =========================================================

    async def connect(self):

        self.user = self.scope["user"]

        if not self.user.is_authenticated:
            await self.close()
            return

        self.user_group_name = f"user_{self.user.id}"

        await self.channel_layer.group_add(
            self.user_group_name,
            self.channel_name,
        )

        await self.accept(subprotocol="jwt")
        await self.send_pending_calls()

    # =========================================================
    # DISCONNECT
    # =========================================================

    async def disconnect(self, close_code):

        if hasattr(self, "user_group_name"):

            await self.channel_layer.group_discard(
                self.user_group_name,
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

        call_types = {
            "call_offer",
            "call_answer",
            "ice_candidate",
            "call_reject",
            "call_end",
            "call_busy",
            "ice_restart_offer",
            "ice_restart_answer",
        }

        if message_type not in call_types:
            return

        await self.handle_call_signal(
            message_type,
            data,
        )

    # =========================================================
    # HANDLE CALL SIGNAL
    # =========================================================

    async def handle_call_signal(self, message_type, data):

        target_user_id = data.get("to_user_id")
        conversation_id = data.get("conversation_id")

        if target_user_id is None or conversation_id is None:
            return

        try:
            target_user_id = int(target_user_id)
            conversation_id = int(conversation_id)

        except (TypeError, ValueError):
            return

        if target_user_id == self.user.id:
            return

        # Hər iki istifadəçinin söhbət iştirakçısı olduğunu yoxla.
        if not await self.can_call_user(
            conversation_id,
            target_user_id,
        ):
            return

        signal = {
            "type": message_type,
            "from_user_id": self.user.id,
            "to_user_id": target_user_id,
            "conversation_id": conversation_id,
        }
        call_id = data.get("call_id")
        if isinstance(call_id, str) and 0 < len(call_id) <= 128:
            signal["call_id"] = call_id
        elif message_type == "call_offer":
            signal["call_id"] = str(uuid.uuid4())

        # =====================================================
        # OFFER / ANSWER
        # =====================================================

        if message_type in (
            "call_offer",
            "call_answer",
            "ice_restart_offer",
            "ice_restart_answer",
        ):

            description = data.get("description")

            if not isinstance(description, dict):
                return

            expected_type = "offer" if message_type in ("call_offer", "ice_restart_offer") else "answer"

            if description.get("type") != expected_type:
                return

            sdp = description.get("sdp")

            if not isinstance(sdp, str) or not sdp.strip() or len(sdp) > 200_000:
                return

            signal["description"] = {
                "type": expected_type,
                "sdp": sdp,
            }

        # =====================================================
        # ICE CANDIDATE
        # =====================================================

        elif message_type == "ice_candidate":

            candidate = data.get("candidate")

            if not isinstance(candidate, dict):
                return

            if not isinstance(candidate.get("candidate"), str):
                return

            if len(candidate["candidate"]) > 4096:
                return

            signal["candidate"] = candidate

        # =====================================================
        # REJECT / END / BUSY
        # =====================================================

        elif message_type in (
            "call_reject",
            "call_end",
            "call_busy",
        ):
            pass

        # =====================================================
        # SEND TO TARGET USER
        # =====================================================

        if message_type == "call_offer":
            saved = await self.save_call_offer(signal)
            if not saved:
                return
            await self.notify_incoming_call(
                target_user_id,
                conversation_id,
                signal.get("call_id") or f"{conversation_id}-{self.user.id}",
            )
        elif message_type in ("call_answer", "call_reject", "call_end", "call_busy"):
            await self.update_call_session(message_type, signal.get("call_id"), target_user_id)
        elif message_type == "ice_candidate":
            await self.save_call_candidate(signal.get("call_id"), target_user_id, signal["candidate"])

        await self.channel_layer.group_send(
            f"user_{target_user_id}",
            {
                "type": "call_signal",
                "signal": signal,
            },
        )

    # =========================================================
    # CALL SIGNAL EVENT
    # =========================================================

    async def call_signal(self, event):

        signal = event["signal"]

        if signal["to_user_id"] != self.user.id:
            return

        await self.send(text_data=json.dumps(signal))

    async def send_pending_calls(self):
        for signal in await self.get_pending_call_offers():
            await self.send(text_data=json.dumps(signal))

    # =========================================================
    # CHECK CONVERSATION PERMISSION
    # =========================================================

    @database_sync_to_async
    def can_call_user(self, conversation_id, target_user_id):

        return (
            Conversation.objects.filter(
                id=conversation_id,
                participants=self.user,
            )
            .filter(
                participants__id=target_user_id,
            )
            .exists()
        )

    @database_sync_to_async
    def notify_incoming_call(self, target_user_id, conversation_id, call_id):
        caller = User.objects.filter(pk=self.user.pk).first()
        display_name = (
            caller.get_full_name() or caller.username
            if caller
            else "DMS istifadəçisi"
        )
        return notify_user(
            target_user_id,
            f"{display_name} zəng edir",
            "DMS-də sizə səsli zəng gəlir",
            f"dms-call-{call_id}-{target_user_id}",
            conversation_id,
            "call",
            {"call_id": call_id, "from_user_id": self.user.id},
        )

    @database_sync_to_async
    def save_call_offer(self, signal):
        conversation = Conversation.objects.filter(
            pk=signal["conversation_id"], participants=self.user
        ).first()
        if not conversation or not conversation.participants.filter(pk=signal["to_user_id"]).exists():
            return False
        call, created = CallSession.objects.get_or_create(
            call_id=signal["call_id"],
            defaults={
                "conversation": conversation,
                "caller": self.user,
                "callee_id": signal["to_user_id"],
                "offer_sdp": signal["description"]["sdp"],
                "expires_at": timezone.now() + timedelta(seconds=60),
            },
        )
        if created:
            return True
        if (
            call.caller_id != self.user.id
            or call.callee_id != signal["to_user_id"]
            or call.conversation_id != conversation.id
        ):
            return False
        if call.status != "ringing" or call.expires_at <= timezone.now():
            return False
        call.offer_sdp = signal["description"]["sdp"]
        call.expires_at = timezone.now() + timedelta(seconds=60)
        call.save(update_fields=["offer_sdp", "expires_at", "updated_at"])
        return True

    @database_sync_to_async
    def update_call_session(self, message_type, call_id, target_user_id):
        if not call_id:
            return
        call = CallSession.objects.filter(call_id=call_id).first()
        if not call or {call.caller_id, call.callee_id} != {self.user.id, target_user_id}:
            return
        if message_type == "call_answer" and self.user.id == call.callee_id:
            call.status = "accepted"
            call.offer_sdp = ""
            call.ice_candidates = []
        elif message_type in ("call_reject", "call_busy") and self.user.id == call.callee_id:
            call.status = "rejected"
            call.offer_sdp = ""
            call.ice_candidates = []
        elif message_type == "call_end":
            call.status = "ended"
            call.offer_sdp = ""
            call.ice_candidates = []
        else:
            return
        call.save(update_fields=["status", "offer_sdp", "ice_candidates", "updated_at"])

    @database_sync_to_async
    def save_call_candidate(self, call_id, target_user_id, candidate):
        if not call_id:
            return
        call = CallSession.objects.filter(
            call_id=call_id, caller=self.user, callee_id=target_user_id,
            status="ringing", expires_at__gt=timezone.now(),
        ).first()
        if not call:
            return
        candidates = call.ice_candidates or []
        if len(candidates) >= 64:
            return
        candidates.append(candidate)
        call.ice_candidates = candidates
        call.save(update_fields=["ice_candidates", "updated_at"])

    @database_sync_to_async
    def get_pending_call_offers(self):
        now = timezone.now()
        CallSession.objects.filter(status="ringing", expires_at__lte=now).update(
            status="expired", offer_sdp="", ice_candidates=[]
        )
        CallSession.objects.filter(updated_at__lt=now - timedelta(days=1)).delete()
        calls = CallSession.objects.filter(
            callee=self.user,
            status="ringing",
            expires_at__gt=now,
        ).select_related("caller").order_by("created_at")
        return [
            {
                "type": "call_offer",
                "call_id": call.call_id,
                "conversation_id": call.conversation_id,
                "from_user_id": call.caller_id,
                "to_user_id": self.user.id,
                "description": {"type": "offer", "sdp": call.offer_sdp},
                "candidates": call.ice_candidates,
            }
            for call in calls
        ]
