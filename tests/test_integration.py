"""Tests for setup and the Enody entities."""

import asyncio
import queue
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, call, patch

import pytest
from homeassistant.components.event import ATTR_EVENT_TYPE, ATTR_EVENT_TYPES
from homeassistant.components.event import DOMAIN as EVENT_DOMAIN
from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_TRANSITION,
    ATTR_XY_COLOR,
    LightEntityFeature,
)
from homeassistant.components.light import (
    DOMAIN as LIGHT_DOMAIN,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_SUPPORTED_FEATURES,
    EVENT_HOMEASSISTANT_STOP,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.enody import async_unload_entry
from custom_components.enody.api import (
    EnodyCannotConnect,
    EnodyClient,
    EnodyDependencyError,
    EnodyDeviceInfo,
    EnodyFixtureState,
    EnodyGesture,
)
from custom_components.enody.const import (
    ATTR_TAP_COUNT,
    CONF_ENDPOINT,
    CONF_TOKEN,
    DOMAIN,
    FIXTURE_STATE_SUBJECT,
    GESTURE_SUBJECT,
    GESTURES,
)

HOST_ID = "98a316b1-bf8c-4000-8000-000000000001"
TOKEN_DATA = {"host_id": HOST_ID, "key_id": "ha-test", "data": [7] * 32}
DEVICE_INFO = EnodyDeviceInfo(
    host_id=HOST_ID,
    firmware_version="0.2.0",
    fixture_ids=("fixture-1",),
)


def _entry() -> MockConfigEntry:
    """Create an Enody config entry."""
    return MockConfigEntry(
        domain=DOMAIN,
        title="Enody device",
        unique_id=HOST_ID,
        data={
            CONF_ENDPOINT: "192.0.2.10:8788",
            CONF_TOKEN: TOKEN_DATA,
        },
    )


def _client() -> Mock:
    """Create a mocked Enody client whose fixture pushes what it displays."""
    client = Mock(spec=EnodyClient)
    client.pushes = asyncio.Queue()

    async def display(
        fixture_id: str,
        flux: float,
        *,
        color_temp_kelvin: int | None = None,
        xy_color: tuple[float, float] | None = None,
        transition: float = 0,
    ) -> None:
        state = EnodyFixtureState(flux, color_temp_kelvin, xy_color)
        client.pushes.put_nowait((fixture_id, state))

    async def next_push() -> tuple[str, EnodyFixtureState] | EnodyGesture:
        push = await client.pushes.get()
        if isinstance(push, Exception):
            raise push
        return push

    client.async_get_info = AsyncMock(return_value=DEVICE_INFO)
    client.async_display_fixture = AsyncMock(side_effect=display)
    client.async_next_push = AsyncMock(side_effect=next_push)
    client.async_disconnect = AsyncMock()
    return client


async def _push(
    hass: HomeAssistant, client: Mock, pushed: EnodyFixtureState | EnodyGesture
) -> None:
    """Push a state or gesture as the device would, and let the listener show it."""
    gesture = isinstance(pushed, EnodyGesture)
    client.pushes.put_nowait(pushed if gesture else ("fixture-1", pushed))
    await hass.async_block_till_done()


async def _until(
    hass: HomeAssistant, entity_id: str, reached: Callable[[State], bool]
) -> None:
    """Wait for a push that an executor thread read to reach the entity."""
    done = asyncio.Event()

    @callback
    def check(_event: Event | None = None) -> None:
        if reached(hass.states.get(entity_id)):
            done.set()

    unsubscribe = async_track_state_change_event(hass, entity_id, check)
    check()
    try:
        async with asyncio.timeout(1):
            await done.wait()
    finally:
        unsubscribe()


async def _setup(hass: HomeAssistant, entry: MockConfigEntry, client: Mock) -> str:
    """Set up an entry and return its light entity ID."""
    entry.add_to_hass(hass)
    with patch("custom_components.enody.EnodyClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    assert sorted(entity.domain for entity in entities) == [EVENT_DOMAIN, LIGHT_DOMAIN]
    return next(
        entity.entity_id for entity in entities if entity.domain == LIGHT_DOMAIN
    )


def _gesture_entity_id(hass: HomeAssistant) -> str:
    """Return the entity ID of the lamp's gesture events."""
    return er.async_get(hass).async_get_entity_id(
        EVENT_DOMAIN, DOMAIN, f"{HOST_ID}_gesture"
    )


async def test_setup_creates_one_light_that_shows_pushes(hass: HomeAssistant) -> None:
    """Setup creates the minimal entity and device model."""
    entry = _entry()
    client = _client()

    entity_id = await _setup(hass, entry, client)

    assert entry.title == DEVICE_INFO.name
    assert entry.runtime_data.client is client
    state = hass.states.get(entity_id)
    assert state.state == STATE_UNKNOWN
    assert "assumed_state" not in state.attributes
    assert state.attributes[ATTR_SUPPORTED_FEATURES] & LightEntityFeature.TRANSITION

    await _push(hass, client, EnodyFixtureState(0.5, 2700.0, None))
    state = hass.states.get(entity_id)
    assert state.state == "on"
    assert state.attributes[ATTR_BRIGHTNESS] == 128
    assert state.attributes[ATTR_COLOR_TEMP_KELVIN] == 2700

    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert len(devices) == 1
    assert devices[0].identifiers == {(DOMAIN, HOST_ID)}
    assert devices[0].sw_version == "0.2.0"


async def test_on_off_on_services_reuse_sdk_connection(hass: HomeAssistant) -> None:
    """The real adapter shares one runtime across services, polls and pushes."""
    pushes: queue.Queue[Any] = queue.Queue()

    def next_event(timeout: float) -> Any:
        try:
            push = pushes.get(timeout=timeout)
        except queue.Empty:
            return None
        if push is None:
            raise RuntimeError("Canceled")
        return push

    fixture = Mock()
    fixture.identifier.return_value = "fixture-1"
    fixture.display.side_effect = lambda configuration, flux: pushes.put(
        SimpleNamespace(resource="fixture-1", state=(configuration, flux))
    )
    host = Mock()
    host.identifier.return_value = HOST_ID
    host.version.return_value = "0.3.0"
    host.fixtures.return_value = [fixture]
    runtime = Mock()
    runtime.host.return_value = host
    runtime.is_connected.return_value = True
    runtime.next_event.side_effect = next_event
    runtime.disconnect.side_effect = lambda: pushes.put(None)
    sdk = Mock()
    sdk.WifiConnection.runtime_from_endpoint.return_value = runtime
    sdk.Configuration.blackbody.side_effect = lambda cct: SimpleNamespace(
        cct=cct, chromaticity=None
    )
    sdk.Flux.relative.side_effect = lambda value: SimpleNamespace(value=value)
    entry = _entry()
    entry.add_to_hass(hass)

    with patch("custom_components.enody.api._load_enody", return_value=sdk):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        entity_id = er.async_get(hass).async_get_entity_id(
            LIGHT_DOMAIN, DOMAIN, f"{HOST_ID}_fixture-1"
        )
        assert runtime.subscribe.call_args_list == [
            call(FIXTURE_STATE_SUBJECT),
            call(f"{GESTURE_SUBJECT}.*"),
        ]
        for service, expected in (
            (SERVICE_TURN_ON, "on"),
            (SERVICE_TURN_OFF, "off"),
            (SERVICE_TURN_ON, "on"),
        ):
            await hass.services.async_call(
                LIGHT_DOMAIN,
                service,
                {ATTR_ENTITY_ID: entity_id},
                blocking=True,
            )
            await _until(hass, entity_id, lambda state, on=expected: state.state == on)
        pushes.put(
            SimpleNamespace(
                subject=f"{GESTURE_SUBJECT}.hold",
                resource=None,
                state=None,
                tap_count=2,
            )
        )
        await _until(
            hass,
            _gesture_entity_id(hass),
            lambda state: (
                state.attributes.get(ATTR_EVENT_TYPE) == "hold"
                and state.attributes.get(ATTR_TAP_COUNT) == 2
            ),
        )
        await entry.runtime_data.async_refresh()
        assert hass.states.get(entity_id).state == "on"
        sdk.WifiConnection.runtime_from_endpoint.assert_called_once()
        runtime.connect.assert_called_once()
        runtime.disconnect.assert_not_called()
        assert fixture.display.call_count == 3

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        runtime.disconnect.assert_called_once()


@pytest.mark.parametrize("transition", [None, 0, 2.5])
async def test_light_actions_wait_for_one_device_command(
    hass: HomeAssistant, transition: float | None
) -> None:
    """Light actions await one command and update state afterward."""
    entry = _entry()
    client = _client()
    entity_id = await _setup(hass, entry, client)

    await hass.services.async_call(
        LIGHT_DOMAIN,
        SERVICE_TURN_ON,
        {
            ATTR_ENTITY_ID: entity_id,
            ATTR_BRIGHTNESS: 128,
            ATTR_COLOR_TEMP_KELVIN: 3000,
            **({ATTR_TRANSITION: transition} if transition is not None else {}),
        },
        blocking=True,
    )

    client.async_display_fixture.assert_awaited_once_with(
        "fixture-1",
        128 / 255,
        color_temp_kelvin=3000,
        xy_color=None,
        transition=transition or 0,
    )
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "on"
    assert hass.states.get(entity_id).attributes[ATTR_BRIGHTNESS] == 128

    client.async_display_fixture.reset_mock()
    await hass.services.async_call(
        LIGHT_DOMAIN,
        SERVICE_TURN_OFF,
        {
            ATTR_ENTITY_ID: entity_id,
            **({ATTR_TRANSITION: transition} if transition is not None else {}),
        },
        blocking=True,
    )

    client.async_display_fixture.assert_awaited_once_with(
        "fixture-1",
        0,
        color_temp_kelvin=3000,
        xy_color=None,
        transition=transition or 0,
    )
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "off"


@pytest.mark.parametrize("transition", [0, 1.25])
async def test_light_xy_action_uses_one_device_command(
    hass: HomeAssistant, transition: float
) -> None:
    """XY color and brightness share one command, including during fades."""
    entry = _entry()
    client = _client()
    entity_id = await _setup(hass, entry, client)

    await hass.services.async_call(
        LIGHT_DOMAIN,
        SERVICE_TURN_ON,
        {
            ATTR_ENTITY_ID: entity_id,
            ATTR_BRIGHTNESS: 64,
            ATTR_XY_COLOR: (0.25, 0.35),
            ATTR_TRANSITION: transition,
        },
        blocking=True,
    )

    client.async_display_fixture.assert_awaited_once_with(
        "fixture-1",
        64 / 255,
        color_temp_kelvin=None,
        xy_color=(0.25, 0.35),
        transition=transition,
    )
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).attributes[ATTR_XY_COLOR] == (0.25, 0.35)


@pytest.mark.parametrize("transition", [0, 2.5])
async def test_light_failure_reaches_the_service_caller(
    hass: HomeAssistant, transition: float
) -> None:
    """Failed I/O raises and does not publish a successful state."""
    entry = _entry()
    client = _client()
    client.async_display_fixture.side_effect = EnodyCannotConnect("offline")
    entity_id = await _setup(hass, entry, client)
    client.async_get_info.side_effect = EnodyCannotConnect("offline")

    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            LIGHT_DOMAIN,
            SERVICE_TURN_ON,
            {
                ATTR_ENTITY_ID: entity_id,
                ATTR_BRIGHTNESS: 128,
                ATTR_TRANSITION: transition,
            },
            blocking=True,
        )

    assert hass.states.get(entity_id).state == STATE_UNAVAILABLE

    client.async_display_fixture.side_effect = None
    client.async_get_info.side_effect = None
    await entry.runtime_data.async_refresh()
    assert hass.states.get(entity_id).state == STATE_UNKNOWN


async def test_failed_command_keeps_a_reachable_light_available(
    hass: HomeAssistant,
) -> None:
    """Home Assistant skips unavailable lights, so recovery cannot wait a poll."""
    entry = _entry()
    client = _client()
    client.async_display_fixture.side_effect = EnodyCannotConnect("response lost")
    entity_id = await _setup(hass, entry, client)

    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            LIGHT_DOMAIN,
            SERVICE_TURN_ON,
            {ATTR_ENTITY_ID: entity_id},
            blocking=True,
        )

    assert hass.states.get(entity_id).state == STATE_UNKNOWN


@pytest.mark.parametrize("transition", [0, 2.5])
async def test_turn_off_failure_preserves_the_on_state(
    hass: HomeAssistant, transition: float
) -> None:
    """A failed off command is reported without publishing an off state."""
    entry = _entry()
    client = _client()
    entity_id = await _setup(hass, entry, client)

    await hass.services.async_call(
        LIGHT_DOMAIN,
        SERVICE_TURN_ON,
        {ATTR_ENTITY_ID: entity_id},
        blocking=True,
    )
    await hass.async_block_till_done()
    client.async_display_fixture.side_effect = EnodyCannotConnect("offline")
    client.async_get_info.side_effect = EnodyCannotConnect("offline")

    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            LIGHT_DOMAIN,
            SERVICE_TURN_OFF,
            {ATTR_ENTITY_ID: entity_id, ATTR_TRANSITION: transition},
            blocking=True,
        )

    assert hass.states.get(entity_id).state == STATE_UNAVAILABLE

    client.async_display_fixture.side_effect = None
    client.async_get_info.side_effect = None
    await entry.runtime_data.async_refresh()
    assert hass.states.get(entity_id).state == "on"


@pytest.mark.parametrize("service", [SERVICE_TURN_ON, SERVICE_TURN_OFF])
async def test_state_comes_from_the_push_not_the_command(
    hass: HomeAssistant, service: str
) -> None:
    """A fade, pending or finished, changes nothing until the fixture pushes."""
    entry = _entry()
    client = _client()
    entity_id = await _setup(hass, entry, client)
    started = asyncio.Event()
    completed = asyncio.Event()

    async def wait_for_device(*args: object, **kwargs: object) -> None:
        started.set()
        await completed.wait()

    client.async_display_fixture.side_effect = wait_for_device
    task = asyncio.create_task(
        hass.services.async_call(
            LIGHT_DOMAIN,
            service,
            {ATTR_ENTITY_ID: entity_id, ATTR_TRANSITION: 2.5},
            blocking=True,
        )
    )
    try:
        await asyncio.wait_for(started.wait(), 1)
        assert not task.done()
        assert hass.states.get(entity_id).state == STATE_UNKNOWN
        client.async_display_fixture.assert_awaited_once()
    finally:
        completed.set()
        await asyncio.wait_for(task, 1)
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == STATE_UNKNOWN

    on = service == SERVICE_TURN_ON
    await _push(hass, client, EnodyFixtureState(1.0 if on else 0.0, 2700.0, None))
    assert hass.states.get(entity_id).state == ("on" if on else "off")


async def test_taps_on_the_lamp_reach_home_assistant(hass: HomeAssistant) -> None:
    """A push with no command behind it shows on, off and the new colour."""
    entry = _entry()
    client = _client()
    entity_id = await _setup(hass, entry, client)

    await _push(hass, client, EnodyFixtureState(1.0, None, (0.3127, 0.329)))
    state = hass.states.get(entity_id)
    assert state.state == "on"
    assert state.attributes[ATTR_BRIGHTNESS] == 255
    assert state.attributes[ATTR_XY_COLOR] == (0.3127, 0.329)

    await _push(hass, client, EnodyFixtureState(0.0, None, (0.3127, 0.329)))
    assert hass.states.get(entity_id).state == "off"

    await _push(hass, client, EnodyFixtureState(0.001, 2200.0, None))
    state = hass.states.get(entity_id)
    assert state.state == "on"
    assert state.attributes[ATTR_BRIGHTNESS] == 1
    assert state.attributes[ATTR_COLOR_TEMP_KELVIN] == 2200
    client.async_display_fixture.assert_not_awaited()


async def test_gestures_on_the_lamp_fire_its_event_entity(hass: HomeAssistant) -> None:
    """Each gesture the lamp pushes fires its event entity once, in order."""
    entry = _entry()
    client = _client()
    light_id = await _setup(hass, entry, client)
    gesture_id = _gesture_entity_id(hass)
    assert hass.states.get(gesture_id).state == STATE_UNKNOWN
    assert hass.states.get(gesture_id).attributes[ATTR_EVENT_TYPES] == GESTURES
    fired: list[tuple[str, int | None]] = []

    @callback
    def record(event: Event) -> None:
        attributes = event.data["new_state"].attributes
        fired.append((attributes[ATTR_EVENT_TYPE], attributes.get(ATTR_TAP_COUNT)))

    unsubscribe = async_track_state_change_event(hass, gesture_id, record)
    gestures = [("tap", 2), ("hold", 3), ("hold_end", None), ("tap", 2)]
    for event_type, tap_count in gestures:
        await _push(hass, client, EnodyGesture(event_type, tap_count))
    await hass.async_block_till_done()
    unsubscribe()

    assert fired == gestures
    assert hass.states.get(light_id).state == STATE_UNKNOWN


async def test_gestures_the_entity_does_not_know_fire_nothing(
    hass: HomeAssistant,
) -> None:
    """A gesture from newer firmware is ignored."""
    entry = _entry()
    client = _client()
    await _setup(hass, entry, client)
    gesture_id = _gesture_entity_id(hass)

    await _push(hass, client, EnodyGesture("swipe", None))
    assert hass.states.get(gesture_id).state == STATE_UNKNOWN

    await _push(hass, client, EnodyGesture("tap", 1))
    assert hass.states.get(gesture_id).attributes[ATTR_EVENT_TYPE] == "tap"


async def test_turn_on_restores_the_brightness_before_off(
    hass: HomeAssistant,
) -> None:
    """An off push keeps the last brightness for the next plain turn on."""
    entry = _entry()
    client = _client()
    entity_id = await _setup(hass, entry, client)
    await _push(hass, client, EnodyFixtureState(0.5, 2700.0, None))
    await _push(hass, client, EnodyFixtureState(0.0, 2700.0, None))

    await hass.services.async_call(
        LIGHT_DOMAIN,
        SERVICE_TURN_ON,
        {ATTR_ENTITY_ID: entity_id},
        blocking=True,
    )

    client.async_display_fixture.assert_awaited_once_with(
        "fixture-1",
        128 / 255,
        color_temp_kelvin=2700,
        xy_color=None,
        transition=0,
    )


async def test_turn_off_keeps_the_colour_the_lamp_pushed(
    hass: HomeAssistant,
) -> None:
    """Off dims to zero in the current colour instead of the equal-flux mix."""
    entry = _entry()
    client = _client()
    entity_id = await _setup(hass, entry, client)
    await _push(hass, client, EnodyFixtureState(0.5, None, (0.25, 0.35)))

    await hass.services.async_call(
        LIGHT_DOMAIN,
        SERVICE_TURN_OFF,
        {ATTR_ENTITY_ID: entity_id, ATTR_TRANSITION: 1.5},
        blocking=True,
    )

    client.async_display_fixture.assert_awaited_once_with(
        "fixture-1",
        0,
        color_temp_kelvin=None,
        xy_color=(0.25, 0.35),
        transition=1.5,
    )
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "off"


async def test_turn_on_after_a_fade_to_off_restores_the_level_before_it(
    hass: HomeAssistant,
) -> None:
    """A fade pushes its steps; a plain turn on returns to the level before it."""
    entry = _entry()
    client = _client()
    entity_id = await _setup(hass, entry, client)
    await _push(hass, client, EnodyFixtureState(0.8, 2700.0, None))

    async def fade(fixture_id: str, flux: float, **kwargs: object) -> None:
        for step in (0.6, 0.4, 0.2):
            await _push(hass, client, EnodyFixtureState(step, 2700.0, None))
        client.pushes.put_nowait((fixture_id, EnodyFixtureState(flux, 2700.0, None)))

    client.async_display_fixture.side_effect = fade
    await hass.services.async_call(
        LIGHT_DOMAIN,
        SERVICE_TURN_OFF,
        {ATTR_ENTITY_ID: entity_id, ATTR_TRANSITION: 3},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "off"

    client.async_display_fixture.side_effect = None
    client.async_display_fixture.reset_mock()
    await hass.services.async_call(
        LIGHT_DOMAIN,
        SERVICE_TURN_ON,
        {ATTR_ENTITY_ID: entity_id},
        blocking=True,
    )

    client.async_display_fixture.assert_awaited_once_with(
        "fixture-1",
        204 / 255,
        color_temp_kelvin=2700,
        xy_color=None,
        transition=0,
    )


async def test_ended_push_session_refreshes_availability(
    hass: HomeAssistant,
) -> None:
    """A push stream that ends makes the coordinator check the device at once."""
    entry = _entry()
    client = _client()
    entity_id = await _setup(hass, entry, client)
    await _push(hass, client, EnodyFixtureState(1.0, 2700.0, None))
    client.async_get_info.reset_mock()
    client.async_get_info.side_effect = EnodyCannotConnect("offline")

    client.pushes.put_nowait(EnodyCannotConnect("session ended"))
    await hass.async_block_till_done()

    client.async_get_info.assert_awaited_once()
    assert hass.states.get(entity_id).state == STATE_UNAVAILABLE

    client.async_get_info.side_effect = None
    await entry.runtime_data.async_refresh()
    assert hass.states.get(entity_id).state == "on"


async def test_coordinator_updates_entity_availability(hass: HomeAssistant) -> None:
    """Metadata refresh failures make entities unavailable until recovery."""
    entry = _entry()
    client = _client()
    entity_id = await _setup(hass, entry, client)
    coordinator = entry.runtime_data

    client.async_get_info.side_effect = EnodyCannotConnect("offline")
    await coordinator.async_refresh()

    assert hass.states.get(entity_id).state == STATE_UNAVAILABLE
    assert hass.states.get(_gesture_entity_id(hass)).state == STATE_UNAVAILABLE

    client.async_get_info.side_effect = None
    client.async_get_info.return_value = DEVICE_INFO
    await coordinator.async_refresh()

    assert hass.states.get(entity_id).state == STATE_UNKNOWN
    assert hass.states.get(_gesture_entity_id(hass)).state == STATE_UNKNOWN


async def test_setup_retries_when_device_is_offline(hass: HomeAssistant) -> None:
    """Initial connection failures put the entry into setup retry."""
    entry = _entry()
    client = _client()
    client.async_get_info.side_effect = EnodyCannotConnect("offline")
    entry.add_to_hass(hass)

    with patch("custom_components.enody.EnodyClient", return_value=client):
        assert not await hass.config_entries.async_setup(entry.entry_id)

    assert entry.state is ConfigEntryState.SETUP_RETRY
    client.async_disconnect.assert_awaited_once()


async def test_setup_fails_when_the_sdk_cannot_load(hass: HomeAssistant) -> None:
    """A missing or incompatible SDK is a permanent setup error."""
    entry = _entry()
    client = _client()
    client.async_get_info.side_effect = EnodyDependencyError("binary mismatch")
    entry.add_to_hass(hass)

    with patch("custom_components.enody.EnodyClient", return_value=client):
        assert not await hass.config_entries.async_setup(entry.entry_id)

    assert entry.state is ConfigEntryState.SETUP_ERROR
    client.async_disconnect.assert_awaited_once()


async def test_unload_removes_the_light(hass: HomeAssistant) -> None:
    """The integration unloads cleanly."""
    entry = _entry()
    client = _client()
    entity_id = await _setup(hass, entry, client)
    listener = entry.runtime_data.listener

    async def disconnect() -> None:
        assert listener.done() or listener.cancelling()

    client.async_disconnect.side_effect = disconnect

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.NOT_LOADED
    assert hass.states.get(entity_id).state == STATE_UNAVAILABLE
    client.async_disconnect.assert_awaited_once()
    assert listener.cancelled()


async def test_shutdown_disconnects_device(hass: HomeAssistant) -> None:
    """Home Assistant stopping closes the persistent device connection."""
    client = _client()
    await _setup(hass, _entry(), client)

    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()

    client.async_disconnect.assert_awaited_once()


async def test_failed_unload_keeps_device_connected(hass: HomeAssistant) -> None:
    """A still-loaded platform must retain its connection."""
    client = _client()
    entry = _entry()
    await _setup(hass, entry, client)
    with patch.object(
        hass.config_entries, "async_unload_platforms", return_value=False
    ):
        assert not await async_unload_entry(hass, entry)
    client.async_disconnect.assert_not_awaited()
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_platform_setup_failure_closes_connection(hass: HomeAssistant) -> None:
    """A connection opened during setup must not leak if the platform fails."""
    client = _client()
    entry = _entry()
    entry.add_to_hass(hass)
    with (
        patch("custom_components.enody.EnodyClient", return_value=client),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            side_effect=RuntimeError("platform setup failed"),
        ),
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)
    client.async_disconnect.assert_awaited_once()
