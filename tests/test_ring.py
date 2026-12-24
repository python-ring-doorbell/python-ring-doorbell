"""The tests for the Ring platform."""

import asyncio
import re
from datetime import UTC, datetime

import pytest
from freezegun.api import FrozenDateTimeFactory
from ring_doorbell import Auth, AuthenticationError, Ring, RingError
from ring_doorbell.const import MSG_EXISTING_TYPE, USER_AGENT
from ring_doorbell.util import parse_datetime

from .conftest import json_request_kwargs, load_fixture_as_dict, nojson_request_kwargs


def test_basic_attributes(ring):
    """Test the Ring class and methods."""
    data = ring.devices()
    assert len(data["chimes"]) == 1
    assert len(data["doorbots"]) == 1
    assert len(data["authorized_doorbots"]) == 1
    assert len(data["stickup_cams"]) == 2
    assert len(data["other"]) == 1


async def test_chime_attributes(ring):
    """Test the Ring Chime class and methods."""
    dev = ring.devices()["chimes"][0]

    assert dev.address == "123 Main St"
    assert dev.id != 99999
    assert dev.device_id == "abcdef123"
    assert dev.kind == "chime"
    assert dev.model == "Chime"
    assert dev.has_capability("battery") is False
    assert dev.has_capability("volume") is True
    assert dev.has_capability("history") is False
    assert dev.latitude is not None
    assert dev.timezone == "America/New_York"
    assert dev.volume == 2

    assert len(await dev.async_history()) == 0

    await dev.async_update_health_data()
    assert dev.wifi_name == "ring_mock_wifi"
    assert dev.wifi_signal_category == "good"
    assert dev.wifi_signal_strength != 100


async def test_doorbell_attributes(ring):
    data = ring.devices()
    dev = data["doorbots"][0]
    assert dev.name == "Front Door"
    assert dev.id == 987652
    assert dev.address == "123 Main St"
    assert dev.kind == "lpd_v1"
    assert dev.model == "Doorbell Pro"
    assert dev.has_capability("battery") is False
    assert dev.has_capability("volume") is True
    assert dev.has_capability("history") is True
    assert dev.longitude == -70.12345
    assert dev.timezone == "America/New_York"
    assert dev.volume == 1
    assert dev.has_subscription is True
    assert dev.connection_status == "online"

    assert isinstance(await dev.async_history(limit=1, kind="motion"), list)
    assert len(await dev.async_history(kind="ding")) == 1
    assert len(await dev.async_history(limit=1, kind="motion")) == 2
    assert (
        len(
            await dev.async_history(
                limit=1, kind="motion", enforce_limit=True, retry=50
            )
        )
        == 1
    )

    assert dev.existing_doorbell_type == "Mechanical"

    await dev.async_update_health_data()

    assert dev.wifi_name == "ring_mock_wifi"
    assert dev.wifi_signal_category == "good"
    assert dev.wifi_signal_strength == -58


def test_wired_doorbell_plus_2_attributes(ring):
    dev = ring.devices()["doorbots"][0]
    dev._attrs["kind"] = "cocoa_doorbell_v4w"
    dev._attrs["battery_life"] = None
    dev._attrs["external_connection"] = True
    dev._attrs["health"] = {"ac_power": 1}
    dev._attrs["settings"]["preroll_enabled"] = True
    dev._attrs["settings"]["power_mode"] = "wired"

    assert dev.model == "Wired Doorbell Plus (2nd Gen)"
    assert dev.battery_life is None
    assert dev.has_capability("battery") is False
    assert dev.has_capability("ding") is True
    assert dev.has_capability("history") is True
    assert dev.has_capability("knock") is False
    assert dev.has_capability("motion_detection") is True
    assert dev.has_capability("pre_roll") is True
    assert dev.has_capability("video") is True
    assert dev.has_capability("volume") is True


def test_battery_doorbell_2k_plus(ring):
    dev = ring.devices()["doorbots"][0]
    dev._attrs["kind"] = "cocoa_doorbell_v4"

    assert dev.model == "Battery Doorbell 2K Plus"
    for capability in ("battery", "ding", "motion_detection", "video", "pre_roll"):
        assert dev.has_capability(capability)


def test_shared_doorbell_attributes(ring):
    data = ring.devices()
    dev = data["authorized_doorbots"][0]

    assert dev.id == 987653
    assert dev.battery_life == 51
    assert dev.address == "123 Second St"
    assert dev.kind == "lpd_v1"
    assert dev.model == "Doorbell Pro"
    assert dev.has_capability("battery") is False
    assert dev.has_capability("volume") is True
    assert dev.has_capability("history") is True
    assert dev.longitude == -70.12345
    assert dev.timezone == "America/New_York"
    assert dev.volume == 5
    assert dev.existing_doorbell_type == "Digital"


@pytest.mark.parametrize("kind", ["df_doorbell_clownfish", "newport_portal"])
def test_battery_doorbell_kinds(ring, kind):
    dev = ring.devices()["doorbots"][0]
    ring.devices_data[dev.family][dev.device_api_id]["kind"] = kind
    assert dev.kind == kind
    assert dev.model == "Battery Doorbell"
    for capability in ("battery", "motion_detection", "ding", "video", "history"):
        assert dev.has_capability(capability) is True
    assert dev.has_capability("knock") is False
    assert dev.has_capability("pre_roll") is False


@pytest.mark.parametrize(
    ("kind", "model"),
    [
        ("hp_cam_v1", "Floodlight Cam"),
        ("floodlight_pro", "Floodlight Cam Pro"),
        ("cocoa_floodlight_v2", "Floodlight Cam 4K Pro"),
    ],
)
def test_stickup_cam_attributes(ring, monkeypatch, kind, model):
    """Test the model and capabilities of wired floodlights."""
    dev = ring.devices()["stickup_cams"][0]
    monkeypatch.setitem(dev._attrs, "kind", kind)
    assert dev.kind == kind
    assert dev.model == model
    assert dev.has_capability("battery") is False
    assert dev.has_capability("light") is True
    assert dev.has_capability("siren") is True
    assert dev.has_capability("motion_detection") is True
    assert dev.has_capability("video") is True
    assert dev.has_capability("history") is True
    assert dev.lights == "off"
    assert dev.siren == 0


def test_osprey_floodlight_attributes(ring):
    """Osprey Floodlight Cam 2K reports light and siren capabilities (#558)."""
    dev = next(
        d for d in ring.devices()["stickup_cams"] if d.kind == "osprey_floodlight"
    )
    assert dev.id == 987654
    assert dev.model == "Floodlight Cam 2K"
    assert dev.has_capability("battery") is False
    assert dev.has_capability("light") is True
    assert dev.has_capability("siren") is True
    assert dev.has_capability("motion_detection") is True
    assert dev.has_capability("video") is True
    assert dev.has_capability("history") is True
    assert dev.lights == "off"
    assert dev.siren == 0


def test_wired_doorbell_4k_pro(ring):
    dev = ring.devices()["doorbots"][0]
    dev._attrs["kind"] = "cocoa_doorbell_v5"
    assert dev.model == "Wired Doorbell 4K Pro"
    for capability in ("ding", "motion_detection", "video", "pre_roll"):
        assert dev.has_capability(capability)
    assert not dev.has_capability("battery")


def test_battery_doorbell_pro(ring):
    dev = ring.devices()["doorbots"][0]
    dev._attrs["kind"] = "cocoa_doorbell_v3"
    assert dev.model == "Battery Doorbell Pro"
    for capability in ("battery", "ding", "motion_detection", "video", "pre_roll"):
        assert dev.has_capability(capability)


@pytest.mark.parametrize(
    ("kind", "model"),
    [("cocoa_camera_v2", "Outdoor Cam Plus"), ("chromis_stickup", "Outdoor Cam 2K")],
)
def test_outdoor_cam_battery_attributes(ring, kind, model):
    dev = ring.devices()["stickup_cams"][0]
    dev._attrs["kind"] = kind
    dev._attrs["battery_life"] = 76
    dev._attrs["health"] = {"battery_present": True}

    assert dev.model == model
    assert dev.has_capability("battery") is True
    assert dev.has_capability("light") is False
    assert dev.has_capability("history") is True
    assert dev.has_capability("motion_detection") is True
    assert dev.has_capability("siren") is True
    assert dev.has_capability("video") is True


@pytest.mark.parametrize(
    ("kind", "model"),
    [("cocoa_camera_v2", "Outdoor Cam Plus"), ("chromis_stickup", "Outdoor Cam 2K")],
)
def test_outdoor_cam_powered_attributes(ring, kind, model):
    dev = ring.devices()["stickup_cams"][0]
    dev._attrs["kind"] = kind
    dev._attrs["battery_life"] = None
    dev._attrs["health"] = {"battery_present": False}

    assert dev.model == model
    assert dev.has_capability("battery") is False
    assert dev.has_capability("light") is False
    assert dev.has_capability("history") is True
    assert dev.has_capability("motion_detection") is True
    assert dev.has_capability("siren") is True
    assert dev.has_capability("video") is True


@pytest.mark.parametrize(
    ("kind", "model"),
    [
        pytest.param("jewelfish_camera", "Indoor Cam 4K", id="indoor-cam-4k"),
        pytest.param("hexa_camera_6_v1", "Elite 360 4K", id="elite-cam-360"),
    ],
)
def test_stickup_cam_new_kinds(ring, kind, model):
    """Newer plug-in cameras are recognized instead of "Unknown Stickup Cam".

    Without a known kind, has_capability() is False for motion detection, so
    Home Assistant creates no motion event entity for these cameras.
    """
    dev = ring.devices()["stickup_cams"][0]
    ring.devices_data[dev.family][dev.device_api_id]["kind"] = kind
    assert dev.kind == kind
    assert dev.model == model
    assert dev.has_capability("motion_detection") is True
    assert dev.has_capability("video") is True
    assert dev.has_capability("siren") is True
    assert dev.has_capability("history") is True
    # Both are plug-in (no battery). Light is not claimed: unconfirmed for either.
    assert dev.has_capability("battery") is False
    assert dev.has_capability("light") is False


async def test_stickup_cam_controls(ring, aioresponses_mock):
    dev = ring.devices()["stickup_cams"][0]

    kwargs = json_request_kwargs()
    kwargs["json"] = None

    await dev.async_set_lights("off")
    aioresponses_mock.assert_called_with(
        url="https://api.ring.com/clients_api/doorbots/987652/floodlight_light_off",
        method="PUT",
        **kwargs,
    )
    await dev.async_set_lights("on")
    aioresponses_mock.assert_called_with(
        url="https://api.ring.com/clients_api/doorbots/987652/floodlight_light_on",
        method="PUT",
        **kwargs,
    )
    await dev.async_set_siren(0)
    aioresponses_mock.assert_called_with(
        url="https://api.ring.com/clients_api/doorbots/987652/siren_off",
        method="PUT",
        **kwargs,
    )
    await dev.async_set_siren(30)
    kwargs["params"] = {"duration": 30}
    aioresponses_mock.assert_called_with(
        url="https://api.ring.com/clients_api/doorbots/987652/siren_on",
        method="PUT",
        **kwargs,
    )


async def test_doorbot_snapshot(ring, aioresponses_mock, freezer):
    dev = ring.devices()["doorbots"][0]
    kwargs = nojson_request_kwargs()

    freezer.move_to("2026-01-01 00:00:01.375")
    pattern = re.compile(r"^https://app-snaps.ring.com.*$")
    aioresponses_mock.get(
        pattern,
        content_type="image/jpeg",
    )

    # defaults - max_age:30, max_wait:10
    params = {
        "after-ms": 1767225571375,
        "max-wait-ms": 10_000,
        "extras": "force",
    }
    kwargs["params"] = params
    kwargs["timeout"] = 11

    snapshot = await dev.async_take_snapshot()
    aioresponses_mock.assert_called_with(
        url="https://app-snaps.ring.com/snapshots/next/987652",
        method="GET",
        **kwargs,
    )
    assert isinstance(snapshot, bytes)

    # custom values - max_age:0, max_wait:1
    aioresponses_mock.get(
        pattern,
        content_type="image/jpeg",
    )

    params = {
        "after-ms": 1767225601375,
        "max-wait-ms": 1_000,
        "extras": "force",
    }
    kwargs["params"] = params
    kwargs["timeout"] = 2

    snapshot = await dev.async_take_snapshot(max_age=0, max_wait=1)
    aioresponses_mock.assert_called_with(
        url="https://app-snaps.ring.com/snapshots/next/987652",
        method="GET",
        **kwargs,
    )
    assert isinstance(snapshot, bytes)

    # simulate failure, should throw
    aioresponses_mock.get(
        pattern,
        status=404,
    )
    with pytest.raises(RingError):
        snapshot = await dev.async_take_snapshot(max_age=0, max_wait=1)

    aioresponses_mock.assert_called_with(
        url="https://app-snaps.ring.com/snapshots/next/987652",
        method="GET",
        **kwargs,
    )


async def test_light_groups(ring):
    group = ring.groups()["mock-group-id"]

    assert group.name == "Landscape"
    assert group.family == "group"
    assert group.group_id == "mock-group-id"
    assert group.location_id == "mock-location-id"
    assert group.model == "Light Group"
    assert group.has_capability("light") is True
    with pytest.raises(RingError):
        group.has_capability("something-else")

    with pytest.raises(
        RingError,
        match=(
            "You need to call update on the group before "
            "accessing the lights property."
        ),
    ):
        assert group.lights is False
    await group.async_update()

    # Attempt turning on lights
    await group.async_set_lights(state=True)

    # Attempt turning off lights
    await group.async_set_lights(state=False)

    # Attempt turning on lights for 30 seconds
    await group.async_set_lights(state=True, duration=30)


async def test_motion_detection_enable(ring, aioresponses_mock):
    dev = ring.devices()["doorbots"][0]

    kwargs = json_request_kwargs()
    await dev.async_set_motion_detection(state=True)
    kwargs["json"] = {"motion_settings": {"motion_detection_enabled": True}}
    aioresponses_mock.assert_called_with(
        url="https://api.ring.com/devices/v1/devices/987652/settings",
        method="PATCH",
        **kwargs,
    )

    await dev.async_set_motion_detection(state=False)

    kwargs["json"] = {"motion_settings": {"motion_detection_enabled": False}}
    aioresponses_mock.assert_called_with(
        url="https://api.ring.com/devices/v1/devices/987652/settings",
        method="PATCH",
        **kwargs,
    )


@pytest.mark.parametrize(
    ("datetime_string", "expected", "error_in_log"),
    [
        pytest.param(
            "2012-01-15T06:01:01",
            datetime(2012, 1, 14, 5, 5, 5, 123 * 1_000, tzinfo=UTC),
            True,
            id="No timezone",
        ),
        pytest.param(
            "2012-01-15T06:01:01.12Z",
            datetime(2012, 1, 15, 6, 1, 1, 120 * 1_000, tzinfo=UTC),
            False,
            id="Millis",
        ),
        pytest.param(
            "2012-01-15T06:01:01.123456Z",
            datetime(2012, 1, 15, 6, 1, 1, 123456, tzinfo=UTC),
            False,
            id="Micros",
        ),
        pytest.param(
            "2012-01-15T06:01:01Z",
            datetime(2012, 1, 15, 6, 1, 1, 0, tzinfo=UTC),
            False,
            id="No millis",
        ),
    ],
)
def test_datetime_parse(
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
    datetime_string,
    expected,
    error_in_log,
):
    """Test the datetime parsing."""
    freezer.move_to("2012-01-14T05:05:05.123Z")
    dt = parse_datetime(datetime_string)
    is_error_in_log = (
        f"Unable to parse datetime string {datetime_string}, defaulting to now time"
        in caplog.text
    )
    assert dt == expected
    assert is_error_in_log is error_in_log


async def test_sync_queries_from_event_loop():
    auth = Auth(USER_AGENT, token=load_fixture_as_dict("ring_oauth.json"))
    ring = Ring(auth)

    assert asyncio.get_running_loop()

    msg = (
        "You cannot call deprecated sync function Ring.update_devices "
        "from within a running event loop."
    )
    with pytest.raises(RingError, match=msg):
        ring.update_devices()


async def test_sync_queries_from_executor():
    auth = Auth(USER_AGENT, token=load_fixture_as_dict("ring_oauth.json"))
    ring = Ring(auth)

    loop = asyncio.get_running_loop()

    assert ring.devices_data == {}
    # This will run the query inan executor thread
    msg = "Ring.update_devices is deprecated, use Ring.async_update_devices"
    with pytest.deprecated_call(match=msg):
        await loop.run_in_executor(None, ring.update_devices)

    assert ring.devices_data


def test_sync_queries_with_no_event_loop():
    auth = Auth(USER_AGENT, token=load_fixture_as_dict("ring_oauth.json"))

    ring = Ring(auth)

    assert not ring.devices_data
    msg = "Ring.update_devices is deprecated, use Ring.async_update_devices"
    with pytest.deprecated_call(match=msg):
        ring.update_devices()

    assert ring.devices_data

    with pytest.deprecated_call():
        auth.close()


async def test_set_existing_doorbell_type(ring, aioresponses_mock):
    data = ring.devices()
    dev = data["doorbots"][0]
    assert dev.existing_doorbell_type == "Mechanical"

    kwargs = json_request_kwargs()
    kwargs["json"] = None

    aioresponses_mock.requests.clear()
    # Attempting to turn off the in-home chime
    await dev.async_set_existing_doorbell_type_enabled(value=False)
    kwargs["params"] = {
        "doorbot[description]": dev.name,
        "doorbot[settings][chime_settings][enable]": 0,
    }
    aioresponses_mock.assert_called_with(
        url="https://api.ring.com/clients_api/doorbots/987652",
        method="PUT",
        **kwargs,
    )

    aioresponses_mock.requests.clear()
    # Attempting to turn on the in-home chime
    await dev.async_set_existing_doorbell_type_enabled(value=True)
    kwargs["params"] = {
        "doorbot[description]": dev.name,
        "doorbot[settings][chime_settings][enable]": 1,
    }
    aioresponses_mock.assert_called_with(
        url="https://api.ring.com/clients_api/doorbots/987652",
        method="PUT",
        **kwargs,
    )

    aioresponses_mock.requests.clear()
    # Attempting to set the doorbell type
    await dev.async_set_existing_doorbell_type(2)
    kwargs["params"] = {
        "doorbot[description]": dev.name,
        "doorbot[settings][chime_settings][type]": 2,
    }
    aioresponses_mock.assert_called_with(
        url="https://api.ring.com/clients_api/doorbots/987652",
        method="PUT",
        **kwargs,
    )

    aioresponses_mock.requests.clear()
    # Attempting to set the duration of the in-home chime
    settings = dev._attrs["settings"]["chime_settings"]
    settings["type"] = 1
    assert dev.existing_doorbell_type == "Digital"
    await dev.async_set_existing_doorbell_type_duration(5)
    kwargs["params"] = {
        "doorbot[description]": dev.name,
        "doorbot[settings][chime_settings][duration]": 5,
    }
    aioresponses_mock.assert_called_with(
        url="https://api.ring.com/clients_api/doorbots/987652",
        method="PUT",
        **kwargs,
    )

    # Attempting to enable when no chime present
    settings = dev._attrs["settings"]["chime_settings"]
    settings["type"] = 2
    assert dev.existing_doorbell_type == "Not Present"

    with pytest.raises(RingError, match="In-Home chime is not present."):
        await dev.async_set_existing_doorbell_type_enabled(value=True)

    # Attempting to set the doorbell type to an invalid value
    with pytest.raises(RingError, match=f"value must be in {MSG_EXISTING_TYPE}"):
        await dev.async_set_existing_doorbell_type(4)

    # Attempting to set the doorbell duration to an invalid value
    with pytest.raises(RingError, match=f"Must be within the {0}-{1}."):
        await dev.async_set_existing_doorbell_type_duration(11)


def test_existing_doorbell_type_unknown(ring):
    """Unknown chime types must return None, not raise KeyError (#542)."""
    dev = ring.devices()["doorbots"][0]
    assert dev.existing_doorbell_type == "Mechanical"

    settings = dev._attrs["settings"]["chime_settings"]
    for unknown_type in (3, 5):
        settings["type"] = unknown_type
        assert dev.existing_doorbell_type is None
        assert dev.existing_doorbell_type_enabled is False
        assert dev.existing_doorbell_type_duration is None


async def test_set_existing_doorbell_type_unknown(ring, aioresponses_mock):
    """Setters must reject unsupported chime types, not silently succeed (#542)."""
    dev = ring.devices()["doorbots"][0]
    assert dev.existing_doorbell_type == "Mechanical"

    settings = dev._attrs["settings"]["chime_settings"]
    for unknown_type in (3, 5):
        settings["type"] = unknown_type
        assert dev.existing_doorbell_type is None

        aioresponses_mock.requests.clear()
        with pytest.raises(
            RingError, match=f"Unsupported existing doorbell type: {unknown_type}"
        ):
            await dev.async_set_existing_doorbell_type(0)
        assert not aioresponses_mock.requests

        aioresponses_mock.requests.clear()
        with pytest.raises(
            RingError, match=f"Unsupported existing doorbell type: {unknown_type}"
        ):
            await dev.async_set_existing_doorbell_type_enabled(value=True)
        assert not aioresponses_mock.requests

        aioresponses_mock.requests.clear()
        with pytest.raises(
            RingError, match=f"Unsupported existing doorbell type: {unknown_type}"
        ):
            await dev.async_set_existing_doorbell_type_duration(5)
        assert not aioresponses_mock.requests

    # A missing chime type keeps its existing silent no-op behaviour.
    settings.pop("type", None)
    assert dev.existing_doorbell_type is None
    aioresponses_mock.requests.clear()
    await dev.async_set_existing_doorbell_type(0)
    await dev.async_set_existing_doorbell_type_enabled(value=True)
    await dev.async_set_existing_doorbell_type_duration(5)
    assert not aioresponses_mock.requests


@pytest.mark.parametrize(
    ("group", "kind", "model", "battery", "light"),
    [
        ("stickup_cams", "cocoa_camera_v3", "Outdoor Cam Pro", False, False),
        ("stickup_cams", "hexa_camera_2_v1", "Elite 140 4K", False, False),
        ("stickup_cams", "cocoa_spotlight_v2", "Spotlight Cam 4K Pro", False, True),
        ("doorbots", "cocoa_doorbell_v6", "Battery Doorbell 4K Pro", True, False),
    ],
)
def test_camera_model_capabilities(ring, group, kind, model, battery, light):
    device = ring.devices()[group][0]
    device._attrs["kind"] = kind
    assert device.model == model
    assert device.has_capability("battery") is battery
    assert device.has_capability("light") is light
    assert device.has_capability("video")
    assert device.has_capability("motion_detection")
    if group == "doorbots":
        assert device.has_capability("ding")
        assert not device.has_capability("pre_roll")
    else:
        assert device.has_capability("siren")


def test_second_generation_chime(ring):
    device = ring.devices()["chimes"][0]
    device._attrs["kind"] = "chime_v4"
    assert device.model == "Chime (2nd Gen)"
    assert device.has_capability("volume")


async def test_refresh_reconciles_device_registry(auth, mocker):
    ring = Ring(auth)
    devices = ring.devices()
    assert not devices.all_devices
    await ring.async_update_devices()
    doorbell = devices.doorbells[0]
    assert devices.get_doorbell(doorbell.id) is doorbell
    with pytest.raises(RingError):
        devices.get_doorbell(devices.stickup_cams[-1].id)
    payload = load_fixture_as_dict("ring_devices.json")
    payload["doorbots"].append(dict(payload["doorbots"][0], id=901))
    payload["chimes"] = []
    payload["other"][0]["kind"] = "intercom_handset_video"
    intercom_id = payload["other"][0]["id"]
    mocker.patch.object(
        ring, "_async_query", return_value=mocker.Mock(json=lambda: payload)
    )
    await ring.async_update_devices()
    assert devices.get_doorbell(doorbell.id) is doorbell
    assert devices.get_doorbell(901).id == 901
    assert not devices.chimes
    assert devices.get_live_view_device(intercom_id) in devices.live_view_devices
    assert devices.get_other(intercom_id) not in ring.video_devices()
    with pytest.raises(RingError):
        devices.get_video_device(intercom_id)
    payload["other"][0]["kind"] = "intercom_handset_audio"
    await ring.async_update_devices()
    with pytest.raises(RingError):
        devices.get_live_view_device(intercom_id)


async def test_filtered_history_retry_budget_and_cache(ring, mocker):
    device = ring.devices().doorbells[0]
    query = mocker.patch.object(ring, "async_query")
    query.return_value = mocker.Mock(json=lambda: [{"id": 2, "kind": "ding"}])
    assert (
        await device.async_history(
            kind="ding", limit=1, enforce_limit=True, convert_timezone=False
        )
        == device.last_history
        == [{"id": 2, "kind": "ding"}]
    )
    assert (
        await device.async_history(
            kind="motion", retry=0, enforce_limit=True, convert_timezone=False
        )
        == device.last_history
        == []
    )
    assert query.await_count == 2


def _mock_device_queries(mocker, ring, legacy, v3) -> None:
    """Answer the legacy and v3 device list requests with the given payloads."""

    async def query(url: str, *_args: object, **_kwargs: object) -> object:
        if url == "/device_info/v3/devices":
            if isinstance(v3, Exception):
                raise v3
            return mocker.Mock(json=lambda: v3)
        return mocker.Mock(json=lambda: legacy)

    mocker.patch.object(ring, "_async_query", side_effect=query)


def _shared_device(device_id, kind, **attrs: object) -> dict:
    return {
        "id": device_id,
        "kind": kind,
        "owned": False,
        "description": f"Shared {kind}",
        "location_id": "shared-location",
        **attrs,
    }


async def test_shared_devices_missing_from_legacy_list(auth, mocker):
    """Devices only in the v3 list are added to the matching collection."""
    ring = Ring(auth)
    legacy = {
        "doorbots": [],
        "authorized_doorbots": [],
        "stickup_cams": [],
        "chimes": [],
        "other": [],
    }
    v3 = {
        "devices": [
            _shared_device(501, "cocoa_doorbell_v2"),
            _shared_device(502, "stickup_cam_mini_v2"),
            _shared_device(503, "chime_pro_v2"),
            _shared_device(504, "intercom_handset_video"),
            _shared_device(505, "third_party_gdo"),
        ]
    }
    _mock_device_queries(mocker, ring, legacy, v3)
    await ring.async_update_devices()
    devices = ring.devices()

    doorbell = devices.get_doorbell(501)
    assert doorbell.shared
    assert doorbell.name == "Shared cocoa_doorbell_v2"
    assert [d.id for d in devices.stickup_cams] == [502]
    assert [d.id for d in devices.chimes] == [503]
    assert [d.id for d in devices.other] == [504]
    assert 505 not in devices.all_devices


async def test_shared_devices_keep_legacy_data(auth, mocker):
    """Owned devices and devices already in the legacy list are not replaced."""
    ring = Ring(auth)
    legacy = load_fixture_as_dict("ring_devices.json")
    legacy_doorbell = legacy["doorbots"][0]
    v3 = [
        dict(legacy_doorbell, description="From v3", owned=False),
        _shared_device(601, "lpd_v4", owned=True),
    ]
    _mock_device_queries(mocker, ring, legacy, v3)
    await ring.async_update_devices()
    devices = ring.devices()

    assert (
        devices.get_doorbell(legacy_doorbell["id"]).name
        == (legacy_doorbell["description"])
    )
    assert 601 not in devices.all_devices


async def test_shared_devices_v3_failure_keeps_legacy_list(auth, mocker):
    """A failed v3 request leaves the legacy device list as it is."""
    ring = Ring(auth)
    legacy = load_fixture_as_dict("ring_devices.json")
    _mock_device_queries(mocker, ring, legacy, RingError("v3 unavailable"))
    await ring.async_update_devices()

    assert ring.devices_data["doorbots"].keys() == {d["id"] for d in legacy["doorbots"]}


async def test_shared_devices_v3_auth_failure_is_raised(auth, mocker):
    """An authentication failure on the v3 request is not hidden."""
    ring = Ring(auth)
    legacy = load_fixture_as_dict("ring_devices.json")
    _mock_device_queries(mocker, ring, legacy, AuthenticationError("expired"))
    with pytest.raises(AuthenticationError):
        await ring.async_update_devices()


async def test_shared_devices_kept_when_v3_fails(auth, mocker):
    """Shared devices found before survive a failed v3 request."""
    ring = Ring(auth)
    legacy = {"doorbots": [], "authorized_doorbots": []}
    _mock_device_queries(
        mocker, ring, legacy, {"devices": [_shared_device(701, "lpd_v4")]}
    )
    await ring.async_update_devices()
    doorbell = ring.devices().get_doorbell(701)

    _mock_device_queries(mocker, ring, legacy, RingError("v3 unavailable"))
    await ring.async_update_devices()
    assert ring.devices().get_doorbell(701) is doorbell
    assert ring.shared_device_ids == {701}


async def test_shared_device_health_from_v3_data(auth, mocker):
    """Shared devices read health from their v3 data, not the legacy endpoint."""
    ring = Ring(auth)
    health = {"wifi_name": "home", "rssi": -51.0, "rssi_category": "good"}
    _mock_device_queries(
        mocker,
        ring,
        {"doorbots": []},
        {"devices": [_shared_device(801, "doorbell_scallop_lite", health=health)]},
    )
    await ring.async_update_devices()
    doorbell = ring.devices().get_doorbell(801)
    query = mocker.patch.object(ring, "async_query")

    await doorbell.async_update_health_data()

    query.assert_not_called()
    assert doorbell.wifi_name == "home"
    assert doorbell.wifi_signal_strength == -51.0
    assert doorbell.wifi_signal_category == "good"


async def test_shared_device_history_from_v3_history(auth, mocker):
    """Shared devices read history from the v3 event history."""
    ring = Ring(auth)
    _mock_device_queries(
        mocker,
        ring,
        {"doorbots": []},
        {"devices": [_shared_device(901, "doorbell_scallop_lite")]},
    )
    await ring.async_update_devices()
    doorbell = ring.devices().get_doorbell(901)
    events = {
        "events": [
            {
                "event_id": "7350000000000000001",
                "start_time": "2026-12-24T07:00:00Z",
                "event_type": "ding",
                "recording_status": "ready",
                "is_favorite": False,
                "cv": {"person_detected": True, "detection_type": "human"},
            },
            {
                "event_id": "7350000000000000000",
                "start_time": "2026-12-24T06:00:00Z",
                "event_type": "motion",
                "recording_status": "ready",
            },
        ]
    }
    query = mocker.patch.object(
        ring, "async_query", return_value=mocker.Mock(json=lambda: events)
    )

    history = await doorbell.async_history(limit=2, kind="ding")

    query.assert_called_once_with(
        "/evm/v3/history/devices", extra_params={"source_ids": 901, "limit": 2}
    )
    assert history == doorbell.last_history
    assert len(history) == 1
    assert history[0]["id"] == 7350000000000000001
    assert history[0]["kind"] == "ding"
    assert history[0]["created_at"] == datetime(2026, 12, 24, 7, tzinfo=UTC)
    assert history[0]["recording"] == {"status": "ready"}
    assert history[0]["cv_properties"]["person_detected"] is True
