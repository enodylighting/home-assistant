# Enody for Home Assistant

Local Home Assistant control for Enody EP01 lights.

Requires Home Assistant 2025.4.0 or newer and EP01 firmware 0.3.0 or newer.

The integration discovers EP01 devices over mDNS, pairs through the device's
physical approval flow, and exposes each fixture as a light with brightness,
color temperature, XY color control, and device-side transitions. Communication
stays on the local network.

## Install

[![Open your Home Assistant instance and open a repository inside Home Assistant Marketplace or HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=enodylighting&repository=home-assistant&category=integration)

1. Click the button above to open **Enody** in **Marketplace** (Home Assistant
   2026.11+) or **HACS** (older versions).
2. Install **Enody** and restart Home Assistant.
3. Open **Settings > Devices & services > Add integration**, then select
   **Enody**.

To add the repository manually instead of using the link, open **Settings >
Marketplace** (or **HACS** on older versions), open the menu and choose
**Custom repositories**, add `https://github.com/enodylighting/home-assistant`
as an **Integration**, then install **Enody** and restart Home Assistant.

## Install manually

Copy `custom_components/enody` into the `custom_components` directory in your
Home Assistant configuration, restart Home Assistant, and add **Enody** from
**Settings > Devices & services**.

## Pair a device

Home Assistant normally discovers an EP01 automatically. You can also enter its
local endpoint manually, such as `192.168.1.50:8788` or `ep01.local:8788`.

When pairing starts, follow the approval instruction shown by Home Assistant and
confirm it on the device. The integration stores the resulting local token in
the Home Assistant config entry.

If the device address or token changes, open the integration entry's menu and
choose **Reconfigure** to pair it again.

## Behavior

- Each Home Assistant action waits for one device command to finish.
- Device failures are returned to the caller instead of being hidden.
- Each poll and each action first reads from the device, reconnecting once if
  the session has died, for example after the lamp restarts. A failed action
  refreshes availability at once and is never sent twice, because the lamp may
  already have applied it.
- Each session subscribes to the lamp's fixture state and gestures, so the light
  shows what the lamp reports: its state when the session opens, then every
  change, including taps on the lamp and other apps. A command changes the light
  only through the push that follows it. The 30 second poll stays as a watchdog
  that proves the session and reconnects after the lamp restarts; a push stream
  that ends checks the lamp at once.
- The `transition` parameter on `light.turn_on` and `light.turn_off` specifies a
  linear fade duration in seconds. Each fade sends one SDK Transition command;
  the device performs the interpolation. Home Assistant waits for completion
  before the action returns. Commands to the same device are serialized.
- Each lamp also has a **Gesture** event entity, described below.
- Omitting `transition`, or setting it to `0`, sends one immediate display command.
- Turning a light off dims it to zero in its current colour, so a tap on the
  lamp brings it back in that colour. A plain turn on brings it back at the
  brightness it had before, even after a fade to off.
- Device firmware must support the Transition API. Unsupported transitions are
  reported as service errors; the integration does not stream software updates.

For example, fade to warm white at half brightness over two seconds:

```yaml
action: light.turn_on
target:
  entity_id: light.enody_ep01
data:
  brightness: 128
  color_temp_kelvin: 2700
  transition: 2
```

## Gestures

The **Gesture** event entity fires each time someone touches the lamp, with the
gesture as its event type: `tap`, `hold`, for taps whose last is held, or
`hold_end`. A tap or a hold has how many taps it took in its `tap_count`
attribute: a double tap is a `tap` with a `tap_count` of 2, and a touch held
without a tap first is a `hold` with a `tap_count` of 1. A hold fires its event
once, as it starts, and `hold_end` when it is released; nothing fires while it
is held.

The lamp still acts on each gesture itself: a tap turns it on or off, a held
touch brightens it, and while it is on, double and triple taps and their holds
change its brightness or colour. An automation runs alongside, so double and
triple taps on a lamp that is off are free for automations.

For example, toggle another light with a double tap:

```yaml
triggers:
  - trigger: event.received
    target:
      entity_id: event.enody_ep01_gesture
    options:
      event_type:
        - tap
conditions:
  - condition: state
    entity_id: event.enody_ep01_gesture
    attribute: tap_count
    state: 2
actions:
  - action: light.toggle
    target:
      entity_id: light.living_room
```

On Home Assistant releases without the **Event received** trigger, use a state
trigger on the entity with conditions on its `event_type` and `tap_count`
attributes.

## Troubleshooting

Confirm that Home Assistant and the EP01 are on the same local network and that
TCP port `8788` is reachable. To collect diagnostic logs, add:

```yaml
logger:
  default: info
  logs:
    custom_components.enody: debug
    enody: debug
```

Restart Home Assistant, reproduce the problem, and attach the relevant log lines
to an issue. Tokens should never be included in logs or issue reports.

## Development

Use Python 3.13 to test the minimum supported Home Assistant version, 2025.4.0:

```bash
uv sync --python 3.13 --extra dev
uv run pytest
uv run ruff check custom_components tests
uv run ruff format --check custom_components tests
```

The development dependencies use one test-fixture pin for HA 2025.4.0. CI also
tests HA 2026.9.4 in a separate Python 3.14 environment; its fixture pin is kept
in the workflow, not in the development dependencies. The integration does not
require HA 2026 or override HA's `aiohttp` version.

The runtime dependency is pinned to `enody==0.3.1` in both `pyproject.toml` and
the Home Assistant manifest. This release speaks the nested command set of EP01
firmware 0.3.0 and refuses every command but host info on older firmware. It
exposes the device-side Transition API and releases the Python GIL during
blocking device operations. `enody==0.3.1` caches host info in Python and keeps
reporting a dead socket as connected, so `api._read_live_host()` calls the
private `runtime._runtime_rs.host()`. Recheck it, and the contract test in
`tests/test_sdk.py`, when updating the SDK pin.

## Releases

When updating the SDK dependency, keep both exact dependency pins in sync and
verify that the release provides Python 3.13- and 3.14-compatible `musllinux`
wheels for Home Assistant OS and Container on both `amd64` and `arm64`.

Before publishing a GitHub release, update `version` in
`custom_components/enody/manifest.json` to match the release tag. HACS uses
GitHub releases to offer updates to customers.
