import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from bridge.domain import Fault
from bridge.frame_preview import CAPACITY, TTL, FramePreviews


class FrameLink(unittest.IsolatedAsyncioTestCase):
    async def test_link_expires_and_checks_grant_for_each_fetch(self):
        issuer = SimpleNamespace(
            issuer="https://example.org",
            load_access_token=AsyncMock(return_value=SimpleNamespace(subject="actor")),
        )
        authorized = Mock(return_value=True)
        cache = FramePreviews(issuer)

        def issue():
            info = cache.add("actor", "bearer", b"image", authorized)
            self.assertEqual(info["expires_in_seconds"], 1800)
            self.assertIn("clickable", info["preview_note"])
            return SimpleNamespace(
                path_params={"key": info["preview_url"].split("/")[-1][:-4]}
            )

        request = issue()
        response = await cache.serve(request)
        self.assertEqual(response.body, b"image")
        self.assertIn("no-store", response.headers["cache-control"])
        cache.items[request.path_params["key"]].expires = 0
        self.assertEqual((await cache.serve(request)).status_code, 404)
        request = issue()
        authorized.side_effect = Fault("unavailable", "revoked")
        self.assertEqual((await cache.serve(request)).status_code, 404)
        authorized.side_effect = None
        request = issue()
        issuer.load_access_token.return_value = None
        self.assertEqual((await cache.serve(request)).status_code, 404)

    async def test_capacity_evicts_oldest_preview(self):
        issuer = SimpleNamespace(
            issuer="https://example.org",
            load_access_token=AsyncMock(return_value=SimpleNamespace(subject="actor")),
        )
        cache = FramePreviews(issuer)
        for count in range(CAPACITY + 1):
            info = cache.add("actor", "bearer", bytes([count]), lambda: True)
            self.assertEqual(info["expires_in_seconds"], TTL)
            if count == 0:
                first = info["preview_url"].split("/")[-1][:-4]
        self.assertEqual(len(cache.items), 64)
        self.assertEqual(
            (
                await cache.serve(SimpleNamespace(path_params={"key": first}))
            ).status_code,
            404,
        )
