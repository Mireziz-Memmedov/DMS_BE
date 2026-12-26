import base64
import hashlib
import hmac
import os
import time

from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.utils import timezone

from rest_framework.response import Response
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework_simplejwt.views import TokenObtainPairView
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from .models import (
    Conversation,
    ConversationState,
    HiddenMessage,
    Message,
    MessageReaction,
    MessageReceipt,
    PushDevice,
    UserNotificationPreference,
    User,
)

from .serializers import (
    LoginSerializer,
    EmployeeSerializer,
    ConversationSerializer,
    MessageSerializer,
)
from .push import notify_user


class LoginView(TokenObtainPairView):

    serializer_class = LoginSerializer
    permission_classes = [AllowAny]


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def employees(request):

    employees = User.objects.all()

    serializer = EmployeeSerializer(employees, many=True)

    return Response(serializer.data)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def push_config(request):
    return Response({"web_push_public_key": os.getenv("WEB_PUSH_PUBLIC_KEY") or None})


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def register_push_device(request):
    device_id = request.data.get("device_id")
    platform = request.data.get("platform")
    if not isinstance(device_id, str) or not device_id.strip() or len(device_id) > 128:
        return Response({"detail": "device_id düzgün deyil."}, status=400)
    if platform not in {"web", "android", "ios"}:
        return Response({"detail": "platform düzgün deyil."}, status=400)

    values = {
        "platform": platform,
        "is_enabled": True,
    }
    for key in ("token", "voip_token", "endpoint", "p256dh", "auth"):
        if key in request.data:
            values[key] = request.data[key]
    if platform == "web" and not all(
        isinstance(values.get(key), str) and values[key]
        for key in ("endpoint", "p256dh", "auth")
    ):
        return Response({"detail": "Web Push subscription natamamdır."}, status=400)
    if platform in {"android", "ios"}:
        for key in ("token", "voip_token"):
            if key in values and (not isinstance(values[key], str) or len(values[key]) > 4096):
                return Response({"detail": f"{key} düzgün deyil."}, status=400)
        if platform == "android" and not values.get("token"):
            return Response({"detail": "FCM push token tələb olunur."}, status=400)
        if platform == "ios" and not values.get("token") and not values.get("voip_token"):
            return Response({"detail": "APNs token tələb olunur."}, status=400)

    device, created = PushDevice.objects.get_or_create(
        user=request.user, device_id=device_id.strip(), defaults=values
    )
    if not created:
        for key, value in values.items():
            setattr(device, key, value)
        device.save(update_fields=[*values.keys(), "updated_at"])
    return Response({"device_id": device.device_id, "platform": device.platform}, status=201)


@api_view(["DELETE"])
@permission_classes([IsAuthenticated])
def unregister_push_device(request, device_id):
    deleted, _ = PushDevice.objects.filter(
        user=request.user, device_id=device_id
    ).delete()
    return Response(status=204 if deleted else 404)


@api_view(["GET", "PUT"])
@permission_classes([IsAuthenticated])
def notification_preferences(request):
    preference, _ = UserNotificationPreference.objects.get_or_create(user=request.user)
    if request.method == "PUT":
        for field in ("messages_enabled", "calls_enabled"):
            if field in request.data:
                if not isinstance(request.data[field], bool):
                    return Response({"detail": f"{field} boolean olmalıdır."}, status=400)
                setattr(preference, field, request.data[field])
        preference.save()
    return Response(
        {
            "messages_enabled": preference.messages_enabled,
            "calls_enabled": preference.calls_enabled,
        }
    )


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def turn_credentials(request):
    """Return short-lived coturn REST credentials without exposing the shared secret."""
    stun_urls = [
        url.strip()
        for url in os.getenv("STUN_URLS", "stun:stun.l.google.com:19302").split(",")
        if url.strip()
    ]
    ice_servers = [{"urls": url} for url in stun_urls]

    shared_secret = os.getenv("TURN_SHARED_SECRET")
    turn_urls = [
        url.strip()
        for url in os.getenv("TURN_URLS", "").split(",")
        if url.strip()
    ]
    expires_at = int(time.time()) + 3600

    if shared_secret and turn_urls:
        username = f"{expires_at}:{request.user.pk}"
        credential = base64.b64encode(
            hmac.new(
                shared_secret.encode("utf-8"),
                username.encode("utf-8"),
                hashlib.sha1,
            ).digest()
        ).decode("ascii")
        ice_servers.append(
            {"urls": turn_urls, "username": username, "credential": credential}
        )

    return Response({"ice_servers": ice_servers, "expires_at": expires_at})


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def conversations(request):

    conversations = (
        request.user.conversations.all()
        .exclude(
            pk__in=ConversationState.objects.filter(
                user=request.user, is_hidden=True
            ).values("conversation_id")
        )
        .order_by("-updated_at", "-id")
    )

    serializer = ConversationSerializer(conversations, many=True, context={"request": request})

    return Response(serializer.data)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def messages(request, conversation_id):

    conversation = Conversation.objects.filter(
        id=conversation_id, participants=request.user
    ).first()

    if not conversation:
        return Response({"detail": "Söhbət tapılmadı."}, status=404)

    messages_queryset = Message.objects.filter(conversation=conversation).exclude(
        hidden_for_users__user=request.user
    )

    before = request.GET.get("before")

    if before:

        try:
            before_id = int(before)
        except (TypeError, ValueError):
            return Response({"detail": "Səhifələmə parametri düzgün deyil."}, status=400)
        cursor = Message.objects.filter(conversation=conversation, id=before_id).values(
            "created_at", "id"
        ).first()
        if cursor:
            messages_queryset = messages_queryset.filter(
                Q(created_at__lt=cursor["created_at"])
                | Q(created_at=cursor["created_at"], id__lt=cursor["id"])
            )

    messages = list(messages_queryset.order_by("-created_at", "-id")[:20])

    messages.reverse()

    if messages:
        incoming = [message for message in messages if message.sender_id != request.user.id]
        MessageReceipt.objects.bulk_create(
            [
                MessageReceipt(
                    message=message,
                    user=request.user,
                    delivered_at=timezone.now(),
                )
                for message in incoming
            ],
            ignore_conflicts=True,
        )
        MessageReceipt.objects.filter(
            message__in=messages,
            user=request.user,
            delivered_at__isnull=True,
        ).update(delivered_at=timezone.now())

    serializer = MessageSerializer(messages, many=True, context={"request": request})

    return Response(serializer.data)


@transaction.atomic
@api_view(["POST"])
@permission_classes([IsAuthenticated])
def create_conversation(request):

    participant_ids = request.data.get("participants", [])

    if not isinstance(participant_ids, list) or not participant_ids:
        return Response({"detail": "İştirakçı seçilməyib."}, status=400)

    participant_ids = [
        int(user_id) for user_id in participant_ids if str(user_id).isdigit()
    ]

    if len(participant_ids) != 1:
        return Response({"detail": "Yalnız bir əməkdaş seçilə bilər."}, status=400)

    locked_users = list(
        User.objects.select_for_update()
        .filter(id__in=[request.user.id, participant_ids[0]])
        .order_by("id")
    )
    other_user = next((user for user in locked_users if user.id == participant_ids[0]), None)

    if not other_user:
        return Response({"detail": "Əməkdaş tapılmadı."}, status=404)

    # =========================
    # ÖZÜNLƏ SÖHBƏT
    # =========================

    if other_user.id == request.user.id:

        conversation = (
            Conversation.objects.annotate(
                participant_count=Count("participants", distinct=True)
            )
            .filter(participants=request.user, participant_count=1)
            .first()
        )

        if conversation:
            ConversationState.objects.update_or_create(
                conversation=conversation,
                user=request.user,
                defaults={"is_hidden": False},
            )
            serializer = ConversationSerializer(conversation, context={"request": request})
            return Response(serializer.data, status=200)

        conversation = Conversation.objects.create()
        conversation.participants.add(request.user)
        ConversationState.objects.get_or_create(
            conversation=conversation,
            user=request.user,
        )

        serializer = ConversationSerializer(conversation, context={"request": request})

        return Response(serializer.data, status=201)

    # =========================
    # MÖVCUD SÖHBƏTİ TAP
    # =========================

    conversation = None

    for item in Conversation.objects.filter(participants=request.user):
        participant_ids = set(item.participants.values_list("id", flat=True))

        if participant_ids == {request.user.id, other_user.id}:
            conversation = item
            break

    if conversation:

        ConversationState.objects.filter(conversation=conversation, user=request.user).update(
            is_hidden=False
        )

        serializer = ConversationSerializer(conversation)

        return Response(serializer.data, status=200)

    # =========================
    # YENİ SÖHBƏT YARAT
    # =========================

    conversation = Conversation.objects.create()

    conversation.participants.set([request.user, other_user])
    ConversationState.objects.bulk_create(
        [
            ConversationState(conversation=conversation, user=request.user),
            ConversationState(conversation=conversation, user=other_user),
        ],
        ignore_conflicts=True,
    )

    serializer = ConversationSerializer(conversation, context={"request": request})

    return Response(serializer.data, status=201)


def _create_message_record(conversation, sender, content, client_id=None, **fields):
    with transaction.atomic():
        if client_id:
            existing = Message.objects.filter(client_id=client_id).first()
            if existing:
                matches = (
                    existing.conversation_id == conversation.id
                    and existing.sender_id == sender.id
                )
                return existing, False, matches

        try:
            with transaction.atomic():
                message = Message.objects.create(
                    conversation=conversation,
                    sender=sender,
                    content=content,
                    client_id=client_id,
                    **fields,
                )
        except IntegrityError:
            if not client_id:
                raise
            existing = Message.objects.filter(client_id=client_id).first()
            matches = bool(
                existing
                and existing.conversation_id == conversation.id
                and existing.sender_id == sender.id
            )
            return existing, False, matches

        recipient_ids = list(
            conversation.participants.exclude(pk=sender.pk).values_list("pk", flat=True)
        )
        MessageReceipt.objects.bulk_create(
            [MessageReceipt(message=message, user_id=user_id) for user_id in recipient_ids],
            ignore_conflicts=True,
        )
        Conversation.objects.filter(pk=conversation.pk).update(updated_at=timezone.now())
        # Incoming call pushes are sent when the call offer arrives. The call
        # history row is written after the call ends and must not ring again.
        if fields.get("message_type") != "call":
            title = sender.get_full_name() or sender.username
            for recipient_id in recipient_ids:
                notification_id = f"dms-message-{message.id}-{recipient_id}"
                transaction.on_commit(
                    lambda recipient_id=recipient_id, title=title, body=content,
                           notification_id=notification_id: notify_user(
                        recipient_id,
                        title,
                        body,
                        notification_id,
                        conversation.id,
                        "message",
                    )
                )
        return message, True, True


def _broadcast_chat_event(conversation_id, event):
    channel_layer = get_channel_layer()
    async_to_sync(channel_layer.group_send)(f"chat_{conversation_id}", event)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def create_call(request, conversation_id):

    call_duration = request.data.get("call_duration")

    if call_duration is None:
        return Response({"detail": "Zəng müddəti göndərilməyib."}, status=400)

    try:
        call_duration = int(call_duration)

        if call_duration <= 0:
            raise ValueError

    except (ValueError, TypeError):
        return Response({"detail": "Zəng müddəti düzgün deyil."}, status=400)

    conversation = Conversation.objects.filter(
        id=conversation_id, participants=request.user
    ).first()

    if not conversation:
        return Response({"detail": "Söhbət tapılmadı."}, status=404)

    message, _, _ = _create_message_record(
        conversation,
        request.user,
        "Səsli zəng",
        message_type="call",
        call_duration=call_duration,
    )
    serializer = MessageSerializer(message, context={"request": request})
    _broadcast_chat_event(conversation_id, {"type": "chat_message", "message": dict(serializer.data)})

    return Response(serializer.data, status=201)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def create_message(request, conversation_id):

    raw_content = request.data.get("content", "")
    if not isinstance(raw_content, str):
        return Response({"detail": "Mesaj mətni düzgün deyil."}, status=400)
    content = raw_content.strip()

    if not content:
        return Response({"detail": "Mesaj boş ola bilməz."}, status=400)

    conversation = Conversation.objects.filter(
        id=conversation_id, participants=request.user
    ).first()

    if not conversation:
        return Response({"detail": "Söhbət tapılmadı."}, status=404)

    client_id = request.data.get("client_id")

    if client_id is not None:
        if not isinstance(client_id, str):
            return Response({"detail": "client_id mətn olmalıdır."}, status=400)
        client_id = client_id.strip()
        if not client_id or len(client_id) > 100:
            return Response({"detail": "client_id uzunluğu düzgün deyil."}, status=400)

    message, created, matches = _create_message_record(
        conversation,
        request.user,
        content,
        client_id=client_id,
    )
    if not matches:
        return Response({"detail": "client_id başqa mesaj üçün istifadə olunub."}, status=409)

    serializer = MessageSerializer(message, context={"request": request})
    if created:
        _broadcast_chat_event(
            conversation_id,
            {"type": "chat_message", "message": dict(serializer.data)},
        )
    return Response(serializer.data, status=201 if created else 200)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def mark_messages_read(request, conversation_id):
    conversation = Conversation.objects.filter(
        pk=conversation_id, participants=request.user
    ).first()
    if not conversation:
        return Response({"detail": "Söhbət tapılmadı."}, status=404)

    raw_ids = request.data.get("message_ids", [])
    if not isinstance(raw_ids, list) or len(raw_ids) > 100:
        return Response({"detail": "message_ids siyahısı düzgün deyil."}, status=400)
    try:
        message_ids = {int(item) for item in raw_ids}
    except (TypeError, ValueError):
        return Response({"detail": "Mesaj ID-si düzgün deyil."}, status=400)
    if not message_ids:
        return Response({"updated": 0})

    messages = list(
        Message.objects.filter(conversation=conversation, id__in=message_ids)
        .exclude(sender=request.user)
    )
    now = timezone.now()
    MessageReceipt.objects.bulk_create(
        [MessageReceipt(message=message, user=request.user, delivered_at=now, read_at=now)
         for message in messages],
        ignore_conflicts=True,
    )
    MessageReceipt.objects.filter(
        message__in=messages, user=request.user, read_at__isnull=True
    ).update(delivered_at=now, read_at=now)

    updated_ids = [message.id for message in messages]
    for message in messages:
        if not message.receipts.exclude(read_at__isnull=False).exists():
            Message.objects.filter(pk=message.pk).update(is_read=True)
        _broadcast_chat_event(
            conversation_id,
            {"type": "message_status", "message_id": message.id, "status": "read",
             "user_id": request.user.id},
        )
    return Response({"updated": len(updated_ids)})


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def toggle_message_reaction(request, conversation_id, message_id):
    message = Message.objects.filter(
        pk=message_id, conversation_id=conversation_id, conversation__participants=request.user
    ).first()
    if not message:
        return Response({"detail": "Mesaj tapılmadı."}, status=404)
    if message.deleted_for_everyone:
        return Response({"detail": "Silinmiş mesaja reaksiya vermək olmaz."}, status=400)

    emoji = request.data.get("emoji")
    if not isinstance(emoji, str) or not emoji.strip() or len(emoji.strip()) > 32:
        return Response({"detail": "Reaksiya düzgün deyil."}, status=400)
    emoji = emoji.strip()
    reaction, created = MessageReaction.objects.get_or_create(
        message=message, user=request.user, emoji=emoji
    )
    if not created:
        reaction.delete()

    serializer = MessageSerializer(message, context={"request": request})
    payload = dict(serializer.data)
    _broadcast_chat_event(
        conversation_id,
        {"type": "message_reactions", "message_id": message.id, "reactions": payload["reactions"]},
    )
    return Response({"reactions": payload["reactions"], "reacted": created})


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def hide_message_for_me(request, conversation_id, message_id):
    message = Message.objects.filter(
        pk=message_id, conversation_id=conversation_id, conversation__participants=request.user
    ).first()
    if not message:
        return Response({"detail": "Mesaj tapılmadı."}, status=404)
    HiddenMessage.objects.get_or_create(message=message, user=request.user)
    _broadcast_chat_event(
        conversation_id,
        {"type": "message_hidden", "message_id": message.id, "user_id": request.user.id},
    )
    return Response(status=204)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def delete_message_for_everyone(request, conversation_id, message_id):
    message = Message.objects.filter(
        pk=message_id, conversation_id=conversation_id, conversation__participants=request.user
    ).first()
    if not message:
        return Response({"detail": "Mesaj tapılmadı."}, status=404)
    if message.sender_id != request.user.id:
        return Response({"detail": "Yalnız öz mesajınızı hamı üçün silə bilərsiniz."}, status=403)
    if not message.deleted_for_everyone:
        message.content = ""
        message.deleted_for_everyone = True
        message.save(update_fields=["content", "deleted_for_everyone"])
    serializer = MessageSerializer(message, context={"request": request})
    _broadcast_chat_event(
        conversation_id,
        {"type": "message_deleted", "message": dict(serializer.data)},
    )
    return Response(serializer.data)


@api_view(["DELETE"])
@permission_classes([IsAuthenticated])
def hide_conversation(request, conversation_id):
    conversation = Conversation.objects.filter(
        pk=conversation_id, participants=request.user
    ).first()
    if not conversation:
        return Response({"detail": "Söhbət tapılmadı."}, status=404)
    ConversationState.objects.update_or_create(
        conversation=conversation, user=request.user, defaults={"is_hidden": True}
    )
    return Response(status=204)


@api_view(["PUT"])
@permission_classes([IsAuthenticated])
def mute_conversation(request, conversation_id):
    conversation = Conversation.objects.filter(
        pk=conversation_id, participants=request.user
    ).first()
    if not conversation:
        return Response({"detail": "Söhbət tapılmadı."}, status=404)
    muted = request.data.get("muted")
    if not isinstance(muted, bool):
        return Response({"detail": "muted boolean olmalıdır."}, status=400)
    state, _ = ConversationState.objects.get_or_create(
        conversation=conversation, user=request.user
    )
    state.is_muted = muted
    state.save(update_fields=["is_muted"])
    return Response({"muted": state.is_muted})
