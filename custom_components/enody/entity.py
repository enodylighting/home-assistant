"""Base entity for Enody devices."""

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER, MODEL
from .coordinator import EnodyCoordinator


class EnodyEntity(CoordinatorEntity[EnodyCoordinator]):
    """An entity of an Enody device."""

    _attr_has_entity_name = True

    @property
    def device_info(self) -> DeviceInfo:
        """Return current device registry information."""
        info = self.coordinator.data
        return DeviceInfo(
            identifiers={(DOMAIN, info.host_id)},
            manufacturer=MANUFACTURER,
            model=MODEL,
            name=info.name,
            serial_number=info.serial_number,
            sw_version=info.firmware_version,
        )
