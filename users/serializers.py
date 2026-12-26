from django.utils import timezone
from rest_framework import serializers
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer
from .models import User, Conversation, Message, MessageReaction


class LoginSerializer(TokenObtainPairSerializer):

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
    delivery_status = serializers.SerializerMethodField()
    reactions = serializers.SerializerMethodField()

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
            "deleted_for_everyone",
            "delivery_status",
            "reactions",
        ]

    def get_delivery_status(self, obj):
        request = self.context.get("request")
        user = getattr(request, "user", None)

        if not user or not user.is_authenticated:
            return "sent"

        receipts = list(obj.receipts.all())
        if obj.sender_id == user.id:
            if not receipts:
                return "read"
            if all(receipt.read_at for receipt in receipts):
                return "read"
            if all(receipt.delivered_at for receipt in receipts):
                return "delivered"
            return "sent"

        receipt = next((item for item in receipts if item.user_id == user.id), None)
        if receipt and receipt.read_at:
            return "read"
        if receipt and receipt.delivered_at:
            return "delivered"
        return "sent"

    def get_reactions(self, obj):
        request = self.context.get("request")
        user_id = getattr(getattr(request, "user", None), "id", None)
        result = []
        for emoji in obj.reactions.values_list("emoji", flat=True).distinct():
            reactions = obj.reactions.filter(emoji=emoji)
            result.append(
                {
                    "emoji": emoji,
                    "count": reactions.count(),
                    "reacted_by_me": bool(
                        user_id and reactions.filter(user_id=user_id).exists()
                    ),
                }
            )
        return result


class ConversationSerializer(serializers.ModelSerializer):

    participants = UserSerializer(many=True, read_only=True)

    last_message = serializers.SerializerMethodField()
    is_muted = serializers.SerializerMethodField()

    class Meta:
        model = Conversation
        fields = [
            "id",
            "participants",
            "created_at",
            "updated_at",
            "last_message",
            "is_muted",
        ]

    def get_is_muted(self, obj):
        request = self.context.get("request")
        if not request or not request.user.is_authenticated:
            return False
        state = obj.user_states.filter(user=request.user).only("is_muted").first()
        return bool(state and state.is_muted)

    def get_last_message(self, obj):
        request = self.context.get("request")
        messages = obj.messages.all()
        if request and request.user.is_authenticated:
            messages = messages.exclude(hidden_for_users__user=request.user)
        message = messages.order_by("-created_at", "-id").first()

        if not message:
            return None

        return MessageSerializer(message, context=self.context).data
