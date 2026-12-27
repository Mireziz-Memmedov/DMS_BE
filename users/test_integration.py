from unittest.mock import patch
from django.test import TransactionTestCase
from asgiref.sync import async_to_sync
from channels.testing import WebsocketCommunicator
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import AccessToken
from dms.asgi import application
from .models import User, Conversation, PushDevice, CallSession
from .push import notify_user


class PushTests(APITestCase):
    def setUp(self):
        self.a = User.objects.create_user(username="Ada")
        self.b = User.objects.create_user(username="Bob")
        self.chat = Conversation.objects.create()
        self.chat.participants.add(self.a,self.b)
        self.client.force_authenticate(self.a)

    def test_only_known_web_push_services(self):
        for endpoint in ("https://example.org/", "http://127.0.0.1/", "https://fcm.googleapis.com.example.org/"):
            result = self.client.post("/api/push/devices/", {"platform":"web","device_id":"test",
                "endpoint":endpoint,"p256dh":"test","auth":"test"},format="json")
            self.assertEqual(result.status_code,400)

    @patch("users.push._send_device")
    def test_private_preview_mute_devices_and_logout(self, send):
        for key in ("phone","tablet"):
            r = self.client.post("/api/push/devices/",{"platform":"android","device_id":key,"token":"test-"+key},format="json")
            self.assertEqual(r.status_code,201)
        args = (self.a.pk,"Bob","visible only with permission")
        self.assertEqual(notify_user(*args,"m1",self.chat.pk)["sent"],2)
        self.assertNotIn(args[2],send.call_args.args[1]["body"])
        self.assertEqual(notify_user(*args,"m1",self.chat.pk)["sent"],0)
        self.client.delete("/api/push/devices/phone/")
        self.client.put("/api/notification-preferences/",{"previews_enabled":True},format="json")
        self.assertEqual(notify_user(*args,"m2",self.chat.pk)["sent"],1)
        self.assertEqual(send.call_args.args[1]["body"],args[2])
        self.client.post(f"/api/conversations/{self.chat.pk}/mute/",{"muted":True},format="json")
        self.assertEqual(notify_user(*args,"m3",self.chat.pk)["sent"],0)


class Signals(TransactionTestCase):
    def setUp(self):
        self.a,self.b,self.c = [User.objects.create_user(username=str(i)) for i in range(3)]
        self.chat = Conversation.objects.create()
        self.chat.participants.add(self.a,self.b)

    def socket(self,user):
        return WebsocketCommunicator(application,"/ws/call/",
            headers=[(b"origin",b"https://localhost")],
            subprotocols=["dms","dms-auth."+str(AccessToken.for_user(user))])

    async def test_rejoin_busy_and_single_answer(self):
        caller,phone,desktop = self.socket(self.a),self.socket(self.b),self.socket(self.b)
        self.assertTrue((await caller.connect())[0])
        self.assertTrue((await phone.connect())[0])
        base = {"conversation_id":self.chat.pk,"call_id":"one"}
        offer = {**base,"type":"call_offer","to_user_id":self.b.pk,"description":{"type":"offer","sdp":"unit"}}
        await caller.send_json_to(offer)
        self.assertEqual((await phone.receive_json_from())["call_id"],"one")
        await caller.send_json_to({**offer,"call_id":"two"})
        self.assertEqual((await caller.receive_json_from())["type"],"call_busy")
        self.assertTrue((await desktop.connect())[0])
        self.assertEqual((await desktop.receive_json_from())["call_id"],"one")
        answer = {**base,"type":"call_answer","to_user_id":self.a.pk,"description":{"type":"answer","sdp":"unit"}}
        await phone.send_json_to(answer)
        self.assertEqual((await caller.receive_json_from())["type"],"call_answer")
        self.assertEqual((await desktop.receive_json_from())["type"],"call_taken")
        await desktop.send_json_to(answer)
        self.assertTrue(await caller.receive_nothing(timeout=0.15))
        await caller.send_json_to({**offer,"type":"ice_restart_offer"})
        self.assertEqual((await phone.receive_json_from())["type"],"ice_restart_offer")
        for ws in [caller,phone,desktop]:
            await ws.disconnect()

    async def test_inactive_and_foreign_callee(self):
        caller,outsider = self.socket(self.a),self.socket(self.c)
        await caller.connect()
        await outsider.connect()
        await caller.send_json_to({"type":"call_offer","to_user_id":self.c.pk,"conversation_id":self.chat.pk,
            "description":{"type":"offer","sdp":"unit"}})
        self.assertTrue(await outsider.receive_nothing(timeout=0.15))
        await caller.disconnect()
        await outsider.disconnect()
        inactive = self.socket(self.b)
        await User.objects.filter(pk=self.b.pk).aupdate(is_active=False)
        self.assertFalse((await inactive.connect())[0])
