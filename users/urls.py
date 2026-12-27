from django.urls import path

from . import views
from .views import LoginView

from rest_framework_simplejwt.views import TokenRefreshView, TokenBlacklistView


class LogoutView(TokenBlacklistView):
    def post(self, request, *args, **kwargs):
        from rest_framework_simplejwt.tokens import RefreshToken
        from rest_framework_simplejwt.exceptions import TokenError
        from .models import PushDevice
        try:
            token = RefreshToken(request.data.get("refresh") or "")
        except (TokenError,TypeError):
            return super().post(request,*args,**kwargs)
        PushDevice.objects.filter(user_id=token["user_id"],device_id=request.data.get("device_id")).update(is_enabled=False)
        response = super().post(request, *args, **kwargs)
        if response.status_code == 200 and token.get("sid"):
            from channels.layers import get_channel_layer
            from asgiref.sync import async_to_sync
            async_to_sync(get_channel_layer().group_send)(
                "session." + token["sid"], {"type": "session.ended"}
            )
        return response


class RefreshView(TokenRefreshView):
    throttle_scope = "refresh"


urlpatterns = [
    path("login/", LoginView.as_view(), name="login"),
    path("token/refresh/", RefreshView.as_view(), name="token_refresh"),
    path("logout/", LogoutView.as_view(), name="logout"),
    path("push/config/", views.push_config),
    path("push/devices/", views.register_push_device),
    path("push/devices/<str:device_id>/", views.unregister_push_device),
    path("notification-preferences/", views.notification_preferences),
    path("conversations/<int:conversation_id>/mute/", views.mute_conversation),
    path("employees/", views.employees, name="employees"),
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
        "conversations/<int:conversation_id>/calls/create/",
        views.create_call,
        name="create_call",
    ),
    path("messages/<int:message_id>/edit/", views.edit_message, name="edit_message"),
    path("messages/<int:message_id>/delete/", views.delete_message, name="delete_message"),
    path("messages/<int:message_id>/reactions/", views.react_to_message, name="react_to_message"),
    path("messages/<int:message_id>/forward/", views.forward_message, name="forward_message"),
    path("conversations/<int:conversation_id>/hide/", views.hide_conversation, name="hide_conversation"),
    path("conversations/<int:conversation_id>/read/", views.mark_messages_read, name="mark_messages_read"),
]
