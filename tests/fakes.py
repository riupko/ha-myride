"""Fakes for the HTTP boundary: an aiohttp session whose responses the test chooses."""
from unittest.mock import MagicMock

import aiohttp
import jwt


def make_id_token(groups):
    """A test ID token (HS256, not signed by Cognito) carrying the given cognito:groups (districts)."""
    payload = {"cognito:groups": groups, "exp": 1999999999, "username": "test_user"}
    return jwt.encode(payload, "secret-long-enough-for-jwt-recommendations-32bytes", algorithm="HS256")


class FakeResponse:
    """An aiohttp response usable as `async with session.post(...) as resp`."""

    def __init__(self, status, json_data=None, text_data=""):
        self.status = status
        self._json_data = json_data or {}
        self._text_data = text_data

    async def json(self, *args, **kwargs):
        return self._json_data

    async def text(self):
        return self._text_data

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        pass


def fake_session(post_response=None, get_response=None):
    """A ClientSession whose post/get return the given responses."""
    session = MagicMock(spec=aiohttp.ClientSession)
    session.closed = False
    session.post.return_value = post_response
    session.get.return_value = get_response
    return session


def token_response(districts=("district-123",)):
    """A successful token endpoint response for an account linked to the given districts."""
    return FakeResponse(
        status=200,
        json_data={
            "access_token": "mock-access-token",
            "id_token": make_id_token(list(districts)),
            "refresh_token": "mock-refresh-token",
        },
    )
