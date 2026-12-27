"""Constants for the Kiwibit integration."""

DOMAIN = "kiwibit"

CONF_REGION = "region"
CONF_COUNTRY = "country"
CONF_LANGUAGE = "language"

DEFAULT_REGION = "eu"
DEFAULT_COUNTRY = "DE"
DEFAULT_LANGUAGE = "de"
REGIONS = ["eu", "us"]

# Options (Configure button of the integration).
CONF_RECORD = "record"
CONF_RETENTION_DAYS = "retention_days"
# What can be kept locally: the event types of the cloud library plus the live views.
RECORD_CHOICES = ["bird", "ring", "person", "vehicle", "pet", "package", "motion", "live"]
# Live recording goes through go2rtc, which has no data channel for "startLive": opt-in.
DEFAULT_RECORD = [t for t in RECORD_CHOICES if t != "live"]
DEFAULT_RETENTION_DAYS = 7
# Like a dashcam: above this size the oldest recordings go first, locked ones never. 0 = no limit.
CONF_MAX_GB = "max_gb"
DEFAULT_MAX_GB = 10
# Choices offered in the options; 0 = never delete (manual cleanup).
RETENTION_CHOICES = [1, 3, 7, 14, 30, 90, 180, 365, 0]
# Extra choice that asks for a number of days in a second step.
RETENTION_CUSTOM = "custom"
MAX_CUSTOM_DAYS = 3650

# Cloud polling. Reading the device list, cover images and the event library does not
# wake battery cameras.
UPDATE_INTERVAL_S = 20
# After failed polls the interval doubles up to this, so that a struggling or limiting cloud is left alone.
MAX_UPDATE_INTERVAL_S = 600
# Signal strength etc. come from the per-camera detail call, read less often.
DETAIL_INTERVAL_S = 600
# Period of the cloud's own bird summary.
BIRD_SUMMARY_DAYS = 60
# Page size and page limit when reading the library.
LIBRARY_PAGE = 50
LIBRARY_MAX_PAGES = 10
# Events newer than this keep the "recent event" binary sensor on.
RECENT_EVENT_S = 120
# How far back the library is read on each poll.
LIBRARY_WINDOW_S = 25 * 3600

# Longest live session; battery cameras stay awake while it is open.
LIVE_MAX_S = 5 * 60

# Battery trend: change of the charge level over the last hours, once there is half an hour of data.
TREND_WINDOW_S = 3 * 3600
TREND_MIN_S = 1800
# A larger step between two polls is a changed battery or a reconnect, not (dis)charging.
TREND_MAX_STEP = 10

# Data channel name the HA frontend creates; the camera expects one in the offer.
DATA_CHANNEL = "dataChannel"

# The app starts the picture with this command on the data channel; the bundled live card sends it too.

def recorded_types(options) -> set[str]:  # noqa: ANN001
    """What the user chose to keep."""
    return set(options.get(CONF_RECORD, DEFAULT_RECORD))
