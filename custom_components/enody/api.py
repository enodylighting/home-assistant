"""Small async adapter around enody-py's blocking WiFi API."""

import importlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from logging import getLogger
from threading import Condition, Lock
from typing import Any

from homeassistant.core import HomeAssistant

from .const import (
    FIXTURE_STATE_SUBJECT,
    GESTURE_SUBJECT,
    MODEL,
    PUSH_WAIT_TIMEOUT_SECONDS,
)

ApprovalCallback = Callable[[str], None]
LOGGER = getLogger(__name__)


class EnodyError(Exception):
    """Base error for Enody integration failures."""


class EnodyDependencyError(EnodyError):
    """Raised when enody-py cannot be imported."""


class EnodyCannotConnect(EnodyError):
    """Raised when an Enody device cannot be reached."""


class EnodyPairingError(EnodyError):
    """Raised when an Enody device cannot be paired."""


@dataclass(frozen=True)
class EnodyDeviceInfo:
    """Device metadata used by Home Assistant."""

    host_id: str
    firmware_version: str | None
    fixture_ids: tuple[str, ...]

    @property
    def serial_number(self) -> str:
        """Return the serial number shown by Home Assistant."""
        return self.host_id.upper()

    @property
    def name(self) -> str:
        """Return the device name shown by Home Assistant."""
        return f"Enody {MODEL} {self.serial_number[:8]}"


@dataclass(frozen=True)
class EnodyFixtureState:
    """A fixture's target as the device pushed it."""

    flux: float
    color_temp_kelvin: float | None
    xy_color: tuple[float, float] | None


@dataclass(frozen=True)
class EnodyGesture:
    """A gesture made on the device, and how many taps a tap or a hold took."""

    event_type: str
    tap_count: int | None


def _load_enody() -> Any:
    """Import enody-py lazily in an executor thread."""
    try:
        return importlib.import_module("enody")
    except Exception as err:
        raise EnodyDependencyError("Unable to import enody-py") from err


def _read_live_host(runtime: Any) -> Any:
    """Ask the device for host info, past the SDK's Python cache.

    enody==0.3.1 caches Runtime.host() in Python and reports a dead socket as
    connected, so a real request is the only way to learn a session has died.
    This reaches for a private attribute: recheck it when the SDK pin changes.
    """
    return runtime._runtime_rs.host()


def pair_device_sync(
    endpoint: str,
    on_approval: ApprovalCallback | None = None,
) -> dict[str, Any]:
    """Pair with a device and return its verified token."""
    enody = _load_enody()
    try:
        token = enody.generate_wifi_token(
            endpoint=endpoint,
            on_approval=on_approval,
            verify=True,
            save=False,
        )
        token_data = token.to_dict()
        if not isinstance(token_data, dict) or not token_data.get("host_id"):
            raise ValueError("The generated token has no host ID")
        return token_data
    except Exception as err:
        raise EnodyPairingError("Unable to pair with the Enody device") from err


class EnodyClient:
    """Run blocking enody-py calls in Home Assistant's executor."""

    def __init__(
        self,
        hass: HomeAssistant,
        token_data: dict[str, Any],
        endpoint: str,
    ) -> None:
        """Initialize the client."""
        self._hass = hass
        self._token_data = token_data
        self._endpoint = endpoint
        self._lock = Lock()
        self._session_changed = Condition(self._lock)
        self._runtime: Any | None = None

    async def async_get_info(self) -> EnodyDeviceInfo:
        """Return current device metadata."""
        return await self._hass.async_add_executor_job(self._get_info_sync)

    def _get_info_sync(self) -> EnodyDeviceInfo:
        """Read host and fixture metadata."""
        with self._lock, self._connected_runtime() as (_enody, runtime):
            host = runtime.host()
            version = host.version()
            return EnodyDeviceInfo(
                host_id=str(host.identifier()).strip().lower(),
                firmware_version=str(version) if version is not None else None,
                fixture_ids=tuple(
                    str(fixture.identifier()) for fixture in host.fixtures()
                ),
            )

    async def async_display_fixture(
        self,
        fixture_id: str,
        flux: float,
        *,
        color_temp_kelvin: int | None = None,
        xy_color: tuple[float, float] | None = None,
        transition: float = 0,
    ) -> None:
        """Set a fixture target, optionally with a device-side transition."""
        await self._hass.async_add_executor_job(
            self._display_fixture_sync,
            fixture_id,
            flux,
            color_temp_kelvin,
            xy_color,
            transition,
        )

    def _display_fixture_sync(
        self,
        fixture_id: str,
        flux: float,
        color_temp_kelvin: int | None,
        xy_color: tuple[float, float] | None,
        transition: float,
    ) -> None:
        """Send one command and wait for the device to finish."""
        with self._lock, self._connected_runtime() as (enody, runtime):
            fixtures = {
                str(fixture.identifier()): fixture
                for fixture in runtime.host().fixtures()
            }
            if fixture_id not in fixtures:
                raise EnodyCannotConnect(f"Fixture {fixture_id} is unavailable")

            fixture = fixtures[fixture_id]
            configuration = _configuration(enody, color_temp_kelvin, xy_color)
            target_flux = enody.Flux.relative(max(0.0, min(1.0, flux)))
            if transition == 0:
                fixture.display(configuration, target_flux)
            else:
                fixture.transition(
                    enody.Transition.linear(configuration, target_flux, transition)
                )

    async def async_next_push(
        self,
    ) -> tuple[str, EnodyFixtureState] | EnodyGesture | None:
        """Wait for a fixture state or gesture the device pushes, or None."""
        return await self._hass.async_add_executor_job(self._next_push_sync)

    def _next_push_sync(self) -> tuple[str, EnodyFixtureState] | EnodyGesture | None:
        """Wait on the open session without the lock, so commands go on.

        Only polls and commands open sessions. A session this client closed
        or replaced ends the wait quietly; one that ended by itself is closed.
        A state comes back with its fixture. A gesture is made on the device,
        not a fixture, so it comes back alone: its event type, such as tap,
        and its tap count.
        """
        with self._lock:
            if self._runtime is None:
                self._session_changed.wait(PUSH_WAIT_TIMEOUT_SECONDS)
            runtime = self._runtime
        if runtime is None:
            return None
        try:
            event = runtime.next_event(PUSH_WAIT_TIMEOUT_SECONDS)
        except Exception as err:
            with self._lock:
                if self._runtime is not runtime:
                    return None
                self._disconnect_locked()
            raise EnodyCannotConnect("The Enody session ended") from err
        if event is None:
            return None
        if event.state is None:
            parent, _, gesture = event.subject.rpartition(".")
            if parent != GESTURE_SUBJECT:
                return None
            return EnodyGesture(gesture.replace("-", "_"), event.tap_count)
        if event.resource is None:
            return None
        configuration, flux = event.state
        chromaticity = configuration.chromaticity
        return str(event.resource), EnodyFixtureState(
            flux=float(flux.value),
            color_temp_kelvin=configuration.cct,
            xy_color=(
                (chromaticity.x, chromaticity.y) if chromaticity is not None else None
            ),
        )

    @contextmanager
    def _connected_runtime(self) -> Iterator[tuple[Any, Any]]:
        """Reuse a connection proven alive and discard it only on failure.

        The proof comes before any command, so a dead session costs one
        reconnect and a command is never sent twice.
        """
        try:
            enody = _load_enody()
            reused = self._runtime is not None
            try:
                self._prove_runtime_locked(enody)
            except Exception:
                if not reused:
                    raise
                LOGGER.debug("Enody session is dead, reconnecting", exc_info=True)
                self._disconnect_locked()
                self._prove_runtime_locked(enody)
            yield enody, self._runtime
        except EnodyError:
            self._disconnect_locked()
            raise
        except Exception as err:
            self._disconnect_locked()
            raise EnodyCannotConnect(
                "Unable to communicate with the Enody device"
            ) from err

    def _prove_runtime_locked(self, enody: Any) -> None:
        """Open a subscribed connection if there is none, then read from it.

        The subscriptions push the current state first, then every change and
        every gesture.
        """
        if self._runtime is not None and not self._runtime.is_connected():
            self._disconnect_locked()
        if self._runtime is None:
            token = enody.Token.from_dict(self._token_data)
            self._runtime = enody.WifiConnection.runtime_from_endpoint(
                token,
                self._endpoint,
            )
            self._runtime.connect()
            self._runtime.subscribe(FIXTURE_STATE_SUBJECT)
            self._runtime.subscribe(f"{GESTURE_SUBJECT}.*")
            self._session_changed.notify_all()
        _read_live_host(self._runtime)

    async def async_disconnect(self) -> None:
        """Close the connection after any pending device work finishes."""
        await self._hass.async_add_executor_job(self._disconnect_sync)

    def _disconnect_sync(self) -> None:
        """Serialize cleanup with commands and metadata polling."""
        with self._lock:
            self._disconnect_locked()

    def _disconnect_locked(self) -> None:
        """Close and forget the runtime while the executor lock is held."""
        runtime, self._runtime = self._runtime, None
        self._session_changed.notify_all()
        if runtime is not None:
            try:
                runtime.disconnect()
            except Exception:
                LOGGER.debug("Failed to disconnect Enody runtime", exc_info=True)


def _configuration(
    enody: Any,
    color_temp_kelvin: int | None,
    xy_color: tuple[float, float] | None,
) -> Any:
    """Build an enody-py color configuration."""
    if xy_color is not None:
        return enody.Configuration.chromatic(float(xy_color[0]), float(xy_color[1]))
    if color_temp_kelvin is not None:
        return enody.Configuration.blackbody(float(color_temp_kelvin))
    return enody.Configuration.flux()
