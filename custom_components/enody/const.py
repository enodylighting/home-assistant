"""Constants for the Enody integration."""

DOMAIN = "enody"
MANUFACTURER = "Enody"

CONF_ENDPOINT = "endpoint"
CONF_TOKEN = "token"

MODEL = "EP01"
DEFAULT_WIFI_PORT = 8788
DEFAULT_SCAN_INTERVAL_SECONDS = 30
FIXTURE_STATE_SUBJECT = "dev.enody.event.fixture.state"
GESTURE_SUBJECT = "dev.enody.event.runtime.gesture"
PUSH_WAIT_TIMEOUT_SECONDS = 30

# The gestures EP01 pushes, as event types: its subjects' last tokens in
# snake case. A tap or a hold fires with its tap count; a hold fires as it
# starts and ends with hold_end.
GESTURES = ["tap", "hold", "hold_end"]
ATTR_TAP_COUNT = "tap_count"

MIN_COLOR_TEMP_KELVIN = 1000
MAX_COLOR_TEMP_KELVIN = 5000
DEFAULT_COLOR_TEMP_KELVIN = 2700
DEFAULT_XY_COLOR = (0.3127, 0.3290)

PAIRING_PROGRESS_ACTION = "pair"
