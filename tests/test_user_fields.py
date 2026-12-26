"""The event type check, the user ID and its default, and where the end user is."""

from __future__ import annotations

import inspect
import json
from decimal import Decimal
from typing import Any

import httpx
import pytest

from logduck import AsyncLogDuckClient, LogDuckClient, LogDuckError


def make(bodies: list[dict[str, Any]], **options: Any) -> LogDuckClient:
    def answer(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"success": True, "eventId": "e1", "time": ""})

    http = httpx.Client(transport=httpx.MockTransport(answer))
    return LogDuckClient(
        "ld_test_key", "test-suite", throw_on_error=True, http_client=http, **options
    )


def sent(
    type: str = "order.placed", *, default: str | None = None, **fields: Any
) -> dict[str, Any]:
    bodies: list[dict[str, Any]] = []
    make(bodies, user_id=default).send(type, **fields)
    return bodies[0]


def refusal(type: str = "order.placed", *, default: str | None = None, **fields: Any) -> str:
    bodies: list[dict[str, Any]] = []
    with pytest.raises(LogDuckError) as caught:
        make(bodies, user_id=default).send(type, **fields)
    assert (caught.value.status, caught.value.code, bodies) == (400, None, [])
    return str(caught.value)


@pytest.mark.parametrize(
    "type",
    ["order-placed", "order placed", "2fa.enabled", ".order", "_order", "ordre.fullført",
     "order.placed\n", " order.placed"],
)
def test_refuses_a_type_the_server_would_refuse(type: str) -> None:
    assert "must start with a letter" in refusal(type)


@pytest.mark.parametrize("type", ["order.placed", "Order.Placed", "a", "user_signup.v2"])
def test_sends_a_valid_type_as_written(type: str) -> None:
    assert sent(type)["type"] == type


@pytest.mark.parametrize(
    ("own", "default", "expected"),
    [(None, "default", "default"), ("event", "default", "event"), ("event", None, "event"),
     ("", "default", None), (None, "", None)],
)
def test_the_events_user_id_wins_over_the_default(
    own: str | None, default: str | None, expected: str | None
) -> None:
    assert sent(default=default, user_id=own).get("userid") == expected


def test_a_changed_default_applies_to_the_next_send() -> None:
    bodies: list[dict[str, Any]] = []
    client = make(bodies)
    for user_id in ("user_42", None):
        client.user_id = user_id
        client.send("order.placed")
    assert [body.get("userid") for body in bodies] == ["user_42", None]


def test_a_user_id_is_at_most_128_characters() -> None:
    too_long = "x" * 129
    assert refusal(user_id=too_long) == "user_id exceeds 128 characters"
    assert refusal(default=too_long) == "default user_id exceeds 128 characters"
    # The event's own ID is what would be sent, so the default does not matter.
    sent(default=too_long, user_id="x" * 128)
    assert not make([], user_id=too_long).validate_configuration()
    assert make([], user_id="user_42").validate_configuration()


def test_sends_every_field_under_its_wire_name() -> None:
    assert sent(
        user_id="user_42", user_ip="203.0.113.7", user_country="NO", user_region="Vestland",
        user_city="Bergen", user_latitude=60.39205, user_longitude=Decimal("-5.3221"),
    ) == {
        "type": "order.placed", "source": "test-suite", "userid": "user_42",
        "userip": "203.0.113.7", "usercountry": "NO", "userregion": "Vestland",
        "usercity": "Bergen", "userlat": "60.39", "userlon": "-5.32",
    }


def test_sends_nothing_that_is_not_set() -> None:
    assert sent() == {"type": "order.placed", "source": "test-suite"}


@pytest.mark.parametrize("country", ["NOR", "N", "", "N0", "ÅL", "NO\n"])
def test_refuses_a_country_that_is_not_two_letters(country: str) -> None:
    assert refusal(user_country=country).startswith("user_country must be")


@pytest.mark.parametrize("blank", ["", "  ", "\u200b\u2060"])
def test_refuses_a_blank_place_name(blank: str) -> None:
    for field in ("user_region", "user_city"):
        assert refusal(user_country="NO", **{field: blank}).startswith(f"{field} must not be blank")


def test_refuses_a_blank_ip() -> None:
    assert refusal(user_ip=" ").startswith("user_ip must not be blank")


def test_measures_a_place_name_after_trimming_it() -> None:
    sent(user_country="NO", user_city=f" {'x' * 100} ")
    assert refusal(user_country="NO", user_city="x" * 101) == "user_city exceeds 100 characters"


def test_a_region_or_city_needs_a_country() -> None:
    assert refusal(user_city="Bergen") == "user_country is required with user_city"
    assert refusal(user_region="Vestland") == "user_country is required with user_region"


@pytest.mark.parametrize(
    ("latitude", "longitude", "message"),
    [(60.39, None, "must be set together"), (None, 5.32, "must be set together"),
     (90.001, 5.32, "user_latitude must be"), (float("nan"), 5.32, "user_latitude must be"),
     (True, 5.32, "user_latitude must be"), ("60.39", 5.32, "user_latitude must be"),
     (60.39, -180.001, "user_longitude must be"), (60.39, float("inf"), "user_longitude must be")],
)
def test_refuses_a_position_the_server_would_refuse(
    latitude: Any, longitude: Any, message: str
) -> None:
    assert message in refusal(user_latitude=latitude, user_longitude=longitude)


def test_accepts_the_poles_and_the_date_line() -> None:
    body = sent(user_latitude=-90, user_longitude=180)
    assert (body["userlat"], body["userlon"]) == ("-90.00", "180.00")


async def _async_body(**fields: Any) -> dict[str, Any]:
    bodies: list[dict[str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"success": True})

    http = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    client = AsyncLogDuckClient("ld_test_key", "test-suite", user_id="default", http_client=http)
    await client.send("order.placed", **fields)
    return bodies[0]


def test_the_async_client_sends_the_same_fields() -> None:
    import asyncio

    fields = {
        "user_ip": "203.0.113.7", "user_country": "NO", "user_region": "Vestland",
        "user_city": "Bergen", "user_latitude": 60.39, "user_longitude": 5.32,
    }
    assert asyncio.run(_async_body(**fields)) == sent(default="default", **fields)
    assert inspect.signature(AsyncLogDuckClient.send).parameters.keys() == (
        inspect.signature(LogDuckClient.send).parameters.keys()
    )
