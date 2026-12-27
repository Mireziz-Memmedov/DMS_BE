import asyncio
import time
from urllib.parse import parse_qs

from django.conf import settings
from django.contrib.auth import get_user_model
from rest_framework_simplejwt.tokens import AccessToken
from rest_framework_simplejwt.exceptions import TokenError


class JWTAuthMiddleware:
    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        token = next((p[9:] for p in scope.get("subprotocols", []) if p.startswith("dms-auth.")), None)
        if not token and settings.ALLOW_LEGACY_WS_QUERY:
            token = parse_qs(scope["query_string"].decode(errors="ignore")).get("token", [None])[0]
        try:
            if not token or len(token) > 4096:
                raise ValueError
            claims = AccessToken(token)
            user = await get_user_model().objects.aget(pk=claims["user_id"], is_active=True)
        except (TokenError, ValueError, KeyError, get_user_model().DoesNotExist):
            await receive()
            await send({"type":"websocket.close","code":4401})
            return
        allowance, last = 90, time.monotonic()

        async def limited():
            nonlocal last, allowance
            remaining = claims["exp"] - time.time()
            try:
                event = await asyncio.wait_for(receive(), timeout=max(0,remaining))
            except asyncio.TimeoutError:
                code = 4401
            else:
                if event["type"] != "websocket.receive":
                    return event
                now = time.monotonic()
                allowance = min(90, allowance + (now-last)*10) - 1
                last = now
                if allowance >= 0 and isinstance(event.get("text"),str) and len(event["text"]) <= 65536:
                    return event
                code = 4408
            await send({"type":"websocket.close","code":code})
            return {"type":"websocket.disconnect","code":code}
        await self.inner(dict(scope, user=user, sid=claims.get("sid")), limited, send)
