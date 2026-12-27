from asgiref.sync import async_to_sync, sync_to_async
from channels.testing import WebsocketCommunicator
from django.core.cache import cache, caches
from django.test import TransactionTestCase
from rest_framework.test import APIClient
from unittest.mock import Mock, patch
from redis.exceptions import ConnectionError as RedisConnectionError
from dms.asgi import application
from .models import User, PushDevice, UserNotificationPreference
from .push import notify_user
from .serializers import LoginSerializer
from .throttling import ResilientScopedRateThrottle, ResilientUserRateThrottle


class ReleaseTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.user=User.objects.create_user(username="qa-user")
        self.client=APIClient()
        self.refresh=LoginSerializer.get_token(self.user)

    def test_logout_revokes_issued_and_renewed_tokens_for_one_session(self):
        first=str(self.refresh.access_token)
        second=str(LoginSerializer.get_token(self.user).access_token)
        payload={"refresh":str(self.refresh)}
        renewed=self.client.post("/api/token/refresh/",payload,format="json").data["access"]
        self.assertEqual(self.client.post("/api/logout/",payload,format="json").status_code,200)
        for token,status in ((first,401),(renewed,401),(second,200)):
            self.client.credentials(HTTP_AUTHORIZATION="Bearer "+token)
            self.assertEqual(self.client.get("/api/employees/").status_code,status)

    def test_logout_terminates_socket_and_denies_replay(self):
        async def check():
            token=str(self.refresh.access_token)
            def ws():
                return WebsocketCommunicator(application,"/ws/call/",
                    headers=[(b"origin",b"https://localhost")],subprotocols=["dms","dms-auth."+token])
            live=ws()
            self.assertTrue((await live.connect(timeout=5))[0])
            response=await sync_to_async(self.client.post)("/api/logout/",{"refresh":str(self.refresh)},format="json")
            self.assertEqual(response.status_code,200)
            self.assertEqual((await live.receive_output(timeout=5))["code"],4401)
            await live.disconnect()
            again=ws()
            self.assertFalse((await again.connect(timeout=5))[0])
            await again.disconnect()
        async_to_sync(check)()

    def test_array_and_wrong_origin(self):
        self.assertEqual(self.client.post("/api/login/",[1],format="json").status_code,400)
        self.assertFalse(self.client.options("/api/login/",HTTP_ORIGIN="https://invalid.example",
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST").has_header("Access-Control-Allow-Origin"))

    def test_login_success_and_wrong_password_statuses(self):
        User.objects.create_user(username="login-user", password="Valid-password-123!")
        self.assertEqual(
            self.client.post(
                "/api/login/",
                {"username": "login-user", "password": "Valid-password-123!"},
                format="json",
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                "/api/login/",
                {"username": "login-user", "password": "wrong-password"},
                format="json",
            ).status_code,
            401,
        )

    def test_login_survives_redis_client_limit_and_keeps_local_rate_limit(self):
        failing_cache = Mock()
        failing_cache.get.side_effect = RedisConnectionError("max number of clients reached")
        fallback = caches["throttle_fallback"]
        fallback.clear()

        with patch.object(ResilientUserRateThrottle, "cache", failing_cache), \
                patch.object(ResilientScopedRateThrottle, "cache", failing_cache):
            responses = [
                self.client.post(
                    "/api/login/",
                    {"username": "qa-user", "password": "wrong-password"},
                    format="json",
                )
                for _ in range(10)
            ]
            self.assertTrue(all(response.status_code == 401 for response in responses))
            self.assertEqual(
                self.client.post(
                    "/api/login/",
                    {"username": "qa-user", "password": "wrong-password"},
                    format="json",
                ).status_code,
                429,
            )

    def test_login_survives_redis_unavailable(self):
        failing_cache = Mock()
        failing_cache.get.side_effect = RedisConnectionError("connection refused")
        caches["throttle_fallback"].clear()

        with patch.object(ResilientUserRateThrottle, "cache", failing_cache), \
                patch.object(ResilientScopedRateThrottle, "cache", failing_cache):
            response = self.client.post(
                "/api/login/",
                {"username": "qa-user", "password": "wrong-password"},
                format="json",
            )
        self.assertEqual(response.status_code, 401)

    def test_throttle(self):
        for _ in range(10):
            self.assertEqual(self.client.post("/api/login/",{},format="json").status_code,400)
        self.assertEqual(self.client.post("/api/login/",{},format="json").status_code,429)

    def test_push_binding_switch_and_unregister_twice(self):
        other=User.objects.create_user(username="other")
        data={"platform":"android","device_id":"phone","token":"local-device-test"}
        for user in (self.user,other):
            self.client.force_authenticate(user)
            self.assertEqual(self.client.post("/api/push/devices/",data,format="json").status_code,201)
        self.assertEqual(PushDevice.objects.get(is_enabled=True).user_id,other.id)
        for _ in range(2):
            self.assertEqual(self.client.delete("/api/push/devices/phone/").status_code,204)

    @patch("users.push._send_device")
    def test_missed_notification_follows_call_preference(self, send):
        PushDevice.objects.create(user=self.user,device_id="mobile",platform="android")
        UserNotificationPreference.objects.create(user=self.user, calls_enabled=False)
        self.assertEqual(notify_user(self.user.id,"DMS","call","missed-one",None,"missed")["sent"],0)
        send.assert_not_called()

    def test_expired_offer_creates_exactly_one_history_record(self):
        from .call_consumers import CallConsumer
        from .models import CallSession, Conversation, Message
        from django.utils import timezone
        other=User.objects.create_user(username="callee")
        c=Conversation.objects.create()
        c.participants.add(self.user, other)
        call=CallSession.objects.create(caller=self.user,callee=other,conversation=c,call_id="expired",
            expires_at=timezone.now(),offer_sdp="temporary")
        CallConsumer.expire_ringing(call_id=call.call_id)
        CallConsumer.expire_ringing(user=other)
        call.refresh_from_db()
        self.assertEqual((call.status,call.offer_sdp),("expired",""))
        self.assertEqual(Message.objects.filter(message_type="call",conversation=c).count(),1)
        self.client.force_authenticate(self.user)
        self.client.post(f"/api/conversations/{c.pk}/calls/create/",{"call_duration":30},format="json")
        self.assertEqual(Message.objects.filter(conversation=c).count(),1)

    def test_bulk_receipts_keep_first_read_for_two_devices(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from .models import Message, Conversation, MessageReceipt, DeviceReceipt
        c=Conversation.objects.create()
        sender=User.objects.create_user(username="author")
        c.participants.add(self.user,sender)
        Message.objects.bulk_create([Message(conversation=c, sender=sender,content=str(i)) for i in range(50)])
        self.client.force_authenticate(self.user)
        path=f"/api/conversations/{c.pk}/read/"
        data={"ids":list(c.messages.values_list("id",flat=True)),"device_id":"phone","read":False}
        with CaptureQueriesContext(connection) as capture:
            response=self.client.post(path,data,format="json")
        self.assertEqual(len(response.data["message_ids"]),50)
        self.assertLess(len(capture),20)
        data["read"]=True
        self.client.post(path,data,format="json")
        first=MessageReceipt.objects.order_by("pk").first().read_at
        data["device_id"]="desktop"
        self.assertEqual(self.client.post(path,data,format="json").data["message_ids"],[])
        self.assertEqual(MessageReceipt.objects.order_by("pk").first().read_at,first)
        self.assertEqual(DeviceReceipt.objects.exclude(read_at=None).count(),100)
