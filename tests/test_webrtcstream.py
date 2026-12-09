"""Tests for Ring Live View signaling."""

import asyncio
import json
from unittest.mock import MagicMock

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
from aioresponses import aioresponses
from ring_doorbell import Auth, Ring, RingError
from ring_doorbell.webrtcstream import RingWebRtcMessage, RingWebRtcStream


@pytest.fixture(name="aioresponses_mock")
def local_http():
    with aioresponses(passthrough=["http://127.0.0.1"]) as mock:
        yield mock


@pytest.mark.allow_hosts(["127.0.0.1"])
async def test_live_view_signaling(mocker):
    received = asyncio.Queue()

    async def signals(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await received.put((request.headers["User-Agent"], request.query["token"]))
        await received.put(await ws.receive_json())
        await ws.send_json(
            {"method": "session_created", "body": {"session_id": "test"}}
        )
        await ws.send_json({"method": "sdp", "body": {"sdp": "answer"}})
        ice = {"method": "ice", "body": {"ice": "remote", "mlineindex": 1}}
        await ws.send_bytes(json.dumps(ice).encode())
        await received.put(await ws.receive_json())
        await received.put(await ws.receive_json())
        await ws.send_json(
            {"method": "close", "body": {"reason": {"code": "done", "text": "ended"}}}
        )
        await ws.close()
        return ws

    app = web.Application()
    app.router.add_get("/ws", signals)
    async with TestServer(app) as server, ClientSession() as session:
        ring = Ring(Auth("test", http_client_session=session))
        mocker.patch.object(
            ring,
            "async_query",
            return_value=mocker.Mock(json=lambda: {"ticket": "ticket"}),
        )
        endpoint = str(server.make_url("/ws")) + "?client={0}&token={1}"
        mocker.patch(
            "ring_doorbell.webrtcstream.RTC_STREAMING_WEB_SOCKET_ENDPOINT", endpoint
        )
        messages = asyncio.Queue()
        stream = RingWebRtcStream(ring, 123, on_message_callback=messages.put_nowait)
        try:
            async with asyncio.timeout(5):
                await stream.generate("offer")
                assert await received.get() == ("android:com.ringapp", "ticket")
                offer = await received.get()
                assert offer["method"] == "live_view"
                assert offer["body"]["sdp"] == "offer"
                assert await messages.get() == RingWebRtcMessage(answer="answer")
                assert await messages.get() == RingWebRtcMessage(
                    candidate="remote", sdp_m_line_index=1
                )
                assert (await received.get())["method"] == "activate_session"
                await stream.on_ice_candidate("local", 0)
                assert await received.get() == {
                    "method": "ice",
                    "dialog_id": offer["dialog_id"],
                    "body": {
                        "doorbot_id": 123,
                        "session_id": "test",
                        "ice": "local",
                        "mlineindex": 0,
                    },
                }
                assert await messages.get() == RingWebRtcMessage(
                    error_code="done", error_message="ended"
                )
        finally:
            await stream.close()
        assert not session.closed

        mocker.patch(
            "ring_doorbell.webrtcstream.RTC_STREAMING_WEB_SOCKET_ENDPOINT",
            str(server.make_url("/missing")),
        )
        with pytest.raises(RingError, match="Error generating RTC stream"):
            await stream.generate("offer")
        assert not session.closed


async def test_session_created_without_session_id_is_ignored(caplog):
    """Test malformed session-created messages do not break the stream."""
    stream = RingWebRtcStream(MagicMock(), 123)

    await stream.handle_message('{"method":"session_created","body":{}}')

    assert stream.session_id is None
    assert "without session_id" in caplog.text
    await stream.handle_message(
        '{"method":"session_created","body":{"session_id":"active"}}'
    )
    assert stream.session_id == "active"


async def test_close_from_reader_does_not_await_itself():
    """Test closing from the reader task does not await the same task."""
    stream = RingWebRtcStream(MagicMock(), 123)
    stream.read_task = asyncio.current_task()

    await stream._close(closed_by_self=False)

    assert stream.read_task is None
    assert stream.is_alive is False
