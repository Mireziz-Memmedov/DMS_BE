"""Bind each access token to the refresh session that issued it."""
import logging
from contextlib import suppress

from autobahn.exception import Disconnected
from channels.db import aclose_old_connections
from redis.exceptions import RedisError
from rest_framework.exceptions import AuthenticationFailed, ParseError
from rest_framework.parsers import JSONParser
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken


class ObjectParser(JSONParser):
    def parse(self, *args, **kwargs):
        data = super().parse(*args, **kwargs)
        if not isinstance(data, dict):
            raise ParseError("JSON object required.")
        return data


class SessionAuthentication(JWTAuthentication):
    def get_user(self, validated_token):
        sid = validated_token.get("sid")
        if sid and BlacklistedToken.objects.filter(token__jti=sid).exists():
            raise AuthenticationFailed("Session ended.")
        return super().get_user(validated_token)


logger = logging.getLogger(__name__)


class SessionSocket:
    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
            return
        except Disconnected:
            # Daphne can lose the transport between a receive and its pong.
            code = 1006
        except RedisError as exc:
            # This also covers the background channel-layer receive task.
            # Do not accept an unsubscribed socket or expose connection details.
            logger.warning("WebSocket channel unavailable (%s)", type(exc).__name__)
            code = 1013
            with suppress(Disconnected, OSError):
                await send({"type": "websocket.close", "code": code})
        try:
            await self.disconnect(code)
        finally:
            await aclose_old_connections()

    async def subscribe_session(self):
        sid = self.scope.get("sid")
        if not sid:
            return True
        self.session_group = "session." + sid
        await self.channel_layer.group_add(self.session_group, self.channel_name)
        if await BlacklistedToken.objects.filter(token__jti=sid).aexists():
            await self.close(code=4401)
            return False
        return True

    async def leave_groups(self, code, group):
        if code not in (1000, 1001):
            logger.warning("%s disconnected code=%s", type(self).__name__, code)
        for name in (getattr(self, "session_group", None), group):
            if name:
                try:
                    await self.channel_layer.group_discard(name, self.channel_name)
                except (RedisError, OSError):
                    logger.warning("Redis group cleanup unavailable for %s", type(self).__name__)

    async def session_ended(self, event):
        await self.close(code=4401)
