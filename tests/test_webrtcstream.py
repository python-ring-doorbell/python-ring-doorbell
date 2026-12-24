"""Tests for Ring Live View signaling."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
from aioresponses import aioresponses
from ring_doorbell import Auth, AuthenticationError, Ring, RingError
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
        stream = RingWebRtcStream(ring, 123)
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


def test_sdp_directions_across_media_sections():
    stream = RingWebRtcStream(MagicMock(), 1)
    stream.sdp_offer = (
        "v=0\r\nm=audio 9 RTP/AVP 0\r\na=recvonly\r\n"
        "m=video 9 RTP/AVP 96\r\na=recvonly\r\n"
    )
    stream.sdp = stream.sdp_offer.replace("recvonly", "sendrecv")
    stream.force_correct_sdp_answer()
    assert stream.sdp == stream.sdp_offer.replace("recvonly", "sendonly")


async def test_stream_ticket_preserves_authentication_errors(mocker):
    ring = Ring(Auth("test"))
    ring.devices_data = {"doorbots": {1: {"id": 1}}}
    mocker.patch.object(ring, "async_query", side_effect=AuthenticationError())
    with pytest.raises(AuthenticationError):
        await (
            ring.devices()
            .doorbells[0]
            .generate_async_webrtc_stream("offer", "session", lambda _: None)
        )


@pytest.mark.allow_hosts(["127.0.0.1"])
async def test_socket_close_without_ring_close_message(mocker):
    ring = Ring(Auth("test"))
    ring.devices_data = {"doorbots": {1: {"id": 1}}}
    messages = asyncio.Queue()

    async def signal(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.receive_json()
        await ws.send_json({"body": {}})
        await ws.send_json({"method": "sdp", "body": {"sdp": "answer"}})
        await ws.receive_json()
        await ws.close()
        return ws

    app = web.Application()
    app.router.add_get("/ws", signal)
    async with TestServer(app) as server:
        mocker.patch(
            "ring_doorbell.webrtcstream.RTC_STREAMING_WEB_SOCKET_ENDPOINT",
            str(server.make_url("/ws")),
        )
        mocker.patch.object(
            ring,
            "async_query",
            return_value=mocker.Mock(json=lambda: {"ticket": "ticket"}),
        )
        device = ring.devices().doorbells[0]
        async with asyncio.timeout(5):
            await device.generate_async_webrtc_stream(
                "offer", "session", messages.put_nowait
            )
            assert (await messages.get()).answer == "answer"
            assert (await messages.get()).error_code == "connection_closed"
        assert "session" not in device._webrtc_streams
    await ring.auth.async_close()


async def test_sdp_wait_timeout_is_ring_error(mocker):
    stream = RingWebRtcStream(MagicMock(), 1)
    mocker.patch.object(stream, "_generate")
    mocker.patch("ring_doorbell.webrtcstream.SDP_ANSWER_TIMEOUT", 0)
    with pytest.raises(RingError, match="Unable to generate RTC stream in time"):
        await stream.generate("offer")
    assert not stream.is_alive


async def test_camera_connected_notification_after_close_is_ignored():
    """Test a camera_connected notification does not send once the socket is gone."""
    stream = RingWebRtcStream(MagicMock(), 123)
    stream.dialog_id = "dialog"
    stream.is_alive = False
    stream.websocket = None

    await stream.handle_message(
        '{"method": "notification", "body": {"text": "camera_connected"}}'
    )

    assert stream.websocket is None


async def test_camera_connected_notification_sends_camera_options():
    """Test a camera_connected notification still sends when the stream is alive."""
    stream = RingWebRtcStream(MagicMock(), 123)
    stream.dialog_id = "dialog"
    stream.websocket = MagicMock()
    stream.websocket.send_json = AsyncMock()

    await stream.handle_message(
        '{"method": "notification", "body": {"text": "camera_connected"}}'
    )

    stream.websocket.send_json.assert_awaited_once()
    sent = stream.websocket.send_json.await_args.args[0]
    assert sent["method"] == "camera_options"
    assert sent["body"]["stealth_mode"] is False
