"""Client for the official Wiener Netze Smart Meter API (WN_SMART_METER_API).

Based on wiener-netze-smart-meter-api 0.1.4 by tschoerk (MIT License),
https://github.com/tschoerk/Wiener-Netze-Smart-Meter-API

This is a production API that may block misbehaving clients, so only
connection problems and server errors are retried. Request URLs contain the
Zaehlpunkt: keep them, and the text of requests' exceptions, out of log
messages and errors.
"""

from __future__ import annotations

import logging
import time
from datetime import date, timedelta

import requests

_LOGGER = logging.getLogger(__name__)

TOKEN_URL = "https://log.wien/auth/realms/logwien/protocol/openid-connect/token"
BASE_URL = "https://api.wstw.at/gateway/WN_SMART_METER_API/1.0/"

# Range requested when no start date is given.
DEFAULT_HISTORY = timedelta(days=3 * 365)

# Renew the token this many seconds before it expires.
TOKEN_EXPIRY_MARGIN = 10


class WNAPIError(Exception):
    """Base class for all errors raised by WNAPIClient."""


class WNAPIAuthenticationError(WNAPIError):
    """The credentials or the API key were rejected."""


class WNAPIRequestError(WNAPIError):
    """A request failed for a reason other than authentication."""


class WNAPIRateLimitError(WNAPIRequestError):
    """The API asked us to slow down. Do not send further requests."""


class WNAPIClient:
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        api_key: str,
        max_attempts: int = 3,
        retry_delay: float = 5,
        timeout: float = 10,
    ) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self._api_key = api_key
        self._max_attempts = max_attempts
        self._retry_delay = retry_delay
        self._timeout = timeout
        self._session = requests.Session()
        self._token: str | None = None
        self._token_expiry = 0.0

    # --- endpoints ---

    def get_anlagendaten(self) -> dict | list[dict] | None:
        """Master data of all meters on the account."""
        return self._get("zaehlpunkte", {"resultType": "ALL"})

    def get_daily_values(
        self, zaehlpunkt: str, datum_von: str, datum_bis: str
    ) -> dict | None:
        return self._get_messwerte("DAY", zaehlpunkt, datum_von, datum_bis)

    def get_meter_readings(
        self, zaehlpunkt: str, datum_von: str, datum_bis: str
    ) -> dict | None:
        """Counter of the meter, one per day, as of the end of each period."""
        return self._get_messwerte("METER_READ", zaehlpunkt, datum_von, datum_bis)

    def get_quarter_hour_values(
        self,
        zaehlpunkt: str,
        datum_von: str | None = None,
        datum_bis: str | None = None,
        *,
        paginate: bool = False,
        chunk_days: int = 90,
    ) -> dict | None:
        """Quarter-hour values from datum_von up to, not including, datum_bis.

        Dates are YYYY-MM-DD and default to the last three years. With
        paginate, the range is fetched in chunks of chunk_days, newest first,
        until a chunk contains no more data.
        """
        end = date.fromisoformat(datum_bis) if datum_bis else date.today()
        start = date.fromisoformat(datum_von) if datum_von else end - DEFAULT_HISTORY
        if not paginate:
            return self._get_messwerte(
                "QUARTER_HOUR", zaehlpunkt, start.isoformat(), end.isoformat()
            )

        if chunk_days < 1:
            raise ValueError("chunk_days must be at least 1")
        chunks: list[dict] = []
        while start < end:
            chunk_start = max(end - timedelta(days=chunk_days), start)
            chunk = self._get_messwerte(
                "QUARTER_HOUR", zaehlpunkt, chunk_start.isoformat(), end.isoformat()
            )
            if not chunk or not any(
                zaehlwerk.get("messwerte") for zaehlwerk in chunk.get("zaehlwerke") or []
            ):
                break
            chunks.insert(0, chunk)
            # The API excludes datumBis, so the next chunk ends where this starts.
            end = chunk_start
        return _merge_chunks(chunks)

    def _get_messwerte(
        self, wertetyp: str, zaehlpunkt: str, datum_von: str, datum_bis: str
    ) -> dict | None:
        if datum_von == datum_bis:
            # The API excludes datumBis and rejects an empty range.
            datum_bis = (date.fromisoformat(datum_bis) + timedelta(days=1)).isoformat()
        return self._get(
            f"zaehlpunkte/{zaehlpunkt}/messwerte",
            {"wertetyp": wertetyp, "datumVon": datum_von, "datumBis": datum_bis},
        )

    # --- requests ---

    def _get(self, path: str, params: dict[str, str]) -> dict | list[dict] | None:
        token_was_cached = self._has_valid_token()
        response = self._request_with_token(path, params)
        if response.status_code == 401 and token_was_cached:
            # The token may have been revoked early. Trying once with a new one
            # settles it; a rejected new token would only be rejected again.
            self._token = None
            response = self._request_with_token(path, params)
        if response.status_code in (401, 403):
            self._token = None
            raise WNAPIAuthenticationError(
                f"API request rejected (HTTP {response.status_code})"
            )
        return _parse_json(response, "API request")

    def _request_with_token(
        self, path: str, params: dict[str, str]
    ) -> requests.Response:
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {self._get_token()}",
            "x-Gateway-APIKey": self._api_key,
        }
        return self._send(
            "GET", BASE_URL + path, "API request", headers=headers, params=params
        )

    def _has_valid_token(self) -> bool:
        return self._token is not None and time.time() < self._token_expiry

    def _get_token(self) -> str:
        if self._has_valid_token():
            return self._token

        response = self._send(
            "POST",
            TOKEN_URL,
            "Login",
            data={
                "client_id": self._client_id,
                "client_secret": self._client_secret,
                "grant_type": "client_credentials",
            },
        )
        # OAuth reports bad client credentials as either 400 or 401.
        if response.status_code in (400, 401, 403):
            raise WNAPIAuthenticationError(
                f"Login rejected (HTTP {response.status_code})"
            )
        data = _parse_json(response, "Login")
        if not isinstance(data, dict) or not data.get("access_token"):
            raise WNAPIRequestError("Login returned no access token")
        self._token = data["access_token"]
        self._token_expiry = (
            time.time() + data.get("expires_in", 300) - TOKEN_EXPIRY_MARGIN
        )
        return self._token

    def _send(
        self, method: str, url: str, description: str, **kwargs
    ) -> requests.Response:
        """Send a request, retrying connection problems and server errors only."""
        for attempt in range(1, self._max_attempts + 1):
            response = None
            try:
                response = self._session.request(
                    method, url, timeout=self._timeout, **kwargs
                )
            except (requests.ConnectionError, requests.Timeout) as err:
                problem = type(err).__name__
                retry = True
            except requests.RequestException as err:
                problem = type(err).__name__
                retry = False
            else:
                # 408: the server took too long to answer the query.
                if response.status_code < 500 and response.status_code != 408:
                    return response
                problem = f"HTTP {response.status_code}"
                retry = True

            if not retry or attempt == self._max_attempts:
                break
            delay = self._retry_delay * 2 ** (attempt - 1)
            _LOGGER.warning(
                "%s failed (%s), attempt %d of %d, retrying in %s seconds",
                description,
                problem,
                attempt,
                self._max_attempts,
                delay,
            )
            time.sleep(delay)
        # Raised outside the except blocks so that requests' exception, which
        # contains the URL, is not attached to the traceback.
        raise WNAPIRequestError(f"{description} failed ({problem})")


def _parse_json(response: requests.Response, description: str) -> dict | list | None:
    if response.status_code == 429:
        raise WNAPIRateLimitError(f"{description} was rate limited (HTTP 429)")
    if response.status_code != 200:
        raise WNAPIRequestError(f"{description} failed (HTTP {response.status_code})")
    try:
        return response.json()
    except ValueError:
        pass
    raise WNAPIRequestError(f"{description} returned invalid JSON")


def _merge_chunks(chunks: list[dict]) -> dict | None:
    """Join the values of consecutive responses for one meter, per register."""
    if not chunks:
        return None
    registers: dict[str | None, dict] = {}
    for chunk in chunks:
        zaehlwerke = chunk.get("zaehlwerke") or []
        for zaehlwerk in zaehlwerke:
            if len(registers) == 1 and len(zaehlwerke) == 1:
                # The only register of the meter, even if its code changed.
                merged = next(iter(registers.values()))
            else:
                merged = registers.setdefault(
                    zaehlwerk.get("obisCode"), {**zaehlwerk, "messwerte": []}
                )
            merged["messwerte"].extend(zaehlwerk.get("messwerte") or [])
    return {**chunks[0], "zaehlwerke": list(registers.values())}
