from django.utils import timezone
from rest_framework import serializers
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer
from .models import User, Conversation, Message


class LoginSerializer(TokenObtainPairSerializer):
    @classmethod
    def get_token(cls, user):
        refresh = super().get_token(user)
        refresh["sid"] = refresh["jti"]
        return refresh


    def validate(self, attrs):

        data = super().validate(attrs)

        data["user"] = {
            "id": self.user.id,
            "username": self.user.username,
            "first_name": self.user.first_name,
            "last_name": self.user.last_name,
            "email": self.user.email,
            "position": self.user.position,
            "last_seen": self.user.last_seen,
        }

        return data


class EmployeeSerializer(serializers.ModelSerializer):

    class Meta:
        model = User
        fields = [
            "id",
            "username",
            "first_name",
            "last_name",
            "position",
            "email",
        ]


class UserSerializer(serializers.ModelSerializer):

    is_online = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            "id",
            "username",
            "first_name",
            "last_name",
            "position",
            "last_seen",
            "is_online",
        ]

    def get_is_online(self, obj):

        if not obj.last_seen:
            return False

        seconds = (timezone.now() - obj.last_seen).total_seconds()

        return seconds < 60


class MessageSerializer(serializers.ModelSerializer):

    sender = UserSerializer(read_only=True)
    reactions = serializers.SerializerMethodField()
    forwarded = serializers.SerializerMethodField()
    read_at = serializers.SerializerMethodField()
    delivered_at = serializers.SerializerMethodField()

    def get_forwarded(self, obj):
        return bool(obj.forwarded_from_id)

    def get_read_at(self, obj):
        if self.context.get("fresh"):
            return None
        return next((r.read_at.isoformat() for r in obj.receipts.all() if r.read_at), None)

    def get_delivered_at(self, obj):
        if self.context.get("fresh"):
            return None
        return next((r.delivered_at.isoformat() for r in obj.receipts.all() if r.delivered_at), None)


    def get_reactions(self, obj):
        if self.context.get("fresh"):
            return []
        return [
            {"emoji": reaction.emoji, "user_id": reaction.user_id}
            for reaction in obj.reactions.all()
        ]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if instance.deleted_for_everyone:
            data.update(content="", reactions=[], reply_to=None, forwarded=False, edited_at=None)
        return data

    class Meta:
        model = Message
        fields = [
            "id",
            "conversation",
            "sender",
            "content",
            "client_id",
            "is_read",
            "message_type",
            "call_duration",
            "created_at",
            "reply_to",
            "forwarded", "read_at", "delivered_at",
            "edited_at",
            "deleted_for_everyone",
            "reactions",
        ]


class ConversationSerializer(serializers.ModelSerializer):

    participants = UserSerializer(many=True, read_only=True)

    last_message = serializers.SerializerMethodField()
    unread_count = serializers.IntegerField(read_only=True)
    is_muted = serializers.BooleanField(read_only=True)

    class Meta:
        model = Conversation
        fields = [
            "id",
            "participants",
            "created_at",
            "updated_at",
            "last_message", "unread_count", "is_muted",
        ]

    def get_last_message(self, obj):
        if hasattr(obj, "visible_messages"):
            return MessageSerializer(obj.visible_messages[0]).data if obj.visible_messages else None
        user = self.context.get("user")
        if not user:
            return None
        message = obj.messages.exclude(hidden_for_users__user=user).order_by("-id").first()

        if not message:
            return None

        return MessageSerializer(message).data
