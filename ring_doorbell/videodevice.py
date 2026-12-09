"""WebRTC live-stream support shared by Ring devices that offer live view."""

from __future__ import annotations

import asyncio
import time
from contextlib import suppress
from typing import TYPE_CHECKING

import aiofiles
from typing_extensions import deprecated

from ring_doorbell.const import (
    API_URI_SNAPSHOT,
    ICE_SERVERS,
    SNAPSHOT_ENDPOINT,
    SNAPSHOT_TIMESTAMP_ENDPOINT,
    TAKE_SNAPSHOT_ENDPOINT,
)
from ring_doorbell.exceptions import RingError
from ring_doorbell.generic import RingGeneric
from ring_doorbell.webrtcstream import RingWebRtcMessageCallback, RingWebRtcStream

if TYPE_CHECKING:
    from ring_doorbell.ring import Ring


class RingVideoDevice(RingGeneric):
    """Snapshot and Live View support for Ring video devices."""

    def __init__(self, ring: Ring, device_api_id: int) -> None:
        """Track Live View sessions for this device."""
        super().__init__(ring, device_api_id)
        self._webrtc_streams: dict[str, RingWebRtcStream] = {}

    @deprecated("Use async_take_snapshot() instead")
    async def async_get_snapshot(
        self, retries: int = 3, delay: int = 1, filename: str | None = None
    ) -> bytes | None:
        """Take a snapshot and download it."""
        url = SNAPSHOT_TIMESTAMP_ENDPOINT
        payload = {"doorbot_ids": [self._attrs.get("id")]}
        await self._ring.async_query(url, method="POST", json=payload)
        request_time = time.time()
        for _ in range(retries):
            await asyncio.sleep(delay)
            resp = await self._ring.async_query(url, method="POST", json=payload)
            response = resp.json()
            timestamps = response.get("timestamps") or []
            timestamp = timestamps[0].get("timestamp") if timestamps else None
            if timestamp is not None and timestamp / 1000 > request_time:
                resp = await self._ring.async_query(
                    SNAPSHOT_ENDPOINT.format(self._attrs.get("id"))
                )
                snapshot = resp.content
                if filename:
                    async with aiofiles.open(filename, "wb") as jpg:
                        await jpg.write(snapshot)
                    return None
                return snapshot
        return None

    async def async_take_snapshot(
        self, max_age: int = 30, max_wait: int = 10, filename: str | None = None
    ) -> bytes | None:
        """
        Take a snapshot and download it.

        If a snapshot already exists which is less that max_age seconds old, it will
        be returned immediately. Otherwise, we'll wait at most max_wait seconds for
        a fresh one before giving up. A 404 response from this method typically
        indicates a server-side timeout (try increasing max_wait).
        """
        request_time_s = time.time()
        oldest_ms = int((request_time_s - max_age) * 1000)

        params = {
            "after-ms": oldest_ms,
            "max-wait-ms": max_wait * 1000,
            "extras": "force",
        }

        resp = await self._ring.async_query(
            TAKE_SNAPSHOT_ENDPOINT.format(self._attrs.get("id")),
            extra_params=params,
            base_uri=API_URI_SNAPSHOT,
            timeout=max_wait + 1,
        )

        snapshot = resp.content
        if filename:
            async with aiofiles.open(filename, "wb") as jpg:
                await jpg.write(snapshot)
            return None
        return snapshot

    async def generate_webrtc_stream(
        self, sdp_offer: str, *, keep_alive_timeout: int | None = 30
    ) -> str:
        """Generate the rtc stream."""
        if not (session_id := RingWebRtcStream.get_sdp_session_id(sdp_offer)):
            msg = "Unable to extract the session id from the stream offer."
            raise RingError(msg)
        answer = await self._generate_stream(
            sdp_offer, session_id, None, keep_alive_timeout
        )
        assert answer  # noqa: S101
        return answer

    async def generate_async_webrtc_stream(
        self,
        sdp_offer: str,
        session_id: str,
        on_message_callback: RingWebRtcMessageCallback,
        *,
        keep_alive_timeout: int | None = 60 * 5,
    ) -> None:
        """Generate the rtc stream. Will callback with answers and ICE candidates."""
        await self._generate_stream(
            sdp_offer, session_id, on_message_callback, keep_alive_timeout
        )

    async def _generate_stream(
        self,
        offer: str,
        session_id: str,
        callback: RingWebRtcMessageCallback | None,
        timeout: int | None,
    ) -> str | None:
        async def forget_stream() -> None:
            if self._webrtc_streams.get(session_id) is stream:
                del self._webrtc_streams[session_id]

        stream = RingWebRtcStream(
            self._ring,
            self.device_api_id,
            on_message_callback=callback,
            keep_alive_timeout=timeout,
            on_close_callback=forget_stream,
        )
        previous = self._webrtc_streams.get(session_id)
        self._webrtc_streams[session_id] = stream
        try:
            if previous:
                await previous.close()
            return await stream.generate(offer)
        except BaseException:
            await forget_stream()
            with suppress(Exception):
                await stream.close()
            raise

    async def on_webrtc_candidate(
        self, session_id: str, candidate: str, multi_line_index: int
    ) -> None:
        """Send an ICE candidate."""
        if stream := self._webrtc_streams.get(session_id):
            await stream.on_ice_candidate(candidate, multi_line_index)

    async def close_webrtc_stream(self, session_id: str) -> None:
        """Close the rtc stream."""
        stream = self._webrtc_streams.pop(session_id, None)
        if stream:
            await stream.close()

    def sync_close_webrtc_stream(self, session_id: str) -> None:
        """Close the rtc stream."""
        stream = self._webrtc_streams.pop(session_id, None)
        if stream:
            stream.sync_close()

    async def keep_alive_webrtc_stream(self, sdp_session_id: str) -> None:
        """Keep alive the rtc stream."""
        stream = self._webrtc_streams.get(sdp_session_id, None)
        if stream:
            await stream.keep_alive()

    def get_ice_servers(self) -> list[str]:
        """Return the ICE servers."""
        return ICE_SERVERS
