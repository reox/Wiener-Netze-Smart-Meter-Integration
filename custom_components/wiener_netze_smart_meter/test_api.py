# SPDX-FileCopyrightText: 2026 Sebastian Bachmann
#
# SPDX-License-Identifier: MIT

"""Offline tests: every HTTP request is answered by FakeSession."""

import json
import logging
import threading
import traceback
from http.server import BaseHTTPRequestHandler, HTTPServer

import requests

import api

ZAEHLPUNKT = "AT0000000000000000000000000001234"
TOKEN = {"access_token": "synthetic-token", "expires_in": 300}


def _response(status, payload=None):
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(payload).encode()
    return response


class FakeSession:
    """Answers requests from a list; exceptions in it are raised."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests = []

    def request(self, method, url, **kwargs):
        self.requests.append((method, url, kwargs))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def _client(*answers):
    client = api.WNAPIClient("synthetic-id", "synthetic-secret", "synthetic-key")
    client._session = FakeSession(*answers)
    return client


def _logged_in_client(*answers):
    client = _client(_response(200, TOKEN), _response(200, []), *answers)
    client.get_anlagendaten()
    client._session.requests.clear()
    return client


def _error(call):
    try:
        call()
    except api.WNAPIError as err:
        return err
    raise AssertionError("expected a WNAPIError")


def _daily(client):
    return client.get_daily_values(ZAEHLPUNKT, "2026-01-01", "2026-01-05")


def test_logs_in_once_and_reuses_token():
    client = _client(
        _response(200, TOKEN), _response(200, {"n": 1}), _response(200, {"n": 2})
    )
    assert _daily(client) == {"n": 1}
    assert _daily(client) == {"n": 2}
    assert [method for method, _, _ in client._session.requests] == [
        "POST",
        "GET",
        "GET",
    ]
    _, url, kwargs = client._session.requests[1]
    assert url == f"{api.BASE_URL}zaehlpunkte/{ZAEHLPUNKT}/messwerte"
    assert kwargs["params"] == {
        "wertetyp": "DAY",
        "datumVon": "2026-01-01",
        "datumBis": "2026-01-05",
    }
    assert kwargs["headers"]["Authorization"] == "Bearer synthetic-token"
    assert kwargs["headers"]["x-Gateway-APIKey"] == "synthetic-key"


def test_meter_readings_request():
    client = _logged_in_client(_response(200, {"n": 1}))
    assert client.get_meter_readings(ZAEHLPUNKT, "2026-01-01", "2026-01-05") == {"n": 1}
    assert client._session.requests[0][2]["params"] == {
        "wertetyp": "METER_READ",
        "datumVon": "2026-01-01",
        "datumBis": "2026-01-05",
    }


def test_rejected_login_is_not_retried():
    for status in (400, 401, 403):
        client = _client(_response(status))
        assert type(_error(client.get_anlagendaten)) is api.WNAPIAuthenticationError
        assert len(client._session.requests) == 1


def test_rejected_api_key_is_not_retried():
    for status in (401, 403):
        client = _client(_response(200, TOKEN), _response(status))
        assert type(_error(client.get_anlagendaten)) is api.WNAPIAuthenticationError
        assert len(client._session.requests) == 2


def test_revoked_cached_token_is_renewed_once():
    client = _logged_in_client(
        _response(401), _response(200, TOKEN), _response(200, {"n": 1})
    )
    assert _daily(client) == {"n": 1}

    client = _logged_in_client(_response(401), _response(200, TOKEN), _response(401))
    assert type(_error(lambda: _daily(client))) is api.WNAPIAuthenticationError
    assert len(client._session.requests) == 3


def test_forbidden_request_does_not_cause_another_login():
    client = _logged_in_client(_response(403), _response(200, {"n": 1}))
    assert type(_error(lambda: _daily(client))) is api.WNAPIAuthenticationError
    assert _daily(client) == {"n": 1}
    assert [method for method, _, _ in client._session.requests] == ["GET", "GET"]


def _server(answer):
    """A server on this computer. answer(path) returns (status, location)."""
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            received.append(self.path)
            status, location = answer(self.path)
            self.send_response(status)
            if location:
                self.send_header("Location", location)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        do_POST = do_GET

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_port}", received


def test_credentials_are_not_sent_to_other_hosts():
    other, received = _server(lambda path: (200, None))
    host, _ = _server(
        lambda path: {"/same": (302, "/end"), "/end": (200, None)}.get(
            path, (307, other)
        )
    )
    client = api.WNAPIClient("synthetic-id", "synthetic-secret", "synthetic-key")
    for method in ("GET", "POST"):
        response = client._send(method, f"{host}/other", "Test", data={"a": "b"})
        assert response.status_code == 307
        assert type(_error(lambda: api._parse_json(response, "Test"))) is (
            api.WNAPIRequestError
        )
    assert received == []
    assert client._send("GET", f"{host}/same", "Test").status_code == 200


def test_client_errors_are_not_retried():
    for status, expected in (
        (400, api.WNAPIRequestError),
        (404, api.WNAPIRequestError),
        (429, api.WNAPIRateLimitError),
    ):
        client = _logged_in_client(_response(status))
        assert type(_error(lambda: _daily(client))) is expected
        assert len(client._session.requests) == 1

    client = _client(_response(429))
    assert type(_error(client.get_anlagendaten)) is api.WNAPIRateLimitError
    assert len(client._session.requests) == 1


def test_transient_problems_are_retried_with_backoff():
    delays = []
    api.time.sleep = delays.append
    client = _logged_in_client(
        requests.Timeout(), _response(503), _response(200, {"n": 1})
    )
    assert _daily(client) == {"n": 1}
    assert delays == [5, 10]

    for status in (408, 500):
        client = _logged_in_client(*[_response(status)] * 3)
        assert type(_error(lambda: _daily(client))) is api.WNAPIRequestError
        assert len(client._session.requests) == 3


def test_errors_and_logs_do_not_contain_zaehlpunkt():
    messages = []
    handler = logging.Handler()
    handler.emit = lambda record: messages.append(record.getMessage())
    api._LOGGER.addHandler(handler)
    api._LOGGER.propagate = False
    api.time.sleep = lambda _: None
    try:
        for failure in (
            requests.ConnectionError(f"no route to /zaehlpunkte/{ZAEHLPUNKT}"),
            requests.exceptions.InvalidURL(f"/zaehlpunkte/{ZAEHLPUNKT}"),
            _response(404),
            _response(500),
        ):
            client = _logged_in_client(*[failure] * 3)
            err = _error(lambda: _daily(client))
            assert err.__context__ is None
            messages.extend(traceback.format_exception(err))
    finally:
        api._LOGGER.removeHandler(handler)
        api._LOGGER.propagate = True
    assert messages
    assert not any(ZAEHLPUNKT in message for message in messages)


def test_errors_know_the_status():
    for response, error, status in (
        (_response(400), api.WNAPIRequestError, 400),
        (_response(403), api.WNAPIAuthenticationError, 403),
        (_response(429), api.WNAPIRateLimitError, 429),
        (_response(503), api.WNAPIRequestError, 503),
        (requests.ConnectionError(), api.WNAPIConnectionError, None),
        (requests.Timeout(), api.WNAPIConnectionError, None),
    ):
        err = _error(lambda: _daily(_logged_in_client(*[response] * 3)))
        assert (type(err), err.status) == (error, status)


def test_invalid_json():
    broken = _response(200)
    broken._content = b"<html>"
    client = _logged_in_client(broken)
    assert type(_error(lambda: _daily(client))) is api.WNAPIRequestError


def test_single_day_range_is_extended():
    client = _logged_in_client(_response(200, {}))
    client.get_quarter_hour_values(ZAEHLPUNKT, "2026-01-31", "2026-01-31")
    params = client._session.requests[0][2]["params"]
    assert (params["datumVon"], params["datumBis"]) == ("2026-01-31", "2026-02-01")


if __name__ == "__main__":
    for name, test in list(globals().items()):
        if name.startswith("test_"):
            test()
    print("ok")
