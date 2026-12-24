# SPDX-FileCopyrightText: 2026 Jonas Kruse
# SPDX-FileCopyrightText: 2026 Sebastian Bachmann
#
# SPDX-License-Identifier: MIT

DOMAIN = "wiener_netze_smart_meter"

CONF_CLIENT_ID = "client_id"
CONF_CLIENT_SECRET = "client_secret"
CONF_API_KEY = "api_key"

# Optional: entity_id of a price sensor giving the all-in price (e.g. the EPEX
# Spot "total price" sensor). When set, hourly cost statistics are computed.
CONF_PRICE_ENTITY = "price_entity_id"

# Home Assistant retries a failed setup within minutes. Wait this long instead
# when the API has rate limited us.
RATE_LIMIT_SETUP_RETRY_SECONDS = 3600

# Currency of the price entity / cost statistics.
COST_CURRENCY = "EUR"

# Hours between fetches, and the optional local time of day ("HH:MM:SS") of the
# first one. Without a first time, the interval counts from the last fetch.
CONF_UPDATE_INTERVAL = "update_interval_hours"
CONF_FIRST_FETCH_TIME = "first_fetch_time"
DEFAULT_UPDATE_INTERVAL_HOURS = 12
MIN_UPDATE_INTERVAL_HOURS = 1
MAX_UPDATE_INTERVAL_HOURS = 24

# Days of quarter-hour history to pull on first run (no statistics yet).
# Raise for more historical backfill on the Energy dashboard.
BACKFILL_DAYS = 30

# Days to compare with the API again on every fetch, because estimated values
# can be replaced and missing ones can arrive later. Costs no extra request.
RECHECK_DAYS = 14

# Import of older data. The start date and whether to delete the statistics are kept
# in the entry's data until the import is done, so that it survives restarts.
CONF_IMPORT_HISTORY = "import_history"
CONF_IMPORT_FROM = "import_from"
CONF_DELETE_EXISTING = "delete_existing"

# The API seems to provide three years at most (tried in December 2026, but not
# documented), so this is both the default and the limit of an import. Below it: days
# per request.
HISTORY_DAYS = 3 * 365
HISTORY_CHUNK_DAYS = 90

# Do not warn about days that do not match the meter reading until they are this
# old, as the data of the latest days may still be incomplete.
MISMATCH_WARNING_DAYS = 3
