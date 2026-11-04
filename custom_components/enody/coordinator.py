"""Coordinator for the Enody integration."""

from asyncio import Task
from datetime import timedelta
from logging import getLogger

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    EnodyClient,
    EnodyDependencyError,
    EnodyDeviceInfo,
    EnodyError,
    EnodyFixtureState,
)
from .const import DEFAULT_SCAN_INTERVAL_SECONDS, DOMAIN

LOGGER = getLogger(__name__)


class EnodyCoordinator(DataUpdateCoordinator[EnodyDeviceInfo]):
    """Refresh Enody device metadata and availability, and follow pushes."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: EnodyClient,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL_SECONDS),
            always_update=False,
        )
        self.client = client
        self.states: dict[str, EnodyFixtureState] = {}
        self.listener: Task[None] | None = None

    async def _async_update_data(self) -> EnodyDeviceInfo:
        """Fetch current device metadata."""
        try:
            return await self.client.async_get_info()
        except EnodyDependencyError as err:
            raise ConfigEntryError(
                translation_domain=DOMAIN,
                translation_key="dependency_error",
            ) from err
        except EnodyError as err:
            raise UpdateFailed("Unable to communicate with the Enody device") from err

    async def async_listen(self) -> None:
        """Show each fixture state the device pushes, until cancelled."""
        while True:
            try:
                push = await self.client.async_next_state()
            except EnodyError:
                LOGGER.debug("Enody push session ended", exc_info=True)
                await self.async_request_refresh()
                continue
            if push is not None:
                fixture_id, state = push
                self.states[fixture_id] = state
                self.async_update_listeners()
