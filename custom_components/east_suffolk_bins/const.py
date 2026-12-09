from datetime import timedelta

DOMAIN = "east_suffolk_bins"
CONF_UPRN = "uprn"
DEFAULT_DAYS = 28
UPDATE_INTERVAL = timedelta(hours=4)
# How long cached collections may be served while the council API is failing.
STALE_MAX_AGE = timedelta(days=7)
