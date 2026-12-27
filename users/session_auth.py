"""Bind each access token to the refresh session that issued it."""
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


class SessionSocket:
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

    async def unsubscribe_session(self):
        if hasattr(self, "session_group"):
            await self.channel_layer.group_discard(self.session_group, self.channel_name)

    async def session_ended(self, event):
        await self.close(code=4401)
