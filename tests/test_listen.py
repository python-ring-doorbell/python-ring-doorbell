"""The tests for the Ring platform."""

import asyncio
import datetime
import json

import pytest
from freezegun.api import FrozenDateTimeFactory
from ring_doorbell import Ring
from ring_doorbell.exceptions import RingError
from ring_doorbell.listen import RingEventListener

from tests.conftest import load_alert_v1, load_alert_v2, load_fixture


async def test_listen(auth, mocker):
    import firebase_messaging

    ring = Ring(auth)
    listener = RingEventListener(ring)

    await listener.start()
    assert firebase_messaging.FcmPushClient.checkin_or_register.call_count == 1
    assert firebase_messaging.FcmPushClient.start.call_count == 1
    assert listener.subscribed is True
    assert listener.started is True

    with pytest.raises(RingError, match="ID 10 is not a valid callback id"):
        listener.remove_notification_callback(10)

    with pytest.raises(
        RingError,
        match="Cannot remove the default callback for ring-doorbell with value 1",
    ):
        listener.remove_notification_callback(1)

    cbid = listener.add_notification_callback(lambda: 2)
    del listener._callbacks[1]
    listener.remove_notification_callback(cbid)


async def test_listen_waits_until_receiver_is_logged_in(auth):
    import firebase_messaging

    receiver_started = firebase_messaging.FcmPushClient.is_started
    receiver_started.return_value = False

    async def mark_receiver_started() -> None:
        await asyncio.sleep(0)
        receiver_started.return_value = True

    ring = Ring(auth)
    listener = RingEventListener(ring)
    ready_task = asyncio.create_task(mark_receiver_started())

    assert await listener.start(timeout=1) is True
    await ready_task
    assert listener.started is True
    await listener.stop()


async def test_connected_tracks_receiver_health(auth):
    import firebase_messaging

    ring = Ring(auth)
    listener = RingEventListener(ring)
    await listener.start()
    assert listener.started is True

    firebase_messaging.FcmPushClient.is_started.return_value = False

    assert listener.started is True
    assert listener.connected is False
    await listener.stop()
    firebase_messaging.FcmPushClient.stop.assert_awaited_once()


async def test_concurrent_starts_share_one_receiver(auth):
    import firebase_messaging

    ring = Ring(auth)
    listener = RingEventListener(ring)

    assert await asyncio.gather(listener.start(), listener.start()) == [True, True]
    firebase_messaging.FcmPushClient.checkin_or_register.assert_awaited_once()
    firebase_messaging.FcmPushClient.start.assert_awaited_once()
    await listener.stop()


async def test_listen_timeout_cleans_up_partial_receiver(auth):
    import firebase_messaging

    firebase_messaging.FcmPushClient.is_started.return_value = False
    ring = Ring(auth)
    listener = RingEventListener(ring)

    assert await listener.start(timeout=0)
    assert listener.started
    assert not listener.connected
    assert listener.subscribed is False
    assert listener._receiver is None
    firebase_messaging.FcmPushClient.stop.assert_awaited_once()
    firebase_messaging.FcmPushClient.is_started.return_value = True
    await listener._maintain_receiver(10)
    assert listener.connected
    await listener.stop()
    assert not listener.started


async def test_registration_retries_and_delivers_doorbell_event(ring, mocker):
    import firebase_messaging

    creds = {"saved": True}
    listener = RingEventListener(ring, creds)
    mocker.patch.object(listener, "SESSION_REFRESH_RETRY_INTERVAL", 0)
    checkin = firebase_messaging.FcmPushClient.checkin_or_register
    checkin.side_effect = [RuntimeError("registration failed")] * 2 + ["new-token"]
    connected = asyncio.Event()
    firebase_messaging.FcmPushClient.start.side_effect = connected.set
    try:
        assert await listener.start()
        assert not listener.connected
        assert not listener.subscribed
        assert await listener.start()
        checkin.assert_awaited_once()
        callback = mocker.Mock()
        listener.add_notification_callback(callback)
        await asyncio.wait_for(connected.wait(), timeout=2)
        assert listener.connected
        assert listener.subscribed
        assert listener._receiver.credentials is creds
        listener._receiver.callback(load_alert_v1("doorbot_ding", 123456781), "ding")
        callback.assert_called_once()
        assert callback.call_args.args[0].kind == "ding"
        assert checkin.await_count == 3
    finally:
        await listener.stop()


async def test_stop_during_registration_backoff(auth):
    import firebase_messaging

    checkin = firebase_messaging.FcmPushClient.checkin_or_register
    checkin.side_effect = RuntimeError("registration failed")
    listener = RingEventListener(Ring(auth))
    assert await listener.start()
    task = listener.session_refresh_task
    await asyncio.sleep(0)
    await listener.stop()
    assert task.cancelled()
    assert not listener.started
    checkin.assert_awaited_once()


async def test_checkin_error_is_not_masked_by_pre_start_cleanup(auth):
    import firebase_messaging

    firebase_messaging.FcmPushClient.checkin_or_register.side_effect = ValueError(
        "registration failed"
    )
    ring = Ring(auth)
    listener = RingEventListener(ring)

    with pytest.raises(ValueError, match="registration failed"):
        await listener.start()

    assert listener.started is False
    assert listener._receiver is None
    firebase_messaging.FcmPushClient.stop.assert_not_awaited()


async def test_callback_added_before_start_is_removable(auth):
    ring = Ring(auth)
    listener = RingEventListener(ring)
    callback_id = listener.add_notification_callback(lambda _: None)

    await listener.start()

    listener.remove_notification_callback(callback_id)
    with pytest.raises(
        RingError,
        match="Cannot remove the default callback for ring-doorbell with value 2",
    ):
        listener.remove_notification_callback(2)
    await listener.stop()


async def test_active_dings(auth, mocker):
    import firebase_messaging

    ring = Ring(auth)
    listener = RingEventListener(ring)
    await listener.start()
    assert firebase_messaging.FcmPushClient.checkin_or_register.call_count == 1
    assert firebase_messaging.FcmPushClient.start.call_count == 1
    assert listener.subscribed is True
    assert listener.started is True
    num_active = len(ring.active_alerts())
    assert num_active == 0
    alertstoadd = 2
    for i in range(alertstoadd):
        msg = load_alert_v1("doorbot_ding", 123456781, ding_id_inc=i)
        listener._on_notification(msg, "1234567" + str(i))
        msg = load_alert_v2("camera_motion", 123456782, ding_id_inc=i)
        listener._on_notification(msg, "1234567" + str(i))
        msg = load_alert_v1("intercom_unlock", 185036587, ding_id_inc=i)
        listener._on_notification(msg, "1234567" + str(i))

    dings = ring.active_alerts()
    assert len(dings) == num_active + alertstoadd * 3
    # Test with the same id which should overwrite
    # previous and keep the overall count the same
    for i in range(alertstoadd):
        msg = load_alert_v1("doorbot_ding", 123456781, ding_id_inc=i)
        listener._on_notification(msg, "1234567" + str(i))
        msg = load_alert_v2("camera_motion", 123456782, ding_id_inc=i)
        listener._on_notification(msg, "1234567" + str(i))

    dings = ring.active_alerts()
    assert len(dings) == num_active + alertstoadd * 3
    await listener.stop()


async def test_legacy_unlock_from_device(ring, mocker):
    listener = RingEventListener(ring)
    callback = mocker.Mock()
    listener.add_notification_callback(callback)
    msg = load_alert_v1("intercom_unlock", 185036587)
    data = json.loads(msg["data"]["gcmData"])
    data["action"] = "com.ring.push.INTERCOM_UNLOCK_FROM_DEVICE"
    msg["data"]["gcmData"] = json.dumps(data)

    listener._on_notification(msg, "1")

    assert callback.call_args.args[0].kind == "intercom_unlock"


async def test_modern_event_uses_eventito_timestamp_when_ding_id_missing(auth, mocker):
    """Test a modern event without a ding ID uses its eventito timestamp."""
    ring = Ring(auth)
    listener = RingEventListener(ring)
    await listener.start()
    callback = mocker.Mock()
    listener.add_notification_callback(callback)
    msg = load_alert_v2("camera_motion", 123456782)
    data = json.loads(msg["data"]["data"])
    data["event"]["ding"].pop("id")
    data["event"]["eventito"] = {"timestamp": 1772800029955, "type": "human"}
    msg["data"]["data"] = json.dumps(data)

    listener._on_notification(msg, "1234567")

    event = callback.call_args.args[0]
    assert event.id == 1772800029955
    assert event.doorbot_id == 123456782
    assert event.kind == "motion"

    listener._on_notification(msg, "1234568")

    assert callback.call_count == 2
    assert callback.call_args.args[0].is_update is True
    await listener.stop()


async def test_modern_event_without_identifier_is_ignored(auth, mocker):
    """Test a modern event without any stable identifier is ignored."""
    ring = Ring(auth)
    listener = RingEventListener(ring)
    await listener.start()
    callback = mocker.Mock()
    listener.add_notification_callback(callback)
    msg = load_alert_v2("camera_motion", 123456782)
    data = json.loads(msg["data"]["data"])
    data["event"]["ding"].pop("id")
    data["event"]["eventito"].pop("timestamp")
    msg["data"]["data"] = json.dumps(data)

    listener._on_notification(msg, "1234567")

    callback.assert_not_called()
    await listener.stop()


async def test_ding_expirey(auth, mocker, freezer: FrozenDateTimeFactory):
    ring = Ring(auth)
    listener = RingEventListener(ring)
    await listener.start()

    assert listener.subscribed is True
    assert listener.started is True

    assert len(ring.push_dings_data) == 0
    assert len(ring.active_alerts()) == 0

    alertstoadd = 2
    for i in range(alertstoadd):
        msg = load_alert_v1("doorbot_ding", 123456781, ding_id_inc=i)
        listener._on_notification(msg, "1234567" + str(i))
        msg = load_alert_v2("camera_motion", 123456782, ding_id_inc=i)
        listener._on_notification(msg, "1234567" + str(i))
        msg = load_alert_v1("intercom_unlock", 185036587, ding_id_inc=i)
        listener._on_notification(msg, "1234567" + str(i))

    assert len(ring.push_dings_data) == 6
    assert len(ring.active_alerts()) == 6

    freezer.tick(datetime.timedelta(minutes=5))

    msg = load_alert_v1("doorbot_ding", 123456781, ding_id_inc=alertstoadd + 1)
    listener._on_notification(msg, "123456781" + str(alertstoadd + 1))

    assert len(ring.push_dings_data) == 1
    assert len(ring.active_alerts()) == 1


@pytest.mark.nolistenmock
async def test_listen_subscribe_fail(auth, mocker, caplog, putpatch_status_fixture):
    checkinmock = mocker.patch(
        "firebase_messaging.FcmPushClient.checkin_or_register", return_value="foobar"
    )
    connectmock = mocker.patch("firebase_messaging.FcmPushClient.start")
    mocker.patch("firebase_messaging.FcmPushClient.is_started", return_value=True)

    putpatch_status_fixture.overrides["https://api.ring.com/clients_api/device"] = 401

    ring = Ring(auth)
    listener = RingEventListener(ring)
    await listener.start()
    # Check in gets and error so register is called
    assert checkinmock.call_count == 1
    assert listener.subscribed is False
    assert listener.started is False
    assert connectmock.call_count == 0

    exp = (
        "Unable to checkin to listen service, "
        "response was 401 , event listener not started"
    )
    assert (
        len(
            [
                record
                for record in caplog.records
                if record.levelname == "ERROR" and record.message == exp
            ]
        )
        == 1
    )


@pytest.mark.nolistenmock
async def test_listen_gcm_fail(auth, mocker):
    # Check in gets and error so register is called, the subscribe gets an error
    credentials = json.loads(load_fixture("ring_listen_credentials.json"))
    checkinmock = mocker.patch(
        "firebase_messaging.fcmregister.FcmRegister.gcm_check_in", return_value=None
    )
    registermock = mocker.patch(
        "firebase_messaging.fcmregister.FcmRegister.register", return_value=credentials
    )
    connectmock = mocker.patch("firebase_messaging.FcmPushClient.start")
    mocker.patch("firebase_messaging.FcmPushClient.is_started", return_value=True)

    ring = Ring(auth)
    listener = RingEventListener(ring, credentials)
    await listener.start()
    # Check in gets and error so register is called
    assert checkinmock.call_count == 1
    assert registermock.call_count == 1
    assert listener.subscribed is True
    assert listener.started is True
    assert connectmock.call_count == 1


@pytest.mark.nolistenmock
async def test_listen_registers_again_when_fcm_credentials_are_missing(auth, mocker):
    credentials = json.loads(load_fixture("ring_listen_credentials.json"))
    checkinmock = mocker.patch(
        "firebase_messaging.fcmregister.FcmRegister.gcm_check_in",
        return_value=credentials["gcm"],
    )
    mocker.patch(
        "firebase_messaging.fcmregister.FcmRegister.register", return_value=credentials
    )
    mocker.patch("firebase_messaging.FcmPushClient.start")
    mocker.patch("firebase_messaging.FcmPushClient.stop")
    mocker.patch("firebase_messaging.FcmPushClient.is_started", return_value=True)
    updated = mocker.Mock()

    listener = RingEventListener(Ring(auth), {**credentials, "fcm": None}, updated)
    try:
        assert await listener.start()
        checkinmock.assert_not_called()
        updated.assert_called_once_with(credentials)
        assert listener.subscribed is True
    finally:
        await listener.stop()


@pytest.mark.nolistenmock
async def test_listen_fcm_fail(auth, mocker, caplog):
    checkinmock = mocker.patch(
        "firebase_messaging.FcmPushClient.checkin_or_register", return_value=None
    )
    connectmock = mocker.patch("firebase_messaging.FcmPushClient.start")
    mocker.patch("firebase_messaging.FcmPushClient.is_started", return_value=True)

    ring = Ring(auth)
    listener = RingEventListener(ring)
    await listener.start()
    # Check in gets and error so register is called
    assert checkinmock.call_count == 1

    assert listener.subscribed is False
    assert listener.started is False
    assert connectmock.call_count == 0
    exp = "Ring listener unable to check in to fcm, event listener not started"
    assert (
        len(
            [
                record
                for record in caplog.records
                if record.levelname == "ERROR" and record.message == exp
            ]
        )
        == 1
    )


async def test_legacy_ding_kind(auth):
    """A legacy HANDLE_NEW_DING push is reported as a ding that is ringing."""
    ring = Ring(auth)
    listener = RingEventListener(ring)
    events = []
    listener.add_notification_callback(events.append)

    msg = load_alert_v1("doorbot_ding", 123456781)
    listener._on_notification(msg, "12345678")

    assert len(events) == 1
    assert events[0].kind == "ding"
    assert events[0].state == "ringing"


async def test_push_during_login_reaches_active_alerts(ring, mocker):
    listener = RingEventListener(ring)
    msg = load_alert_v1("doorbot_ding", 123456781)
    mocker.patch(
        "firebase_messaging.FcmPushClient.start",
        side_effect=lambda: listener._on_notification(msg, "early"),
    )
    await listener.start()
    try:
        assert any(event.kind == "ding" for event in ring.push_dings_data)
    finally:
        await listener.stop()


async def test_terminated_receiver_restarts_with_existing_callbacks(ring, mocker):
    from firebase_messaging import FcmPushClientRunState

    listener = RingEventListener(ring)
    await listener.start()
    seen = []
    listener.add_notification_callback(lambda _: seen.extend(ring.active_alerts()))
    old = listener._receiver
    task = listener.session_refresh_task
    try:
        old.run_state = FcmPushClientRunState.RESETTING
        await listener._maintain_receiver(10)
        assert listener._receiver is old
        old._terminate()
        assert old.run_state == FcmPushClientRunState.STOPPING
        mocker.patch.object(old, "is_started", return_value=False)
        await listener._maintain_receiver(10)
        assert listener._receiver is not old
        assert listener.session_refresh_task is task
        listener._on_notification(load_alert_v1("doorbot_ding", 123456781), "new")
        assert any(event.kind == "ding" for event in seen)
    finally:
        await listener.stop()


async def test_subscription_retries_after_session_was_refreshed(ring, mocker):
    listener = RingEventListener(ring)
    await listener.start()
    try:
        ring.session_refresh_time = None
        subscribe = mocker.patch.object(listener, "add_subscription_to_ring")
        with pytest.raises(RingError, match="refused"):
            await listener._maintain_receiver(10)
        assert ring.session_refresh_time is not None
        subscribe.side_effect = lambda _: setattr(listener, "subscribed", True)
        await listener._maintain_receiver(10)
        assert subscribe.await_count == 2
    finally:
        await listener.stop()


async def test_invalid_push_does_not_interrupt_next_message(ring, mocker, caplog):
    listener = RingEventListener(ring)
    callback = mocker.Mock()
    listener.add_notification_callback(callback)
    listener._on_notification({"data": {"gcmData": "private invalid JSON"}}, "bad")
    assert "private invalid JSON" not in caplog.text
    listener._on_notification(load_alert_v1("doorbot_ding", 123456781), "good")
    callback.assert_called_once()


async def test_callback_ids_survive_explicit_restart(ring):
    listener = RingEventListener(ring)
    old_id = listener.add_notification_callback(lambda _: None)
    await listener.start()
    await listener.stop()
    new_id = listener.add_notification_callback(lambda _: None)
    assert new_id != old_id
    with pytest.raises(RingError, match="not a valid callback id"):
        listener.remove_notification_callback(old_id)
