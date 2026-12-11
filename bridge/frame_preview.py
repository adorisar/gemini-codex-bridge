"""Short-lived, revocable links to a single rendered frame."""

import asyncio
import secrets
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass

from starlette.responses import Response

from .domain import Fault

TTL = 1800
CAPACITY = 64
NOTE = (
    "If Gemini web does not receive image pixels, include the full preview_url as a "
    "clickable Markdown link. The Chrome extension can attach the image to this chat. "
    "Wait for the attachment before making visual claims."
)
HEADERS = {
    "Cache-Control": "private, no-store",
    "X-Robots-Tag": "noindex, nofollow",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


@dataclass
class Preview:
    expires: float
    actor: str
    token: str
    jpeg: bytes
    authorized: Callable[[], bool]


class FramePreviews:
    def __init__(self, issuer):
        self.issuer = issuer
        self.items = OrderedDict()

    def add(self, actor, token, jpeg, authorized):
        now = time.monotonic()
        while self.items and (
            len(self.items) >= CAPACITY
            or next(iter(self.items.values())).expires <= now
        ):
            self.items.popitem(last=False)
        key = secrets.token_urlsafe(24)
        self.items[key] = Preview(now + TTL, actor, token, jpeg, authorized)
        return {
            "preview_url": f"{self.issuer.issuer}/preview/{key}.jpg",
            "expires_in_seconds": TTL,
            "preview_note": NOTE,
        }

    async def serve(self, request):
        key = request.path_params["key"]
        item = self.items.get(key)
        if item and item.expires > time.monotonic():
            token = await self.issuer.load_access_token(item.token)
            try:
                if (
                    token
                    and token.subject == item.actor
                    and await asyncio.to_thread(item.authorized)
                    and self.items.get(key) is item
                    and item.expires > time.monotonic()
                ):
                    return Response(item.jpeg, media_type="image/jpeg", headers=HEADERS)
            except Fault:
                pass
        self.items.pop(key, None)
        return Response(status_code=404, headers=HEADERS)
