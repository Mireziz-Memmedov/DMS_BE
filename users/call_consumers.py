from .session_auth import SessionSocket
import asyncio
import json
import uuid
from datetime import timedelta

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from django.utils import timezone

from .models import CallSession, Conversation, User
from django.db import transaction
from django.db.models import Q
from .models import Message
from .push import enqueue


class CallConsumer(SessionSocket, AsyncWebsocketConsumer):

    # =========================================================
    # CONNECT
    # =========================================================

    async def connect(self):
        if not await self.subscribe_session():
            return

        self.user = self.scope["user"]

        if not self.user.is_authenticated:
            await self.close()
            return

        self.user_group_name = f"user_{self.user.id}"

        await self.channel_layer.group_add(
            self.user_group_name,
            self.channel_name,
        )

        await self.accept(subprotocol="dms" if "dms" in self.scope.get("subprotocols", []) else None)
        await self.send_pending_calls()

    # =========================================================
    # DISCONNECT
    # =========================================================

    async def disconnect(self, close_code):
        await self.leave_groups(close_code, getattr(self, "user_group_name", None))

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
        if message_type == "ping":
            await self.send(text_data='{"type":"pong"}')
            return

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

        if not isinstance(message_type, str) or message_type not in call_types:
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

        except (TypeError, ValueError, OverflowError):
            return

        if not (0 < target_user_id < 2**63 and 0 < conversation_id < 2**63) or target_user_id == self.user.id:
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
            status = await self.save_call_offer(signal)
            if status == "busy":
                await self.send(text_data=json.dumps({**signal, "type":"call_busy", "from_user_id":target_user_id, "to_user_id":self.user.id, "description":None}))
                return
            if status != "created":
                return
            signal["caller_name"] = self.user.get_full_name() or self.user.username
        else:
            result = await self.transition(signal)
            if not result:
                return
            if message_type in ("call_answer","call_reject","call_busy"):
                await self.channel_layer.group_send(self.user_group_name, {
                    "type":"call_signal","except_channel":self.channel_name,
                    "signal":{"type":"call_taken","call_id":signal["call_id"],"to_user_id":self.user.id}
                })
        await self.channel_layer.group_send(f"user_{target_user_id}", {"type":"call_signal","signal":signal})
        if message_type == "call_offer":
            self.schedule_expiry(signal["call_id"])
            await self.notify_incoming_call(target_user_id, conversation_id, signal["call_id"])

    async def inbox(self, event):
        await self.send(text_data=json.dumps({"type":"inbox","conversation_id":event["conversation_id"],
                                             "message_id":event.get("message_id")}))

    async def call_signal(self, event):

        signal = event["signal"]

        if event.get("except_channel") == self.channel_name or signal["to_user_id"] != self.user.id:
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
                participants=self.user, participants__is_active=True,
            )
            .filter(
                participants__id=target_user_id, participants__is_active=True,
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
        return enqueue(
            target_user_id,
            f"{display_name} zəng edir",
            "DMS-də sizə səsli zəng gəlir",
            f"dms-call-{call_id}-{target_user_id}",
            conversation_id,
            "call",
            {"call_id": call_id, "from_user_id": self.user.id},
        )

    @database_sync_to_async
    @transaction.atomic
    def save_call_offer(self, signal):
        pair = (self.user.id, signal["to_user_id"])
        list(User.objects.select_for_update().filter(id__in=pair).order_by("id"))
        now = timezone.now()
        if CallSession.objects.filter(Q(caller_id__in=pair) | Q(callee_id__in=pair),
            status__in=["accepted","ringing"], expires_at__gt=now).exclude(call_id=signal["call_id"]).exists():
            return "busy"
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
        return "created" if created else None

    @database_sync_to_async
    @transaction.atomic
    def transition(self, signal):
        now = timezone.now()
        call = CallSession.objects.select_for_update().filter(call_id=signal.get("call_id"),
            conversation_id=signal["conversation_id"], status__in=["ringing","accepted"], expires_at__gt=now).first()
        if not call or {call.caller_id,call.callee_id} != {self.user.id,signal["to_user_id"]}:
            return False
        kind = signal["type"]
        if kind == "ice_candidate":
            if call.status == "ringing" and call.caller_id == self.user.id and len(call.ice_candidates)<64:
                call.ice_candidates.append(signal["candidate"])
                call.save(update_fields=["ice_candidates"])
            return True
        if kind.startswith("ice_restart_"):
            return call.status=="accepted"
        result = True
        seconds = 0
        if kind == "call_end":
            if call.status == "ringing":
                if self.user.pk != call.caller_id:
                    return False
                result = "missed"
            else:
                result = "answered"
                seconds = max(1, int((now - call.updated_at).total_seconds()))
            call.status = "ended"
        elif call.callee_id == self.user.pk and call.status == "ringing":
            if kind == "call_answer":
                call.status = "accepted"
                call.expires_at = now + timedelta(hours=4)
            elif kind in ("call_reject","call_busy"):
                call.status = result = "rejected"
            else:
                return False
        else:
            return False
        call.offer_sdp = ""
        call.ice_candidates = []
        call.save()
        if result in ("missed", "rejected", "answered"):
            self.write_history(call, result, seconds)
        return result

    @staticmethod
    def write_history(call, result, seconds=0):
        from .views import _publish_message
        content = {"missed":"Buraxılmış zəng", "rejected":"Rədd edilmiş zəng",
                   "answered":"Səsli zəng"}[result]
        message = Message.objects.create(conversation=call.conversation, sender=call.caller,
            content=content, message_type="call", call_duration=seconds)
        call.conversation.save(update_fields=["updated_at"])
        _publish_message(message,"message_created")
        if result == "missed":
            transaction.on_commit(lambda: enqueue(call.callee_id,content,
                call.caller.get_full_name() or call.caller.username,
                f"missed-{call.pk}",call.conversation_id,"missed",{"call_id":call.call_id}))

    @staticmethod
    def schedule_expiry(call_id):
        # Only the identifier is retained, not the websocket or the SDP.
        async def expire():
            await database_sync_to_async(CallConsumer.expire_ringing)(call_id=call_id)
        loop = asyncio.get_running_loop()
        loop.call_later(61, lambda: loop.create_task(expire()))

    @staticmethod
    @transaction.atomic
    def expire_ringing(call_id=None, user=None):
        calls = CallSession.objects.select_for_update().filter(status="ringing",
            expires_at__lte=timezone.now())
        if call_id:
            calls = calls.filter(call_id=call_id)
        elif user:
            calls = calls.filter(Q(callee=user) | Q(caller=user))
        else:
            return
        for call in calls.order_by("pk")[:50]:
            call.status, call.offer_sdp, call.ice_candidates = "expired", "", []
            call.save()
            CallConsumer.write_history(call, "missed")

    @database_sync_to_async
    def get_pending_call_offers(self):
        now = timezone.now()
        self.expire_ringing(user=self.user)
        calls = CallSession.objects.filter(
            callee=self.user, conversation__participants=self.user, caller__is_active=True,
            status="ringing",
            expires_at__gt=now,
        ).select_related("caller").order_by("created_at")
        return [
            {
                "type": "call_offer",
                "call_id": call.call_id,
                "conversation_id": call.conversation_id,
                "from_user_id": call.caller_id,
                "caller_name": call.caller.get_full_name() or call.caller.username,
                "to_user_id": self.user.id,
                "description": {"type": "offer", "sdp": call.offer_sdp},
                "candidates": call.ice_candidates,
            }
            for call in calls
        ]
