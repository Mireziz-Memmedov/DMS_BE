from django.urls import path

from . import views
from .views import LoginView

from rest_framework_simplejwt.views import TokenRefreshView

urlpatterns = [
    path("login/", LoginView.as_view(), name="login"),
    path("token/refresh/", TokenRefreshView.as_view(), name="token_refresh"),
    path("employees/", views.employees, name="employees"),
    path("push/config/", views.push_config, name="push_config"),
    path("push/devices/", views.register_push_device, name="register_push_device"),
    path(
        "push/devices/<str:device_id>/",
        views.unregister_push_device,
        name="unregister_push_device",
    ),
    path("notification-preferences/", views.notification_preferences, name="notification_preferences"),
    path("turn-credentials/", views.turn_credentials, name="turn_credentials"),
    path("conversations/", views.conversations, name="conversations"),
    path(
        "conversations/create/", views.create_conversation, name="create_conversation"
    ),
    path(
        "conversations/<int:conversation_id>/messages/", views.messages, name="messages"
    ),
    path(
        "conversations/<int:conversation_id>/messages/create/",
        views.create_message,
        name="create_message",
    ),
    path(
        "conversations/<int:conversation_id>/messages/read/",
        views.mark_messages_read,
        name="mark_messages_read",
    ),
    path(
        "conversations/<int:conversation_id>/messages/<int:message_id>/reaction/",
        views.toggle_message_reaction,
        name="toggle_message_reaction",
    ),
    path(
        "conversations/<int:conversation_id>/messages/<int:message_id>/hide/",
        views.hide_message_for_me,
        name="hide_message_for_me",
    ),
    path(
        "conversations/<int:conversation_id>/messages/<int:message_id>/delete-everyone/",
        views.delete_message_for_everyone,
        name="delete_message_for_everyone",
    ),
    path(
        "conversations/<int:conversation_id>/hide/",
        views.hide_conversation,
        name="hide_conversation",
    ),
    path(
        "conversations/<int:conversation_id>/mute/",
        views.mute_conversation,
        name="mute_conversation",
    ),
    path(
        "conversations/<int:conversation_id>/calls/create/",
        views.create_call,
        name="create_call",
    ),
]
