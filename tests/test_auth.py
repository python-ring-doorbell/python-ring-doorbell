"""Tests for Ring authentication and transport errors."""

import asyncio
from time import time

import pytest
from aiohttp import ClientPayloadError
from aioresponses import aioresponses
from ring_doorbell import (
    Auth,
    AuthenticationError,
    Requires2FAError,
    RingError,
    RingTimeout,
)
from ring_doorbell.const import OAuth

from .conftest import load_fixture_as_dict

URL = "https://api.ring.com/test"


@pytest.fixture(name="aioresponses_mock")
def mock_http():
    with aioresponses() as mock:
        yield mock


@pytest.mark.parametrize("status", [429, 503])
async def test_transient_token_endpoint_errors(aioresponses_mock, status):
    auth = Auth("test", load_fixture_as_dict("ring_oauth.json"))
    aioresponses_mock.post(
        OAuth.ENDPOINT, status=status, body="Unavailable", repeat=True
    )
    try:
        for operation in (
            auth.async_fetch_token("user", "password"),
            auth.async_refresh_tokens(),
        ):
            with pytest.raises(RingError) as exc_info:
                await operation
            assert not isinstance(
                exc_info.value, AuthenticationError | Requires2FAError
            )
    finally:
        await auth.async_close()


async def test_two_factor_challenge(aioresponses_mock):
    aioresponses_mock.post(OAuth.ENDPOINT, status=412)
    auth = Auth("test")
    try:
        with pytest.raises(Requires2FAError):
            await auth.async_fetch_token("user", "password")
    finally:
        await auth.async_close()


async def test_concurrent_queries_share_refresh(aioresponses_mock):
    token = load_fixture_as_dict("ring_oauth.json")
    updates = []
    auth = Auth("test", dict(token, expires_at=time() - 10), updates.append)
    aioresponses_mock.post(OAuth.ENDPOINT, payload=token)
    aioresponses_mock.get(URL, status=200, repeat=True)
    try:
        replies = await asyncio.gather(*(auth.async_query(URL) for _ in range(5)))
        assert all(r.status_code == 200 for r in replies)
        assert len(updates) == 1
    finally:
        await auth.async_close()


async def test_unauthorized_query_retries_once(aioresponses_mock):
    token = load_fixture_as_dict("ring_oauth.json")
    auth = Auth("test", dict(token, expires_at=time() + 3600))
    aioresponses_mock.get(URL, status=401)
    aioresponses_mock.post(OAuth.ENDPOINT, payload=token)
    aioresponses_mock.get(URL, payload={"ok": True})
    try:
        assert (await auth.async_query(URL)).json() == {"ok": True}
    finally:
        await auth.async_close()


@pytest.mark.parametrize(
    ("failure", "expected"),
    [(TimeoutError(), RingTimeout), (ClientPayloadError(), RingError)],
)
async def test_body_read_errors(aioresponses_mock, mocker, failure, expected):
    auth = Auth(
        "test", dict(load_fixture_as_dict("ring_oauth.json"), expires_at=time() + 3600)
    )
    aioresponses_mock.get(URL, status=200)
    mocker.patch("aiohttp.ClientResponse.read", side_effect=failure)
    try:
        with pytest.raises(expected) as exc_info:
            await auth.async_query(URL)
        assert exc_info.value.__cause__ is failure
    finally:
        await auth.async_close()
