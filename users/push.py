import json
import logging
from redis.exceptions import RedisError
import os
import time
from urllib.parse import urlsplit
from concurrent.futures import ThreadPoolExecutor
from django.db import connections
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer

import httpx
import jwt
import requests
from django.db import transaction
from django.utils import timezone
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2 import service_account
from pywebpush import WebPushException, webpush

from .models import (
    ConversationState,
    PushDelivery,
    PushDevice,
    UserNotificationPreference,
)


FCM_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
FCM_ENDPOINT = "https://fcm.googleapis.com/v1/projects/{project_id}/messages:send"
_apns_token_cache = {"token": None, "created_at": 0}


def _notification_payload(title, body, notification_id, conversation_id, kind, metadata=None):
    payload = {
        "title": title,
        "body": body,
        "notification_id": str(notification_id),
        "conversation_id": str(conversation_id),
        "kind": kind,
    }
    if isinstance(metadata, dict):
        for key in ("call_id", "from_user_id"):
            value = metadata.get(key)
            if isinstance(value, (str, int)):
                payload[key] = str(value)
    return payload


def approved_endpoint(endpoint):
    try:
        parsed = urlsplit(endpoint)
        host = parsed.hostname or ""
        return (len(endpoint) <= 2048 and parsed.scheme == "https" and not parsed.username
                and not parsed.password and parsed.port in (None,443) and not parsed.fragment
                and (host in {"fcm.googleapis.com","updates.push.services.mozilla.com","web.push.apple.com"}
                     or host.endswith(".notify.windows.com") or host.endswith(".push.apple.com")))
    except ValueError:
        return False


def _send_web(device, payload):
    if not approved_endpoint(device.endpoint):
        raise ValueError("Unknown push service")
    private_key = os.getenv("WEB_PUSH_VAPID_PRIVATE_KEY")
    subject = os.getenv("WEB_PUSH_SUBJECT")
    if not private_key or not subject:
        raise RuntimeError("Web Push VAPID private key and subject are not configured.")
    return webpush(
        subscription_info={
            "endpoint": device.endpoint,
            "keys": {"p256dh": device.p256dh, "auth": device.auth},
        },
        data=json.dumps(payload),
        vapid_private_key=private_key,
        vapid_claims={"sub": subject},
        ttl=60, timeout=8,
    )


def _send_fcm(device, payload):
    credentials_file = os.getenv("FCM_SERVICE_ACCOUNT_FILE")
    if not credentials_file:
        raise RuntimeError("FCM service account file is not configured.")
    credentials = service_account.Credentials.from_service_account_file(
        credentials_file,
        scopes=[FCM_SCOPE],
    )
    credentials.refresh(GoogleAuthRequest())
    project_id = os.getenv("FCM_PROJECT_ID") or credentials.project_id
    if not project_id:
        raise RuntimeError("FCM project ID is not configured.")
    data = {key: str(value) for key, value in payload.items()}
    message = {
        "token": device.token,
        "data": data,
        "android": {
            "priority": "HIGH",
            "collapse_key": payload["notification_id"][:64],
        },
    }
    # Data-only delivery lets Android check the active account and suppress
    # a duplicate for a chat already open, including on a cold start.
    message["android"]["ttl"] = "30s" if payload["kind"]=="call" else "3600s"
    message["data"]["recipient_id"] = str(device.user_id)
    response = requests.post(
        FCM_ENDPOINT.format(project_id=project_id),
        headers={"Authorization": f"Bearer {credentials.token}"},
        json={"message": message},
        timeout=8,
    )
    response.raise_for_status()
    return response


def _apns_provider_token():
    key_id = os.getenv("APNS_KEY_ID")
    team_id = os.getenv("APNS_TEAM_ID")
    key_path = os.getenv("APNS_AUTH_KEY_PATH")
    if not key_id or not team_id or not key_path:
        raise RuntimeError("APNs team, key ID, and auth-key path are not configured.")
    now = int(time.time())
    if _apns_token_cache["token"] and now - _apns_token_cache["created_at"] < 45 * 60:
        return _apns_token_cache["token"]
    with open(key_path, "rb") as key_file:
        private_key = key_file.read()
    token = jwt.encode(
        {"iss": team_id, "iat": now},
        private_key,
        algorithm="ES256",
        headers={"kid": key_id},
    )
    _apns_token_cache.update(token=token, created_at=now)
    return token


def _send_apns(device, payload):
    bundle_id = os.getenv("APNS_BUNDLE_ID")
    if not bundle_id:
        raise RuntimeError("APNs bundle ID is not configured.")
    is_voip = payload["kind"] == "call"
    device_token = device.voip_token if is_voip else device.token
    if not device_token:
        raise RuntimeError("iOS VoIP token is not registered." if is_voip else "iOS APNs token is not registered.")
    topic = f"{bundle_id}.voip" if is_voip else bundle_id
    host = "api.sandbox.push.apple.com" if os.getenv("APNS_USE_SANDBOX") == "1" else "api.push.apple.com"
    aps = {"content-available": 1} if is_voip else {
        "alert": {"title": payload["title"], "body": payload["body"]},
        "sound": "default",
        "thread-id": payload["conversation_id"],
    }
    response_payload = {
        "aps": aps,
        "title": payload["title"],
        "notification_id": payload["notification_id"],
        "conversation_id": payload["conversation_id"],
        "kind": payload["kind"],
    }
    for key in ("call_id", "from_user_id"):
        if key in payload:
            response_payload[key] = payload[key]
    with httpx.Client(http2=True, timeout=8) as client:
        response = client.post(
            f"https://{host}/3/device/{device_token}",
            headers={
                "authorization": f"bearer {_apns_provider_token()}",
                "apns-topic": topic,
                "apns-push-type": "voip" if is_voip else "alert",
                "apns-priority": "10",
                **({"apns-expiration": "0"} if is_voip else {}),
                "apns-collapse-id": payload["notification_id"][:64],
            },
            json=response_payload,
        )
    response.raise_for_status()
    return response


def _send_device(device, payload):
    if device.platform == "web":
        return _send_web(device, payload)
    if device.platform == "android":
        return _send_fcm(device, payload)
    if device.platform == "ios":
        return _send_apns(device, payload)
    raise RuntimeError("Unsupported push platform.")


def notify_user(
    user_id, title, body, notification_id, conversation_id, kind="message", metadata=None
):
    if not PushDevice.objects.filter(user_id=user_id, is_enabled=True).exists():
        return {"sent":0,"skipped":"no_devices"}
    preference, _ = UserNotificationPreference.objects.get_or_create(user_id=user_id)
    if kind in {"call", "missed"} and not preference.calls_enabled:
        return {"sent": 0, "skipped": "disabled"}
    if kind not in {"call", "missed"} and not preference.messages_enabled:
        return {"sent": 0, "skipped": "disabled"}
    if conversation_id and ConversationState.objects.filter(
        user_id=user_id, conversation_id=conversation_id, is_muted=True
    ).exists():
        return {"sent": 0, "skipped": "muted"}

    if kind == "message" and not preference.previews_enabled:
        body = "Yeni mesajınız var"
    payload = _notification_payload(
        title,
        body[:240],
        notification_id,
        conversation_id,
        kind,
        metadata,
    )
    sent = 0
    for device in PushDevice.objects.filter(user_id=user_id, is_enabled=True):
        with transaction.atomic():
            delivery, _ = PushDelivery.objects.get_or_create(
                device=device,
                notification_id=str(notification_id),
            )
            delivery = PushDelivery.objects.select_for_update().get(pk=delivery.pk)
            if delivery.status == "sent":
                continue
            if (
                delivery.status == "sending"
                and delivery.updated_at > timezone.now() - timezone.timedelta(minutes=1)
            ):
                continue
            delivery.status = "sending"
            delivery.attempts += 1
            delivery.save(update_fields=["status", "attempts", "updated_at"])
        try:
            _send_device(device, payload)
            delivery.status = "sent"
            delivery.last_error = ""
            sent += 1
        except Exception as error:
            delivery.status = "failed"
            delivery.last_error = type(error).__name__
            if isinstance(error, WebPushException):
                status_code = getattr(getattr(error, "response", None), "status_code", None)
                if status_code in (404, 410):
                    device.is_enabled = False
                    device.save(update_fields=["is_enabled", "updated_at"])
        delivery.save(update_fields=["status", "attempts", "last_error", "updated_at"])
    return {"sent": sent}


_pool = ThreadPoolExecutor(max_workers=3,thread_name_prefix="dms-push")


def _dispatch(*args):
    try:
        return notify_user(*args)
    finally:
        connections.close_all()


def enqueue(*args):
    if PushDevice.objects.filter(user_id=args[0],is_enabled=True).exists():
        _pool.submit(_dispatch,*args)


def fanout(message, created):
    for user_id in message.conversation.participants.values_list("pk",flat=True):
        try:
            async_to_sync(get_channel_layer().group_send)(f"user_{user_id}", {
                "type":"inbox", "conversation_id":message.conversation_id, "message_id":message.pk
            })
        except (RedisError, OSError):
            logging.getLogger(__name__).warning("Inbox broadcast unavailable after commit")
        if created and message.message_type == "text" and user_id != message.sender_id:
            enqueue(user_id, message.sender.get_full_name() or message.sender.username,
                    message.content, f"message-{message.pk}",message.conversation_id)
