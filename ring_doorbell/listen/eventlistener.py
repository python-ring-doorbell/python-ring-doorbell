"""Module for listening to firebase cloud messages and updating dings."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from async_timeout import timeout as asyncio_timeout
from firebase_messaging import FcmPushClientRunState, FcmRegisterConfig

from ring_doorbell.const import (
    API_URI,
    API_VERSION,
    DEFAULT_LISTEN_EVENT_EXPIRES_IN,
    FCM_API_KEY,
    FCM_APP_ID,
    FCM_PROJECT_ID,
    FCM_RING_SENDER_ID,
    KIND_DING,
    KIND_INTERCOM_UNLOCK,
    KIND_MOTION,
    PUSH_ACTION_DING,
    PUSH_ACTION_MOTION,
    PUSH_NOTIFICATION_KINDS,
    SUBSCRIPTION_ENDPOINT,
)
from ring_doorbell.event import RingEvent, RingEventKey
from ring_doorbell.exceptions import RingError
from ring_doorbell.util import parse_datetime

from .fcmclient import RingFcmPushClient
from .listenerconfig import RingEventListenerConfig

if TYPE_CHECKING:
    from ring_doorbell.ring import Ring

_logger = logging.getLogger(__name__)

OnNotificationCallable = Callable[[RingEvent], None]
CredentialsUpdatedCallable = Callable[[dict[str, Any]], None]


class _RegistrationError(RuntimeError):
    """FCM could not register the push receiver."""


class RingEventListener:
    """Class to connect to firebase cloud messaging."""

    RECEIVER_CHECK_INTERVAL = 60
    SESSION_REFRESH_RETRY_INTERVAL = 300
    SESSION_REFRESH_INTERVAL = 60 * 60 * 12

    def __init__(
        self,
        ring: Ring,
        credentials: dict[str, Any] | None = None,
        credentials_updated_callback: CredentialsUpdatedCallable | None = None,
        *,
        config: RingEventListenerConfig | None = None,
    ) -> None:
        """Initialise the event listener with credentials.

        Provide a callback for when credentials are updated by FCM.
        """
        self._ring = ring

        self._callbacks: dict[int, OnNotificationCallable] = {}
        self.subscribed = False
        self._device_model = self._ring.auth.get_device_model()

        if credentials and credentials.get("fcm", {}) is None:
            _logger.warning("Stored FCM credentials are incomplete, registering again")
            credentials = None
        self._credentials = credentials
        self._credentials_updated_callback = credentials_updated_callback

        self._receiver: RingFcmPushClient | None = None
        self._receiver_start_called = False
        self._lifecycle_lock = asyncio.Lock()
        self._default_callback_id: int | None = None
        self._config: RingEventListenerConfig = (
            config or RingEventListenerConfig.default_config()
        )

        self._subscription_counter = 1
        self._intercom_unlock_counter: dict[int, int] = {}

        self.session_refresh_task: asyncio.Task | None = None
        self.fcm_token: str | None = None

        self._seen_events: set[RingEventKey] = set()

    @property
    def started(self) -> bool:
        """Return whether the listener is running, including during reconnection."""
        return self.session_refresh_task is not None

    @property
    def connected(self) -> bool:
        """Return whether the current push receiver is logged in."""
        return bool(self._receiver and self._receiver.is_started())

    def _credentials_updated_cb(self, creds: dict[str, Any]) -> None:
        self._credentials = creds
        if self._credentials_updated_callback:
            self._credentials_updated_callback(creds)

    async def add_subscription_to_ring(self, token: str) -> None:
        """Add subscription to ring."""
        if not self._ring.session:
            await self._ring.async_create_session()

        session_patch_data = {
            "device": {
                "metadata": {
                    "api_version": API_VERSION,
                    "device_model": self._device_model,
                    "pn_dict_version": "2.0.0",
                    "pn_service": "fcm",
                },
                "os": "android",
                "push_notification_token": token,
            }
        }
        resp = await self._ring.auth.async_query(
            API_URI + SUBSCRIPTION_ENDPOINT,
            method="PATCH",
            json=session_patch_data,
            raise_for_status=False,
        )
        if resp.status_code != 204:
            _logger.error(
                "Unable to checkin to listen service, "
                "response was %s %s, event listener not started",
                resp.status_code,
                resp.text,
            )
            self.subscribed = False
            return

        self.subscribed = True
        # Update devices for the intercom unlock events
        if not self._ring.devices_data:
            await self._ring.async_update_devices()

    def add_notification_callback(self, callback: OnNotificationCallable) -> int:
        """Add a callback to be notified on event."""
        sub_id = self._subscription_counter

        self._callbacks[sub_id] = callback
        self._subscription_counter += 1

        return sub_id

    def remove_notification_callback(self, subscription_id: int) -> None:
        """Remove a notification callback by id."""
        if subscription_id == self._default_callback_id:
            msg = (
                "Cannot remove the default callback for ring-doorbell with value "
                f"{subscription_id}"
            )
            raise RingError(msg)

        if subscription_id not in self._callbacks:
            msg = f"ID {subscription_id} is not a valid callback id"
            raise RingError(msg)

        del self._callbacks[subscription_id]

    async def stop(self) -> None:
        """Stop the listener."""
        async with self._lifecycle_lock:
            if task := self.session_refresh_task:
                self.session_refresh_task = None
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            await self._stop_locked(clear_callbacks=True)

    async def _stop_locked(self, *, clear_callbacks: bool) -> None:
        """Stop the listener while holding the lifecycle lock."""
        receiver = self._receiver
        self._receiver = None

        try:
            if receiver and self._receiver_start_called:
                await receiver.stop()
        finally:
            self._receiver_start_called = False

            if self._default_callback_id is not None:
                self._callbacks.pop(self._default_callback_id, None)
                self._default_callback_id = None
            if clear_callbacks:
                self._callbacks = {}

            self.subscribed = False
            self.fcm_token = None

    async def start(
        self,
        *,
        timeout: int = 10,
    ) -> bool:
        """Start the listener."""
        async with self._lifecycle_lock:
            if self.started:
                return True
            delay = self.RECEIVER_CHECK_INTERVAL
            try:
                if not await self._start_locked(timeout):
                    return False
            except _RegistrationError:
                delay = self.SESSION_REFRESH_RETRY_INTERVAL
                _logger.warning(
                    "FCM registration failed; retrying in %s seconds", delay
                )

            self.session_refresh_task = asyncio.create_task(
                self._periodic_session_refresh(timeout, delay)
            )
            return True

    async def _start_locked(self, timeout: int) -> bool:
        """Start the listener while holding the lifecycle lock."""
        _logger.debug("Starting event listener")
        if self._receiver:
            await self._stop_locked(clear_callbacks=False)

        receiver = self._create_receiver()
        if not await self._checkin_and_subscribe(receiver):
            return False

        # Consumers may read active_alerts() inside their callback.
        self._default_callback_id = self._subscription_counter
        self._subscription_counter += 1
        self._callbacks = {
            self._default_callback_id: self._ring._add_event_to_dings_data,  # noqa: SLF001
            **self._callbacks,
        }
        try:
            async with asyncio_timeout(timeout):
                self._receiver_start_called = True
                await receiver.start()
                while not receiver.is_started():  # noqa: ASYNC110
                    await asyncio.sleep(0.05)
        except TimeoutError:
            await self._stop_locked(clear_callbacks=False)
            _logger.warning("Push login timed out; the listener will retry")
        except BaseException:
            await self._stop_locked(clear_callbacks=False)
            raise

        return True

    def _create_receiver(self) -> RingFcmPushClient:
        """Create the FCM receiver for this listener."""
        fcm_config = FcmRegisterConfig(
            FCM_PROJECT_ID, FCM_APP_ID, FCM_API_KEY, FCM_RING_SENDER_ID
        )
        self._receiver = RingFcmPushClient(
            self._on_notification,
            fcm_config,
            self._credentials,
            self._credentials_updated_cb,
            config=self._config,
            http_client_session=self._ring.auth.session,
        )
        return self._receiver

    async def _checkin_and_subscribe(self, receiver: RingFcmPushClient) -> bool:
        """Register the FCM client and subscribe its token with Ring."""
        try:
            self.fcm_token = await receiver.checkin_or_register()
        except RuntimeError as err:
            # firebase-messaging reports registration failures as RuntimeError.
            await self._stop_locked(clear_callbacks=False)
            raise _RegistrationError from err
        except BaseException:
            await self._stop_locked(clear_callbacks=False)
            raise
        if not self.fcm_token:
            _logger.error(
                "Ring listener unable to check in to fcm, event listener not started"
            )
            await self._stop_locked(clear_callbacks=False)
            return False

        try:
            if not self.subscribed:
                await self.add_subscription_to_ring(self.fcm_token)
        except BaseException:
            await self._stop_locked(clear_callbacks=False)
            raise
        if not self.subscribed:
            await self._stop_locked(clear_callbacks=False)
            return False
        return True

    async def _periodic_session_refresh(self, timeout: int, delay: int) -> None:
        while True:
            await asyncio.sleep(delay)
            try:
                async with self._lifecycle_lock:
                    await self._maintain_receiver(timeout)
            except Exception:
                _logger.exception("Error maintaining Ring push notifications")
                delay = self.SESSION_REFRESH_RETRY_INTERVAL
            else:
                delay = self.RECEIVER_CHECK_INTERVAL

    async def _maintain_receiver(self, timeout: int) -> None:
        # FCM handles transient reconnects itself. Restart after it gives up.
        if self._receiver is None or self._receiver.run_state in (
            FcmPushClientRunState.STOPPING,
            FcmPushClientRunState.STOPPED,
        ):
            await self._start_locked(timeout)
            return
        refreshed = self._ring.session_refresh_time
        if (
            refreshed is None
            or time.monotonic() - refreshed >= self.SESSION_REFRESH_INTERVAL
        ):
            await self._ring.async_create_session()
            self.subscribed = False
        if not self.subscribed and self.fcm_token:
            await self.add_subscription_to_ring(self.fcm_token)
            if not self.subscribed:
                msg = "Ring refused the push notification subscription"
                raise RingError(msg)

    def _get_ding_event(self, gcm_data: dict[str, Any]) -> RingEvent:
        ding = gcm_data["ding"]
        action = gcm_data["action"]
        subtype = gcm_data["subtype"]
        if action.lower() == PUSH_ACTION_MOTION.lower():
            kind = KIND_MOTION
            state = subtype
        elif action.lower() == PUSH_ACTION_DING.lower():
            kind = KIND_DING
            state = "ringing"
        else:
            kind = action
            state = subtype

        created_at = ding["created_at"]
        create_seconds = parse_datetime(created_at).timestamp()
        return RingEvent(
            id=ding["id"],
            kind=kind,
            doorbot_id=ding["doorbot_id"],
            device_name=ding["device_name"],
            device_kind=ding["device_kind"],
            now=create_seconds,
            expires_in=DEFAULT_LISTEN_EVENT_EXPIRES_IN,
            state=state,
        )

    def _get_intercom_unlock_event(self, gcm_data: dict[str, Any]) -> RingEvent | None:
        device_api_id = gcm_data["alarm_meta"]["device_zid"]
        if (device := self._ring.get_device_by_api_id(device_api_id)) is None:
            _logger.debug("Event received for unknown device id: %s", device_api_id)
            return None

        if device_api_id not in self._intercom_unlock_counter:
            self._intercom_unlock_counter[device_api_id] = 0
        self._intercom_unlock_counter[device_api_id] += 1
        return RingEvent(
            id=self._intercom_unlock_counter[device_api_id],
            kind=KIND_INTERCOM_UNLOCK,
            doorbot_id=device_api_id,
            device_name=device.name,
            device_kind=device.kind,
            now=time.time(),
            expires_in=DEFAULT_LISTEN_EVENT_EXPIRES_IN,
            state="unlock",
        )

    def _check_is_update(self, ring_event: RingEvent) -> None:
        """Mark repeated event keys as updates, including delayed descriptions."""
        now = time.time()
        seen_events = {
            key
            for key in self._seen_events
            if (now - key.now) < DEFAULT_LISTEN_EVENT_EXPIRES_IN
        }
        event_key = ring_event.get_key()
        if event_key in seen_events:
            ring_event.is_update = True
        else:
            seen_events.add(event_key)
        self._seen_events = seen_events

    def _on_notification(
        self,
        notification: dict[str, dict[str, str]],
        persistent_id: str,  # noqa: ARG002
        obj: Any | None = None,  # noqa: ARG002
    ) -> None:
        try:
            msg_data = notification["data"]
            if "gcmData" in msg_data:
                gcm_data = json.loads(notification["data"]["gcmData"])
                ring_event = self._get_legacy_ring_event(gcm_data)
            else:
                ring_event = self._get_ring_event(msg_data)
        except (KeyError, IndexError, ValueError, TypeError, AttributeError):
            _logger.warning("Unable to parse Ring push notification")
            return

        if ring_event:
            self._check_is_update(ring_event)
            _logger.debug("Event received %s", ring_event)
            for callback in self._callbacks.values():
                callback(ring_event)
        else:
            _logger.debug("Unknown event received %s", msg_data)

    def _get_ring_event(self, msg_data: dict) -> RingEvent | None:
        if (android_config_str := msg_data.get("android_config")) is None or (
            data_str := msg_data.get("data")
        ) is None:
            _logger.debug(
                "Unexpected alert type in fcm message data.  Full message is:\n%s",
                json.dumps(msg_data),
            )
            return None

        android_config = json.loads(android_config_str)
        data = json.loads(data_str)
        event_category = android_config["category"]
        event_kind = PUSH_NOTIFICATION_KINDS.get(event_category, "Unknown")
        device = data["device"]
        event = data["event"]
        ding = event["ding"]
        event_id = ding.get("id")
        if event_id is None:
            event_id = event.get("eventito", {}).get("timestamp")
        if event_id is None:
            _logger.debug(
                "Unexpected Ring event without an id. Full message is:\n%s",
                json.dumps(msg_data),
            )
            return None
        created_at = ding["created_at"]
        create_seconds = parse_datetime(created_at).timestamp()
        provider = event.get("description_provider")
        return RingEvent(
            int(event_id),
            device["id"],
            device_name=device.get("name"),
            device_kind=device.get("kind"),
            kind=event_kind,
            now=create_seconds,
            expires_in=DEFAULT_LISTEN_EVENT_EXPIRES_IN,
            state=ding["subtype"],
            detection_type=ding.get("detection_type"),
            description_provider=provider,
            description=(
                android_config.get("body")
                if isinstance(provider, str)
                and any(token.strip() == "llm" for token in provider.split(","))
                else None
            ),
        )

    def _get_legacy_ring_event(self, gcm_data: dict) -> RingEvent | None:
        re: RingEvent | None = None
        if "ding" in gcm_data:
            re = self._get_ding_event(gcm_data)
        elif (
            PUSH_NOTIFICATION_KINDS.get(gcm_data.get("action", ""))
            == KIND_INTERCOM_UNLOCK
        ):
            re = self._get_intercom_unlock_event(gcm_data)
        elif "community_alert" not in gcm_data:
            _logger.debug(
                "Unexpected alert type in gcmData.  Full message is:\n%s",
                json.dumps(gcm_data),
            )
            return None
        return re
