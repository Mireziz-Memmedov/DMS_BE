import os
import re
from django.db.models import Count, Prefetch, Exists, OuterRef, Q
from django.db import IntegrityError, transaction
from django.utils import timezone

from rest_framework.response import Response
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework_simplejwt.views import TokenObtainPairView
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from .models import (
    PushDevice, UserNotificationPreference, User, Conversation, Message, MessageReaction, HiddenMessage, ConversationState, MessageReceipt, DeviceReceipt,
)

from .serializers import (
    LoginSerializer,
    EmployeeSerializer,
    ConversationSerializer,
    MessageSerializer,
)


class LoginView(TokenObtainPairView):

    throttle_scope = "login"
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
def conversations(request):

    user = request.user
    state = ConversationState.objects.filter(user=user, conversation=OuterRef("pk"))
    visible = Message.objects.exclude(hidden_for_users__user=user).select_related("sender").prefetch_related("reactions", "receipts")
    unread = Message.objects.filter(conversation=OuterRef("pk"), is_read=False).exclude(sender=user).exclude(hidden_for_users__user=user).order_by().values("conversation").annotate(n=Count("pk")).values("n")
    conversations = user.conversations.filter(~Exists(state.filter(is_hidden=True))).annotate(
        unread_count=unread, is_muted=Exists(state.filter(is_muted=True))
    ).prefetch_related("participants", Prefetch("messages", queryset=visible.order_by("-id")[:1], to_attr="visible_messages")).order_by("-updated_at", "-id")
    serializer = ConversationSerializer(conversations, many=True, context={"user": user})
    return Response(serializer.data)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def messages(request, conversation_id):

    conversation = Conversation.objects.filter(
        id=conversation_id, participants=request.user
    ).first()

    if not conversation:
        return Response({"detail": "Söhbət tapılmadı."}, status=404)

    hidden_ids = HiddenMessage.objects.filter(user=request.user).values("message_id")
    messages_queryset = Message.objects.filter(conversation=conversation).exclude(id__in=hidden_ids)

    before = request.GET.get("before")

    if before:

        if not before.isascii() or not before.isdecimal() or len(before) > 18:
            return Response(status=400)
        messages_queryset = messages_queryset.filter(id__lt=int(before))

    messages = list(messages_queryset.select_related("sender").prefetch_related("reactions","receipts").order_by("-id")[:20])

    messages.reverse()

    serializer = MessageSerializer(messages, many=True)

    return Response(serializer.data)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def create_conversation(request):

    ids = request.data.get("participants")
    if not isinstance(ids, list) or len(ids) != 1 or not str(ids[0]).isascii() or not str(ids[0]).isdigit() or len(str(ids[0])) > 18:
        return Response(status=400)
    pair = sorted({request.user.pk, int(ids[0])})
    with transaction.atomic():
        locked = list(User.objects.select_for_update().filter(pk__in=pair, is_active=True).order_by("pk"))
        if len(locked) != len(pair):
            return Response(status=404)
        qs = Conversation.objects.annotate(size=Count("participants",distinct=True)).filter(size=len(pair))
        for member in pair:
            qs = qs.filter(participants=member)
        conversation = qs.first()
        created = conversation is None
        if created:
            conversation = Conversation.objects.create()
            conversation.participants.set(locked)
        else:
            ConversationState.objects.filter(user=request.user,conversation=conversation).update(is_hidden=False)
    return Response(ConversationSerializer(conversation,context={"user":request.user}).data,status=201 if created else 200)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def create_call(request, conversation_id):

    # The websocket state transition is authoritative for call history.
    if not request.user.conversations.filter(pk=conversation_id).exists():
        return Response(status=404)
    return Response(status=204)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def create_message(request, conversation_id):

    content = request.data.get("content", "")

    if not isinstance(content, str) or len(content) > 10000:
        return Response({"detail": "Mesaj mətni düzgün deyil."}, status=400)
    content = content.strip()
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
            return Response(status=400)
        client_id = client_id.strip()
        if not client_id:
            client_id = None
        elif len(client_id) > 100:
            return Response({"detail": "Mesaj identifikatoru düzgün deyil."}, status=400)

    reply_to = None
    reply_to_id = request.data.get("reply_to")
    if reply_to_id is not None:
        try:
            reply_to_id = int(reply_to_id)
        except (TypeError, ValueError, OverflowError):
            return Response({"detail": "Cavab verilən mesaj düzgün deyil."}, status=400)
        reply_to = Message.objects.filter(
            id=reply_to_id, conversation=conversation, deleted_for_everyone=False
        ).exclude(hidden_for_users__user=request.user).first()
        if not reply_to:
            return Response({"detail": "Cavab verilən mesaj tapılmadı."}, status=404)

    # =========================
    # IDEMPOTENCY
    # =========================

    if client_id:

        existing_message = Message.objects.filter(
            client_id=client_id,
            conversation=conversation,
            sender=request.user,
        ).first()

        if existing_message:
            if existing_message.hidden_for_users.filter(user=request.user).exists():
                return Response(status=409)
            serializer = MessageSerializer(existing_message)

            return Response(serializer.data, status=200)

        # client_id is globally unique for backwards compatibility. Never return
        # an existing message belonging to another sender or conversation.
        if Message.objects.filter(client_id=client_id).exists():
            return Response(
                {"detail": "Mesaj identifikatoru artıq istifadə olunub."},
                status=409,
            )

    # =========================
    # CREATE MESSAGE
    # =========================

    try:
        with transaction.atomic():
            message = Message.objects.create(
                conversation=conversation,
                sender=request.user,
                content=content,
                client_id=client_id,
                reply_to=reply_to,
            )
    except IntegrityError:
        # A concurrent retry may win the unique client_id race. Return it only
        # when it belongs to this authenticated sender and conversation.
        if client_id:
            existing_message = Message.objects.filter(
                client_id=client_id,
                conversation=conversation,
                sender=request.user,
            ).first()
            if existing_message and not existing_message.hidden_for_users.filter(user=request.user).exists():
                return Response(MessageSerializer(existing_message).data, status=200)

            return Response(
                {"detail": "Mesaj identifikatoru artıq istifadə olunub."},
                status=409,
            )
        raise

    conversation.save(update_fields=["updated_at"])
    serializer = MessageSerializer(message)
    _publish_message(message, "message_created")

    return Response(serializer.data, status=201)


def _message_for_participant(message_id, user):
    return Message.objects.select_for_update().select_related("sender", "conversation").filter(
        id=message_id, conversation__participants=user
    ).exclude(hidden_for_users__user=user).first()


def _publish_message(message, event="message"):
    channel_layer = get_channel_layer()
    if channel_layer is None:
        return
    from .push import fanout
    if event == "message_created":
        ConversationState.objects.filter(conversation_id=message.conversation_id,is_hidden=True).update(is_hidden=False)
    transaction.on_commit(lambda: async_to_sync(channel_layer.group_send)(
        f"chat_{message.conversation_id}",
        {"type": "chat_event", "event": event, "message": MessageSerializer(message).data},
    ))
    transaction.on_commit(lambda: fanout(message,event=="message_created"))


@api_view(["POST"])
@permission_classes([IsAuthenticated])
@transaction.atomic
def edit_message(request, message_id):
    message = _message_for_participant(message_id, request.user)
    if not message:
        return Response({"detail": "Mesaj tapılmadı."}, status=404)
    if message.message_type != "text" or message.sender_id != request.user.id or message.deleted_for_everyone:
        return Response({"detail": "Bu mesajı redaktə etmək icazəniz yoxdur."}, status=403)
    content = request.data.get("content")
    if not isinstance(content, str) or not content.strip() or len(content) > 10000:
        return Response({"detail": "Mesaj mətni düzgün deyil."}, status=400)
    message.content = content.strip()
    message.edited_at = timezone.now()
    message.save(update_fields=["content", "edited_at"])
    _publish_message(message, "message_updated")
    return Response(MessageSerializer(message).data)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
@transaction.atomic
def delete_message(request, message_id):
    message = _message_for_participant(message_id, request.user)
    if not message:
        return Response({"detail": "Mesaj tapılmadı."}, status=404)
    scope = request.data.get("scope")
    if scope == "me":
        HiddenMessage.objects.get_or_create(message=message, user=request.user)
        async_to_sync(get_channel_layer().group_send)(f"chat_{message.conversation_id}", {
            "type": "chat_event", "event": "message_hidden", "user_id": request.user.pk, "message_id": message.pk
        })
        return Response(status=204)
    if scope == "everyone":
        if message.sender_id != request.user.id:
            return Response({"detail": "Yalnız öz mesajınızı hamı üçün silə bilərsiniz."}, status=403)
        if not message.deleted_for_everyone:
            message.content = ""
            message.deleted_for_everyone = True
            message.save(update_fields=["content", "deleted_for_everyone"])
        _publish_message(message, "message_deleted")
        return Response(MessageSerializer(message).data)
    return Response({"detail": "Silinmə scope-u düzgün deyil."}, status=400)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
@transaction.atomic
def react_to_message(request, message_id):
    message = _message_for_participant(message_id, request.user)
    if not message:
        return Response({"detail": "Mesaj tapılmadı."}, status=404)
    emoji = request.data.get("emoji")
    if message.deleted_for_everyone or emoji not in ("👍","❤️","😂","😮","😢","🙏","🔥","👏"):
        return Response({"detail": "Reaksiya düzgün deyil."}, status=400)
    emoji = emoji.strip()
    active = request.data.get("active", True)
    if not isinstance(active, bool):
        return Response({"detail": "active boolean olmalıdır."}, status=400)
    if active:
        MessageReaction.objects.get_or_create(message=message, user=request.user, emoji=emoji)
    else:
        MessageReaction.objects.filter(message=message, user=request.user, emoji=emoji).delete()
    _publish_message(message, "message_updated")
    return Response(MessageSerializer(message).data)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
@transaction.atomic
def forward_message(request, message_id):
    source = _message_for_participant(message_id, request.user)
    if not source:
        return Response({"detail": "Mesaj tapılmadı."}, status=404)
    if source.deleted_for_everyone or source.message_type != "text":
        return Response({"detail": "Silinmiş mesajı yönləndirmək olmur."}, status=400)
    try:
        conversation_id = int(request.data.get("conversation_id"))
    except (TypeError, ValueError, OverflowError):
        return Response({"detail": "Söhbət düzgün deyil."}, status=400)
    destination = Conversation.objects.filter(
        id=conversation_id, participants=request.user
    ).first()
    if not destination:
        return Response({"detail": "Söhbət tapılmadı."}, status=404)
    client_id = request.data.get("client_id")
    if client_id is not None:
        if not isinstance(client_id, str) or not 1 <= len(client_id) <= 100:
            return Response(status=400)
        previous = Message.objects.filter(client_id=client_id).first()
        if previous:
            if previous.hidden_for_users.filter(user=request.user).exists():
                return Response(status=409)
            if (previous.sender_id, previous.conversation_id, previous.forwarded_from_id) != (request.user.id,destination.pk,source.pk):
                return Response(status=409)
            return Response(MessageSerializer(previous).data)
    try:
        with transaction.atomic():
            forwarded = Message.objects.create(
                client_id=client_id, conversation=destination, sender=request.user,
                content=source.content, forwarded_from=source,
            )
    except IntegrityError:
        if not client_id:
            raise
        previous = Message.objects.filter(client_id=client_id, conversation=destination,
            sender=request.user, forwarded_from=source).first()
        if previous and not previous.hidden_for_users.filter(user=request.user).exists():
            return Response(MessageSerializer(previous).data)
        return Response(status=409)
    destination.save(update_fields=["updated_at"])
    _publish_message(forwarded, "message_created")
    return Response(MessageSerializer(forwarded).data, status=201)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def hide_conversation(request, conversation_id):
    conversation = Conversation.objects.filter(
        id=conversation_id, participants=request.user
    ).first()
    if not conversation:
        return Response({"detail": "Söhbət tapılmadı."}, status=404)
    ConversationState.objects.update_or_create(conversation=conversation, user=request.user, defaults={"is_hidden": True})
    return Response(status=204)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def mark_messages_read(request, conversation_id):
    conversation = Conversation.objects.filter(
        id=conversation_id, participants=request.user
    ).first()
    if not conversation:
        return Response({"detail": "Söhbət tapılmadı."}, status=404)
    data = request.data
    ids = data.get("ids")
    if ids is not None and (not isinstance(ids, list) or len(ids) > 100 or any(type(i) != int or not 0 < i < 2**63 for i in ids)):
        return Response(status=400)
    device = data.get("device_id", "legacy")
    read = data.get("read", True)
    if not isinstance(device, str) or not 1 <= len(device) <= 128 or type(read) != bool:
        return Response(status=400)
    now = timezone.now()
    user = request.user
    with transaction.atomic():
        qs = conversation.messages.exclude(sender=user).exclude(hidden_for_users__user=user)
        qs = qs.filter(id__in=ids) if ids is not None else qs.filter(is_read=False)
        batch = list(qs.select_for_update().order_by("-id").values_list("pk",flat=True)[:100])
        # Rows are locked above in deterministic order. Update a page of
        # receipts with bounded queries, preserving the first delivery/read.
        receipts = MessageReceipt.objects.filter(user=user, message_id__in=batch)
        known = dict(receipts.values_list("message_id", "read_at"))
        accepted = [pk for pk in batch if pk not in known or (read and known[pk] is None)]
        MessageReceipt.objects.bulk_create([
            MessageReceipt(message_id=pk, user=user, delivered_at=now, read_at=now if read else None)
            for pk in batch if pk not in known
        ])
        local = DeviceReceipt.objects.filter(user=user, device_id=device, message_id__in=batch)
        present = set(local.values_list("message_id", flat=True))
        DeviceReceipt.objects.bulk_create([
            DeviceReceipt(message_id=pk, user=user, device_id=device, read_at=now if read else None)
            for pk in batch if pk not in present
        ])
        if read:
            local.filter(read_at__isnull=True).update(read_at=now)
            receipts.filter(read_at__isnull=True).update(read_at=now)
            conversation.messages.filter(pk__in=accepted, is_read=False).update(is_read=True)
    event = {"type":"chat_event", "event":"messages_read" if read else "messages_delivered",
             "reader_id":user.pk, "message_ids":accepted, "at":now.isoformat()}
    if accepted:
        async_to_sync(get_channel_layer().group_send)(f"chat_{conversation_id}",event)
    return Response({"message_ids":accepted})

@api_view(["GET"])
@permission_classes([IsAuthenticated])
def push_config(request):
    return Response({"web_push_public_key": os.getenv("WEB_PUSH_PUBLIC_KEY") or None})


@api_view(["POST"])
@permission_classes([IsAuthenticated])
@transaction.atomic
def register_push_device(request):
    device_id = request.data.get("device_id")
    platform = request.data.get("platform")
    if not isinstance(device_id, str) or not device_id.strip() or len(device_id) > 128:
        return Response({"detail": "device_id düzgün deyil."}, status=400)
    if platform not in ("web", "android", "ios"):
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

    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}",device_id):
        return Response(status=400)
    allowed = {"web":{"endpoint","p256dh","auth"}, "android":{"token"}, "ios":{"token","voip_token"}}[platform]
    if set(values) - allowed - {"platform","is_enabled"}:
        return Response(status=400)
    if platform == "web":
        from .push import approved_endpoint
        if not approved_endpoint(values["endpoint"]) or any(len(values[k]) > 256 for k in ("auth","p256dh")):
            return Response(status=400)
    if platform == "ios":
        for key in allowed.intersection(values):
            if not re.fullmatch("[a-fA-F0-9]{32,512}", values[key]):
                return Response(status=400)
    # Serialize device re-registration even when the token row does not yet exist.
    from django.db import connection
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            for identifier in sorted({values[k] for k in ("endpoint","token","voip_token") if values.get(k)} | {device_id}):
                cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 1))", [identifier])
    # Retire other accounts' associations when this installation changes user.
    for key in ("endpoint", "token", "voip_token"):
        if values.get(key):
            PushDevice.objects.filter(**{key:values[key]}).exclude(user=request.user,device_id=device_id).update(is_enabled=False)
    device, created = PushDevice.objects.select_for_update().get_or_create(
        user=request.user, device_id=device_id.strip(), defaults=values
    )
    if not created:
        if device.platform != platform:
            for key in ("endpoint", "token", "voip_token", "auth", "p256dh"):
                values.setdefault(key, "")
        for key, value in values.items():
            setattr(device, key, value)
        device.save(update_fields=[*values.keys(), "updated_at"])
    return Response({"device_id": device.device_id, "platform": device.platform}, status=201)


@api_view(["DELETE"])
@permission_classes([IsAuthenticated])
def unregister_push_device(request, device_id):
    PushDevice.objects.filter(
        user=request.user, device_id=device_id
    ).delete()
    return Response(status=204)


@api_view(["GET", "PUT"])
@permission_classes([IsAuthenticated])
def notification_preferences(request):
    preference, _ = UserNotificationPreference.objects.get_or_create(user=request.user)
    if request.method == "PUT":
        for field in ("messages_enabled", "calls_enabled", "previews_enabled"):
            if field in request.data:
                if not isinstance(request.data[field], bool):
                    return Response({"detail": f"{field} boolean olmalıdır."}, status=400)
                setattr(preference, field, request.data[field])
        preference.save()
    return Response(
        {
            "messages_enabled": preference.messages_enabled,
            "calls_enabled": preference.calls_enabled,
            "previews_enabled": preference.previews_enabled,
        }
    )



@api_view(["POST"])
def mute_conversation(request, conversation_id):
    chat = request.user.conversations.filter(pk=conversation_id).first()
    if not chat:
        return Response(status=404)
    muted = request.data.get("muted")
    if type(muted) != bool:
        return Response(status=400)
    ConversationState.objects.update_or_create(conversation=chat,user=request.user,defaults={"is_muted":muted})
    return Response({"is_muted":muted})
