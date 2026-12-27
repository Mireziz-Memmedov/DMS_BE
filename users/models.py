from django.contrib.auth.models import AbstractUser
from django.db import models
from django.conf import settings


class User(AbstractUser):

    position = models.CharField(
        max_length=150,
        blank=True
    )

    last_seen = models.DateTimeField(
        null=True,
        blank=True
    )

    class Meta:
        db_table = 'user'

    def __str__(self):
        return self.username


class Conversation(models.Model):

    participants = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        related_name="conversations"
    )

    created_at = models.DateTimeField(
        auto_now_add=True
    )

    updated_at = models.DateTimeField(
        auto_now=True
    )

class Message(models.Model):

    conversation = models.ForeignKey(
        Conversation,
        on_delete=models.CASCADE,
        related_name="messages"
    )

    sender = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="sent_messages"
    )

    content = models.TextField()

    client_id = models.CharField(
        max_length=100,
        unique=True,
        null=True,
        blank=True
    )

    is_read = models.BooleanField(
        default=False
    )

    message_type = models.CharField(
        max_length = 10,
        choices = [
            ('text', 'Text'),
            ('call', 'Call'),
        ],
        default = 'text'
    )

    call_duration = models.PositiveIntegerField(
        null = True,
        blank = True
    )

    reply_to = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="replies",
    )

    forwarded_from = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="forwards",
    )

    edited_at = models.DateTimeField(null=True, blank=True)

    deleted_for_everyone = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)


    class Meta:
        indexes = [
            models.Index(
                fields=("conversation", "created_at", "id"),
                name="msg_conv_created_idx",
            ),
        ]


class MessageReceipt(models.Model):
    message = models.ForeignKey(
        Message,
        on_delete=models.CASCADE,
        related_name="receipts",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="message_receipts",
    )
    delivered_at = models.DateTimeField(null=True, blank=True)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("message", "user"), name="unique_message_receipt_user"),
        ]


class MessageReaction(models.Model):
    message = models.ForeignKey(
        Message,
        on_delete=models.CASCADE,
        related_name="reactions",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="message_reactions",
    )
    emoji = models.CharField(max_length=32)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("message", "user", "emoji"),
                name="unique_message_reaction_user_emoji",
            ),
        ]


class HiddenMessage(models.Model):
    message = models.ForeignKey(
        Message,
        on_delete=models.CASCADE,
        related_name="hidden_for_users",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="hidden_messages",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("message", "user"), name="unique_hidden_message_user"),
        ]


class ConversationState(models.Model):
    conversation = models.ForeignKey(
        Conversation,
        on_delete=models.CASCADE,
        related_name="user_states",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="conversation_states",
    )
    is_hidden = models.BooleanField(default=False)
    is_muted = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("conversation", "user"),
                name="unique_conversation_state_user",
            ),
        ]


class PushDevice(models.Model):
    PLATFORM_CHOICES = [
        ("web", "Web Push"),
        ("android", "Android FCM"),
        ("ios", "iOS APNs"),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="push_devices",
    )
    device_id = models.CharField(max_length=128)
    platform = models.CharField(max_length=16, choices=PLATFORM_CHOICES)
    token = models.TextField(blank=True)
    voip_token = models.CharField(max_length=512, blank=True)
    endpoint = models.URLField(max_length=2048, blank=True)
    p256dh = models.CharField(max_length=256, blank=True)
    auth = models.CharField(max_length=256, blank=True)
    is_enabled = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("user", "device_id"),
                name="unique_push_device_user_id",
            ),
        ]


class UserNotificationPreference(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="notification_preference",
    )
    previews_enabled = models.BooleanField(default=False)
    messages_enabled = models.BooleanField(default=True)
    calls_enabled = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)


class PushDelivery(models.Model):
    device = models.ForeignKey(
        PushDevice,
        on_delete=models.CASCADE,
        related_name="deliveries",
    )
    notification_id = models.CharField(max_length=160)
    status = models.CharField(max_length=16, default="queued")
    attempts = models.PositiveSmallIntegerField(default=0)
    last_error = models.CharField(max_length=256, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("device", "notification_id"),
                name="unique_push_delivery_device_id",
            ),
        ]


class CallSession(models.Model):
    STATUS_CHOICES = [
        ("ringing", "Ringing"),
        ("accepted", "Accepted"),
        ("rejected", "Rejected"),
        ("ended", "Ended"),
        ("expired", "Expired"),
    ]

    call_id = models.CharField(max_length=128, unique=True)
    conversation = models.ForeignKey(
        Conversation, on_delete=models.CASCADE, related_name="call_sessions"
    )
    caller = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="outgoing_call_sessions"
    )
    callee = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="incoming_call_sessions"
    )
    offer_sdp = models.TextField()
    ice_candidates = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default="ringing")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        indexes = [models.Index(fields=("callee", "status", "expires_at"), name="call_pending_idx")]


class DeviceReceipt(models.Model):
    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name="devices")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    device_id = models.CharField(max_length=128)
    delivered_at = models.DateTimeField(auto_now_add=True)
    read_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["message", "user", "device_id"], name="receipt_per_device")]
