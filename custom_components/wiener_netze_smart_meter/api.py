# SPDX-FileCopyrightText: 2025 tschoerk
# SPDX-FileCopyrightText: 2025 Christoph Ruggenthaler
# SPDX-FileCopyrightText: 2026 Sebastian Bachmann
#
# SPDX-License-Identifier: MIT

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
from urllib.parse import urljoin

import requests

_LOGGER = logging.getLogger(__name__)

TOKEN_URL = "https://log.wien/auth/realms/logwien/protocol/openid-connect/token"
BASE_URL = "https://api.wstw.at/gateway/WN_SMART_METER_API/1.0/"

# Renew the token this many seconds before it expires.
TOKEN_EXPIRY_MARGIN = 10


class WNAPIError(Exception):
    """Base class for all errors raised by WNAPIClient."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        # HTTP status of the response, if there was one.
        self.status = status


class WNAPIAuthenticationError(WNAPIError):
    """The credentials or the API key were rejected."""


class WNAPIRequestError(WNAPIError):
    """A request failed for a reason other than authentication."""


class WNAPIConnectionError(WNAPIRequestError):
    """The API could not be reached or did not answer in time."""


class WNAPIRateLimitError(WNAPIRequestError):
    """The API asked us to slow down. Do not send further requests."""


class _Session(requests.Session):
    """Follows redirects on the same host only, as others would get the credentials."""

    def get_redirect_target(self, resp: requests.Response) -> str | None:
        target = super().get_redirect_target(resp)
        if target and self.should_strip_auth(resp.url, urljoin(resp.url, target)):
            return None
        return target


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
        self._session = _Session()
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
        self, zaehlpunkt: str, datum_von: str, datum_bis: str
    ) -> dict | None:
        """Quarter-hour values from datum_von up to, not including, datum_bis."""
        return self._get_messwerte("QUARTER_HOUR", zaehlpunkt, datum_von, datum_bis)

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
        if response.status_code == 401:
            self._token = None
        if response.status_code in (401, 403):
            raise WNAPIAuthenticationError(
                f"API request rejected (HTTP {response.status_code})",
                response.status_code,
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
                f"Login rejected (HTTP {response.status_code})", response.status_code
            )
        data = _parse_json(response, "Login")
        if not isinstance(data, dict) or not data.get("access_token"):
            raise WNAPIRequestError(
                "Login returned no access token", response.status_code
            )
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
        message = f"{description} failed ({problem})"
        if response is None:
            raise WNAPIConnectionError(message)
        raise WNAPIRequestError(message, response.status_code)


def _parse_json(response: requests.Response, description: str) -> dict | list | None:
    if response.status_code == 429:
        raise WNAPIRateLimitError(f"{description} was rate limited (HTTP 429)", 429)
    if response.status_code != 200:
        raise WNAPIRequestError(
            f"{description} failed (HTTP {response.status_code})", response.status_code
        )
    try:
        return response.json()
    except ValueError:
        pass
    raise WNAPIRequestError(f"{description} returned invalid JSON", 200)
