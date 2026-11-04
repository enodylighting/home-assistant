"""Event platform for the gestures made on Enody devices."""

from homeassistant.components.event import EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import EnodyConfigEntry
from .api import EnodyGesture
from .const import ATTR_TAP_COUNT, GESTURES
from .coordinator import EnodyCoordinator
from .entity import EnodyEntity

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EnodyConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the gesture event entity of an Enody device."""
    async_add_entities([EnodyGestureEvent(entry.runtime_data)])


class EnodyGestureEvent(EnodyEntity, EventEntity):
    """The gestures someone makes on an Enody device."""

    _attr_event_types = GESTURES
    _attr_translation_key = "gesture"

    def __init__(self, coordinator: EnodyCoordinator) -> None:
        """Initialize the gesture events of one device."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.data.host_id}_gesture"

    async def async_added_to_hass(self) -> None:
        """Follow the gestures the device pushes."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, self.coordinator.gesture_signal, self._handle_gesture
            )
        )

    @callback
    def _handle_gesture(self, gesture: EnodyGesture) -> None:
        """Fire a gesture made on the device; ignore any this does not know."""
        if gesture.event_type in self.event_types:
            attributes = None
            if gesture.tap_count is not None:
                attributes = {ATTR_TAP_COUNT: gesture.tap_count}
            self._trigger_event(gesture.event_type, attributes)
            self.async_write_ha_state()
