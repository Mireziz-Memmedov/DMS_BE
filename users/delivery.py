"""Shared commit boundary for REST and WebSocket text sends."""
from django.db import IntegrityError, transaction

from .models import Conversation, ConversationState, Message


class Rejected(Exception):
    def __init__(self, status):
        self.status = status


@transaction.atomic
def persist_text(user, conversation_id, content, client_id, reply_to_id):
    # Serialize inserts within a room. A catch-up cursor must never advance
    # past a lower id that still hasn't committed.
    conversation = Conversation.objects.select_for_update(of=("self",)).filter(
        pk=conversation_id, participants=user, participants__is_active=True
    ).first()
    if not conversation:
        raise Rejected(404)

    def replay():
        existing = Message.objects.filter(
            client_id=client_id, conversation=conversation, sender=user,
        ).exclude(hidden_for_users__user=user).select_related("sender").prefetch_related(
            "receipts", "reactions"
        ).first()
        if not existing:
            raise Rejected(409)
        return existing, False

    if client_id and Message.objects.filter(client_id=client_id).exists():
        return replay()
    if reply_to_id is not None and not Message.objects.filter(
        pk=reply_to_id, conversation=conversation, deleted_for_everyone=False
    ).exclude(hidden_for_users__user=user).exists():
        raise Rejected(404)
    try:
        with transaction.atomic():
            message = Message.objects.create(
                conversation=conversation, sender=user, content=content,
                client_id=client_id, reply_to_id=reply_to_id,
            )
    except IntegrityError:
        if client_id and Message.objects.filter(client_id=client_id).exists():
            return replay()
        raise
    ConversationState.objects.filter(conversation=conversation, is_hidden=True).update(is_hidden=False)
    conversation.save(update_fields=["updated_at"])
    return message, True
