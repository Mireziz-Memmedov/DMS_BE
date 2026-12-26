from channels.db import database_sync_to_async
from channels.middleware import BaseMiddleware
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from rest_framework_simplejwt.tokens import AccessToken


User = get_user_model()


class JWTAuthMiddleware(BaseMiddleware):

    async def __call__(self, scope, receive, send):

        subprotocols = scope.get("subprotocols", [])
        token = subprotocols[1] if len(subprotocols) == 2 and subprotocols[0] == "jwt" else None

        scope["user"] = await self.get_user(token)

        return await super().__call__(
            scope,
            receive,
            send
        )


    @database_sync_to_async
    def get_user(self, token):

        if not token:
            return AnonymousUser()

        try:

            access_token = AccessToken(token)

            user_id = access_token["user_id"]

            return User.objects.get(
                id=user_id
            )

        except Exception:

            return AnonymousUser()
