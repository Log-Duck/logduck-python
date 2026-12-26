"""Behaviour of the sync and async clients.

The two share their policy but not their plumbing, so the cases that matter —
retries, rate limits, idempotency — are exercised against both rather than
assumed to follow from the shared module.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import uuid
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from enum import Enum

import httpx
import pytest
import respx

from logduck import AsyncLogDuckClient, LogDuckClient, LogDuckError

BASE_URL = "https://api.logduck.com"
ENDPOINT = f"{BASE_URL}/v1/events"


def accepted() -> httpx.Response:
    return httpx.Response(
        200,
        json={"success": True, "eventId": "evt_1", "time": "2026-08-02T09:00:00.000Z"},
    )


def rate_limited(retry_after: str | None = None) -> httpx.Response:
    headers = {"Retry-After": retry_after} if retry_after else {}
    return httpx.Response(429, json={"error": "Rate limit exceeded"}, headers=headers)


@pytest.fixture
def client() -> LogDuckClient:
    # No sleeping in tests: retries are asserted by call count, and a real
    # 1s delay per retry would dominate the suite.
    return LogDuckClient(api_key="ld_test_key", source="test-suite", max_retry_delay=0)


@pytest.fixture
def strict_client() -> LogDuckClient:
    return LogDuckClient(
        api_key="ld_test_key", source="test-suite", throw_on_error=True, max_retry_delay=0
    )


# -- the request it builds -------------------------------------------------


@respx.mock
def test_posts_to_v1_events_with_auth_headers(client: LogDuckClient) -> None:
    route = respx.post(ENDPOINT).mock(return_value=accepted())

    client.send("user.signup")

    assert route.called
    request = route.calls[0].request
    assert request.headers["x-api-key"] == "ld_test_key"
    assert request.headers["content-type"] == "application/json"
    assert request.headers["user-agent"].startswith("LogDuck-Python/")


@respx.mock
def test_sends_an_idempotency_key_the_server_will_accept(client: LogDuckClient) -> None:
    # The server enforces ^[a-zA-Z0-9_-]{16,36}$ and rejects the request
    # outright without it, so this is part of the contract, not a nicety.
    import re

    route = respx.post(ENDPOINT).mock(return_value=accepted())

    client.send("user.signup")

    key = route.calls[0].request.headers["idempotency-key"]
    assert re.fullmatch(r"[a-zA-Z0-9_-]{16,36}", key)


@respx.mock
def test_source_comes_from_the_client_not_the_event() -> None:
    route = respx.post(ENDPOINT).mock(return_value=accepted())
    client = LogDuckClient(api_key="ld_k", source="checkout-api")

    client.send("order.placed")

    assert json.loads(route.calls[0].request.content)["source"] == "checkout-api"


@respx.mock
def test_serialises_a_datetime_to_iso_8601(client: LogDuckClient) -> None:
    route = respx.post(ENDPOINT).mock(return_value=accepted())

    client.send("user.signup", time=datetime(2026, 8, 2, 9, 0, tzinfo=UTC))

    assert json.loads(route.calls[0].request.content)["time"] == "2026-08-02T09:00:00+00:00"


@respx.mock
def test_omits_absent_fields_rather_than_sending_null(client: LogDuckClient) -> None:
    route = respx.post(ENDPOINT).mock(return_value=accepted())

    client.send("user.signup")

    body = json.loads(route.calls[0].request.content)
    assert "subject" not in body
    assert "emoji" not in body


@respx.mock
def test_returns_the_parsed_response(client: LogDuckClient) -> None:
    respx.post(ENDPOINT).mock(return_value=accepted())

    result = client.send("user.signup")

    assert result is not None
    assert result.success is True
    assert result.event_id == "evt_1"


# -- validation ------------------------------------------------------------


@respx.mock
def test_rejects_an_empty_type_without_touching_the_network(client: LogDuckClient) -> None:
    route = respx.post(ENDPOINT).mock(return_value=accepted())

    assert client.send("   ") is None
    assert not route.called


@pytest.mark.parametrize(
    ("field", "kwargs"),
    [
        ("type", {"type": "a" * 101}),
        ("subject", {"type": "ok", "subject": "a" * 501}),
        ("session_id", {"type": "ok", "session_id": "a" * 257}),
        ("message", {"type": "ok", "message": "a" * 501}),
        ("emoji", {"type": "ok", "emoji": "a" * 33}),
    ],
)
@respx.mock
def test_rejects_over_long_fields(field: str, kwargs: dict, client: LogDuckClient) -> None:
    route = respx.post(ENDPOINT).mock(return_value=accepted())

    assert client.send(**kwargs) is None
    assert not route.called


@respx.mock
def test_sends_cloudevents_wire_names(client: LogDuckClient) -> None:
    """The wire names are the contract, and they are not the kwarg names.

    A CloudEvents extension attribute name must be lowercase alphanumeric, so
    ``session_id`` goes out as ``sessionid``. The server discards what it does
    not recognise rather than erroring, so getting this wrong loses the field
    silently - which is why the snake_case spelling is asserted absent too.
    """
    route = respx.post(ENDPOINT).mock(return_value=accepted())

    client.send(
        "order.placed",
        subject="order_9127",
        session_id="sess_8f21c",
        message="Order placed on the Pro plan",
    )

    body = json.loads(route.calls[0].request.content)
    assert body["sessionid"] == "sess_8f21c"
    assert body["message"] == "Order placed on the Pro plan"
    assert "session_id" not in body
    assert "sessionId" not in body
    assert "metadata" not in body


@respx.mock
def test_omits_message_and_sessionid_when_unset(client: LogDuckClient) -> None:
    route = respx.post(ENDPOINT).mock(return_value=accepted())

    client.send("order.placed")

    body = json.loads(route.calls[0].request.content)
    assert "message" not in body
    assert "sessionid" not in body


def test_flags_an_api_key_without_the_ld_prefix() -> None:
    assert LogDuckClient(api_key="oops", source="s").validate_configuration() is False


def test_accepts_a_well_formed_configuration(client: LogDuckClient) -> None:
    assert client.validate_configuration() is True


@pytest.mark.parametrize("cls", [LogDuckClient, AsyncLogDuckClient])
def test_the_constructor_signature_lists_every_option(cls: type) -> None:
    # (*args, **kwargs) hid every option from IDEs, type checkers and help().
    params = inspect.signature(cls).parameters

    assert list(params) == [
        "api_key",
        "source",
        "user_id",
        "throw_on_error",
        "retry_enabled",
        "max_retry_delay",
        "timeout",
        "base_url",
        "http_client",
    ]
    assert params["max_retry_delay"].default == 10.0
    assert params["http_client"].kind is inspect.Parameter.KEYWORD_ONLY


@respx.mock
def test_api_key_and_source_can_still_be_passed_positionally() -> None:
    route = respx.post(ENDPOINT).mock(return_value=accepted())

    with LogDuckClient("ld_k", "positional", http_client=httpx.Client()) as client:
        client.send("user.signup")

    assert json.loads(route.calls[0].request.content)["source"] == "positional"


# -- data and time ---------------------------------------------------------


class Plan(Enum):
    PRO = "pro"


@respx.mock
def test_serialises_the_common_python_types_in_data(client: LogDuckClient) -> None:
    # datetime, Decimal and UUID made httpx raise TypeError straight through
    # send(), breaking the promise that it never raises by default.
    route = respx.post(ENDPOINT).mock(return_value=accepted())
    order_id = uuid.UUID("12345678-1234-5678-1234-567812345678")

    result = client.send(
        "order.placed",
        data={
            "created": datetime(2026, 8, 2, 9, 0, tzinfo=timezone(timedelta(hours=2))),
            "due": date(2026, 9, 1),
            "total": Decimal("49.99"),
            "id": order_id,
            "plan": Plan.PRO,
            "tags": {"new"},
            "pair": (1, 2),
        },
    )

    assert result is not None
    assert json.loads(route.calls[0].request.content)["data"] == {
        "created": "2026-08-02T09:00:00+02:00",
        "due": "2026-09-01",
        "total": 49.99,
        "id": "12345678-1234-5678-1234-567812345678",
        "plan": "pro",
        "tags": ["new"],
        "pair": [1, 2],
    }


@respx.mock
def test_sends_compact_utf8_json(client: LogDuckClient) -> None:
    # The form the server measures data in; \u escapes would inflate it.
    route = respx.post(ENDPOINT).mock(return_value=accepted())

    client.send("order.placed", data={"city": "Tromsø"})

    content = route.calls[0].request.content
    assert '"data":{"city":"Tromsø"}'.encode() in content
    assert b": " not in content and b", " not in content


@pytest.mark.parametrize(
    "data",
    [
        {"created": datetime(2026, 8, 2, 9, 0)},  # naive: the server requires a zone
        {"opaque": object()},
        {"ratio": float("nan")},
        {"total": Decimal("Infinity")},
        {uuid.uuid4(): "key that is not a string"},
        {"lone": "\ud800"},
    ],
)
@respx.mock
def test_data_it_cannot_send_fails_instead_of_raising(data: dict, client: LogDuckClient) -> None:
    route = respx.post(ENDPOINT).mock(return_value=accepted())

    assert client.send("order.placed", data=data) is None
    assert not route.called


@respx.mock
def test_data_it_cannot_send_raises_a_logduck_error_when_asked(
    strict_client: LogDuckClient,
) -> None:
    route = respx.post(ENDPOINT).mock(return_value=accepted())

    with pytest.raises(LogDuckError) as excinfo:
        strict_client.send("order.placed", data={"opaque": object()})

    assert excinfo.value.status == 400
    assert isinstance(excinfo.value.__cause__, TypeError)
    assert not route.called


@respx.mock
def test_a_naive_datetime_in_data_says_what_to_do(strict_client: LogDuckClient) -> None:
    respx.post(ENDPOINT).mock(return_value=accepted())

    with pytest.raises(LogDuckError, match="without a timezone"):
        strict_client.send("order.placed", data={"at": datetime(2026, 8, 2, 9, 0)})


def _data_of_size(size: int) -> dict[str, str]:
    # {"k":"..."} is 8 bytes of framing around the value.
    return {"k": "x" * (size - 8)}


@respx.mock
def test_data_at_the_size_limit_is_sent(client: LogDuckClient) -> None:
    route = respx.post(ENDPOINT).mock(return_value=accepted())

    assert client.send("order.placed", data=_data_of_size(57_344)) is not None
    assert route.called


@respx.mock
def test_data_over_the_size_limit_is_refused_before_sending(
    strict_client: LogDuckClient,
) -> None:
    route = respx.post(ENDPOINT).mock(return_value=accepted())

    with pytest.raises(LogDuckError, match="57345 bytes"):
        strict_client.send("order.placed", data=_data_of_size(57_345))

    assert not route.called


@respx.mock
def test_the_size_limit_counts_utf8_bytes_not_characters(client: LogDuckClient) -> None:
    route = respx.post(ENDPOINT).mock(return_value=accepted())

    # 28,670 two-byte characters: under the limit in characters, over it in bytes.
    assert client.send("order.placed", data={"k": "ø" * 28_670}) is None
    assert not route.called


@respx.mock
def test_data_that_is_not_a_mapping_fails_instead_of_raising(client: LogDuckClient) -> None:
    route = respx.post(ENDPOINT).mock(return_value=accepted())

    assert client.send("order.placed", data=[1, 2, 3]) is None  # type: ignore[arg-type]
    assert not route.called


@respx.mock
def test_a_wrongly_typed_argument_fails_instead_of_raising(client: LogDuckClient) -> None:
    route = respx.post(ENDPOINT).mock(return_value=accepted())

    assert client.send("order.placed", message=42) is None  # type: ignore[arg-type]
    assert not route.called


@respx.mock
def test_refuses_a_time_without_a_timezone(strict_client: LogDuckClient) -> None:
    # The server rejects it with a 400; assuming UTC would mislabel local times.
    route = respx.post(ENDPOINT).mock(return_value=accepted())

    with pytest.raises(LogDuckError, match="time has no timezone"):
        strict_client.send("order.placed", time=datetime(2026, 8, 2, 9, 0))

    assert not route.called


@respx.mock
def test_lengths_are_counted_in_utf16_code_units(client: LogDuckClient) -> None:
    # The server counts as JavaScript does. Three family emoji are 21 code points
    # but 33 UTF-16 units, so len() would let them through to a 400.
    route = respx.post(ENDPOINT).mock(return_value=accepted())

    family = "\U0001f468\u200d\U0001f469\u200d\U0001f467\u200d\U0001f466"
    assert client.send("order.placed", emoji=family * 3) is None
    assert client.send("order.placed", subject="\U0001f986" * 251) is None
    assert not route.called

    assert client.send("order.placed", subject="\U0001f986" * 250) is not None
    assert route.call_count == 1


# -- failure handling ------------------------------------------------------


@respx.mock
def test_returns_none_instead_of_raising_by_default(client: LogDuckClient) -> None:
    # A logging SDK must not take down the code it was meant to observe.
    respx.post(ENDPOINT).mock(return_value=httpx.Response(401, text="nope"))

    assert client.send("user.signup") is None


@respx.mock
def test_raises_when_throw_on_error_is_set(strict_client: LogDuckClient) -> None:
    respx.post(ENDPOINT).mock(return_value=httpx.Response(401, text="nope"))

    with pytest.raises(LogDuckError) as excinfo:
        strict_client.send("user.signup")

    assert excinfo.value.status == 401


@respx.mock
def test_does_not_retry_a_4xx(client: LogDuckClient) -> None:
    # A validation error will fail identically the second time; retrying it
    # only doubles the load.
    route = respx.post(ENDPOINT).mock(return_value=httpx.Response(400, text="bad"))

    client.send("user.signup")

    assert route.call_count == 1


@respx.mock
def test_retries_a_5xx_once_and_succeeds(client: LogDuckClient) -> None:
    route = respx.post(ENDPOINT).mock(
        side_effect=[httpx.Response(503, text="boom"), accepted()]
    )

    result = client.send("user.signup")

    assert result is not None and result.success
    assert route.call_count == 2


@respx.mock
def test_retries_a_network_failure_once(client: LogDuckClient) -> None:
    route = respx.post(ENDPOINT).mock(
        side_effect=[httpx.ConnectError("connection refused"), accepted()]
    )

    result = client.send("user.signup")

    assert result is not None and result.success
    assert route.call_count == 2


@respx.mock
def test_reuses_the_same_idempotency_key_across_a_retry(client: LogDuckClient) -> None:
    # This is what makes retrying safe: the server deduplicates on the key, so
    # a retry after a timeout cannot double-post the event.
    route = respx.post(ENDPOINT).mock(
        side_effect=[httpx.Response(503, text="boom"), accepted()]
    )

    client.send("user.signup")

    first = route.calls[0].request.headers["idempotency-key"]
    second = route.calls[1].request.headers["idempotency-key"]
    assert first == second


@respx.mock
def test_sends_exactly_once_when_retries_are_disabled() -> None:
    route = respx.post(ENDPOINT).mock(return_value=httpx.Response(503, text="boom"))
    client = LogDuckClient(api_key="ld_k", source="s", retry_enabled=False)

    assert client.send("user.signup") is None
    assert route.call_count == 1


@respx.mock
def test_a_malformed_success_body_is_a_failure_not_a_crash(client: LogDuckClient) -> None:
    respx.post(ENDPOINT).mock(return_value=httpx.Response(200, text="not json"))

    assert client.send("user.signup") is None


@pytest.mark.parametrize("body", ["[]", "null", '"ok"', "42"])
@respx.mock
def test_a_success_body_that_is_not_an_object_is_a_failure(
    body: str, client: LogDuckClient
) -> None:
    respx.post(ENDPOINT).mock(return_value=httpx.Response(200, text=body))

    assert client.send("user.signup") is None


@respx.mock
def test_an_unexpected_exception_from_the_transport_is_a_failure(client: LogDuckClient) -> None:
    route = respx.post(ENDPOINT).mock(side_effect=RuntimeError("custom transport bug"))

    assert client.send("user.signup") is None
    assert route.call_count == 1  # not a network failure, so not retried


@respx.mock
def test_an_unexpected_exception_is_wrapped_when_throw_on_error_is_set(
    strict_client: LogDuckClient,
) -> None:
    respx.post(ENDPOINT).mock(side_effect=RuntimeError("custom transport bug"))

    with pytest.raises(LogDuckError, match="custom transport bug") as excinfo:
        strict_client.send("user.signup")

    assert isinstance(excinfo.value.__cause__, RuntimeError)


@respx.mock
def test_logs_the_servers_reason(client: LogDuckClient, caplog: pytest.LogCaptureFixture) -> None:
    respx.post(ENDPOINT).mock(
        return_value=httpx.Response(
            403,
            json={"error": {"code": "AUTHORIZATION_ERROR", "message": "Environment is archived"}},
        )
    )

    with caplog.at_level(logging.WARNING, logger="logduck"):
        assert client.send("user.signup") is None

    assert "Environment is archived" in caplog.text


# -- rate limits -----------------------------------------------------------


@respx.mock
def test_waits_for_retry_after_and_retries_within_the_cap() -> None:
    route = respx.post(ENDPOINT).mock(side_effect=[rate_limited("0"), accepted()])
    client = LogDuckClient(api_key="ld_k", source="s", max_retry_delay=10)

    result = client.send("user.signup")

    assert result is not None and result.success
    assert route.call_count == 2


@respx.mock
def test_gives_up_immediately_when_retry_after_exceeds_the_cap() -> None:
    # The server rate-limits in one-minute windows, so Retry-After can be 60s.
    # Blocking a caller that long is worse than dropping the event.
    route = respx.post(ENDPOINT).mock(return_value=rate_limited("45"))
    client = LogDuckClient(api_key="ld_k", source="s", throw_on_error=True, max_retry_delay=10)

    with pytest.raises(LogDuckError) as excinfo:
        client.send("user.signup")

    assert excinfo.value.status == 429
    assert excinfo.value.retry_after == 45.0
    assert route.call_count == 1


@respx.mock
def test_surfaces_retry_after_so_the_caller_can_queue_the_event() -> None:
    respx.post(ENDPOINT).mock(return_value=rate_limited("30"))
    client = LogDuckClient(api_key="ld_k", source="s", throw_on_error=True, max_retry_delay=10)

    with pytest.raises(LogDuckError) as excinfo:
        client.send("user.signup")

    assert excinfo.value.retry_after == 30.0


@respx.mock
def test_assumes_a_full_window_when_retry_after_is_missing() -> None:
    # Retrying immediately would add load to a server that just asked us to
    # back off, so the missing case must not round down to zero.
    respx.post(ENDPOINT).mock(return_value=rate_limited())
    client = LogDuckClient(api_key="ld_k", source="s", throw_on_error=True, max_retry_delay=10)

    with pytest.raises(LogDuckError) as excinfo:
        client.send("user.signup")

    assert excinfo.value.retry_after == 60.0


@respx.mock
def test_the_monthly_cap_is_neither_retried_nor_waited_for() -> None:
    route = respx.post(ENDPOINT).mock(
        return_value=httpx.Response(
            429,
            json={
                "error": {
                    "code": "EVENT_CAP_EXCEEDED",
                    "message": "Project event cap reached for this billing cycle",
                    "details": {"limit": 10000, "resetsAt": "2027-01-01T00:00:00.000Z"},
                }
            },
            headers={"Retry-After": "3"},
        )
    )
    client = LogDuckClient(api_key="ld_k", source="s", throw_on_error=True, max_retry_delay=10)

    with pytest.raises(LogDuckError) as excinfo:
        client.send("user.signup")

    assert route.call_count == 1
    assert excinfo.value.code == "EVENT_CAP_EXCEEDED"
    assert excinfo.value.retry_after == 3.0
    assert "resets at 2027-01-01T00:00:00.000Z" in excinfo.value.message


# -- the async client ------------------------------------------------------


@respx.mock
async def test_async_client_sends_an_event() -> None:
    route = respx.post(ENDPOINT).mock(return_value=accepted())

    async with AsyncLogDuckClient(api_key="ld_k", source="async-suite") as client:
        result = await client.send("user.signup", subject="user_42")

    assert result is not None and result.event_id == "evt_1"
    assert json.loads(route.calls[0].request.content)["subject"] == "user_42"


@respx.mock
async def test_async_client_retries_a_5xx_once() -> None:
    route = respx.post(ENDPOINT).mock(
        side_effect=[httpx.Response(503, text="boom"), accepted()]
    )

    async with AsyncLogDuckClient(api_key="ld_k", source="s", max_retry_delay=0) as client:
        result = await client.send("user.signup")

    assert result is not None and result.success
    assert route.call_count == 2


@respx.mock
async def test_async_client_reuses_the_idempotency_key_across_a_retry() -> None:
    route = respx.post(ENDPOINT).mock(
        side_effect=[httpx.Response(503, text="boom"), accepted()]
    )

    async with AsyncLogDuckClient(api_key="ld_k", source="s", max_retry_delay=0) as client:
        await client.send("user.signup")

    assert (
        route.calls[0].request.headers["idempotency-key"]
        == route.calls[1].request.headers["idempotency-key"]
    )


@respx.mock
async def test_async_client_surfaces_retry_after() -> None:
    respx.post(ENDPOINT).mock(return_value=rate_limited("45"))

    async with AsyncLogDuckClient(
        api_key="ld_k", source="s", throw_on_error=True, max_retry_delay=10
    ) as client:
        with pytest.raises(LogDuckError) as excinfo:
            await client.send("user.signup")

    assert excinfo.value.retry_after == 45.0


@respx.mock
async def test_async_client_returns_none_instead_of_raising_by_default() -> None:
    respx.post(ENDPOINT).mock(return_value=httpx.Response(401, text="nope"))

    async with AsyncLogDuckClient(api_key="ld_k", source="s") as client:
        assert await client.send("user.signup") is None


@respx.mock
async def test_async_client_serialises_data_and_never_raises_by_default() -> None:
    route = respx.post(ENDPOINT).mock(return_value=accepted())

    async with AsyncLogDuckClient(api_key="ld_k", source="s") as client:
        assert await client.send("order.placed", data={"total": Decimal("1.5")}) is not None
        assert await client.send("order.placed", data={"opaque": object()}) is None
        assert await client.send("order.placed", time=datetime(2026, 1, 1)) is None

    assert route.call_count == 1
    assert json.loads(route.calls[0].request.content)["data"] == {"total": 1.5}


@respx.mock
async def test_async_client_propagates_cancellation_during_the_request() -> None:
    # Cancelling is the caller's decision, not a network failure: it must
    # neither be swallowed into None nor retried.
    started = asyncio.Event()

    async def hang(request: httpx.Request) -> httpx.Response:
        started.set()
        await asyncio.sleep(60)
        return accepted()

    route = respx.post(ENDPOINT).mock(side_effect=hang)

    async with AsyncLogDuckClient(api_key="ld_k", source="s") as client:
        task = asyncio.create_task(client.send("user.signup"))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    # respx records a call only once it returns, so the hung one never counts.
    assert route.call_count == 0


@respx.mock
async def test_async_client_propagates_cancellation_during_the_retry_wait() -> None:
    route = respx.post(ENDPOINT).mock(return_value=httpx.Response(503, text="boom"))

    async with AsyncLogDuckClient(api_key="ld_k", source="s") as client:
        task = asyncio.create_task(client.send("user.signup"))
        while route.call_count == 0:
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert route.call_count == 1


# -- the API key -----------------------------------------------------------


@respx.mock
def test_trims_whitespace_around_the_api_key() -> None:
    # A key read from a mounted secret file or an env var often ends in "\n".
    route = respx.post(ENDPOINT).mock(return_value=accepted())
    client = LogDuckClient(api_key="  ld_secret_key\n", source="s")

    assert client.validate_configuration() is True
    assert client.send("user.signup") is not None
    assert route.calls[0].request.headers["x-api-key"] == "ld_secret_key"


@pytest.mark.parametrize(
    "key",
    ["ld_SECRET\r\nX-Evil: 1", "ld_SE\nCRET", "ld_SE\tCRET", "ld_SE\x7fCRET", "ld_SE\u00e6CRET"],
)
@respx.mock
def test_an_api_key_a_header_cannot_carry_never_reaches_a_log_or_an_error(
    key: str, caplog: pytest.LogCaptureFixture
) -> None:
    route = respx.post(ENDPOINT).mock(return_value=accepted())

    with caplog.at_level(logging.DEBUG, logger="logduck"):
        client = LogDuckClient(api_key=key, source="s", max_retry_delay=0)
        assert client.validate_configuration() is False
        assert client.send("user.signup") is None

        strict = LogDuckClient(api_key=key, source="s", throw_on_error=True)
        with pytest.raises(LogDuckError) as excinfo:
            strict.send("user.signup")

    # Refused locally as a configuration error: no request, so nothing retried.
    assert route.call_count == 0
    assert excinfo.value.status == 400
    assert "API key is invalid" in excinfo.value.message
    for text in (caplog.text, str(excinfo.value), repr(excinfo.value), repr(client)):
        assert "CRET" not in text
    assert "API key is invalid" in caplog.text


@respx.mock
def test_an_empty_api_key_fails_locally() -> None:
    route = respx.post(ENDPOINT).mock(return_value=accepted())
    client = LogDuckClient(api_key="   ", source="s", throw_on_error=True)

    with pytest.raises(LogDuckError, match="API key is not configured"):
        client.send("user.signup")
    assert route.call_count == 0


@respx.mock
def test_a_header_httpx_refuses_is_reported_without_its_value(
    client: LogDuckClient, caplog: pytest.LogCaptureFixture
) -> None:
    route = respx.post(ENDPOINT).mock(
        side_effect=httpx.LocalProtocolError("Illegal header value b'ld_SECRET'")
    )

    with caplog.at_level(logging.WARNING, logger="logduck"):
        assert client.send("user.signup") is None

    assert route.call_count == 1  # not retried
    assert "ld_SECRET" not in caplog.text


def test_the_client_repr_omits_the_api_key() -> None:
    assert "ld_secret" not in repr(LogDuckClient(api_key="ld_secret", source="s"))
    assert "ld_secret" not in repr(AsyncLogDuckClient(api_key="ld_secret", source="s"))


# -- time limits -----------------------------------------------------------


class _TrickleStream(httpx.SyncByteStream, httpx.AsyncByteStream):
    """A body that arrives one byte at a time: no single read ever waits long."""

    def __init__(self, chunks: int = 40, gap: float = 0.1) -> None:
        self._chunks, self._gap = chunks, gap

    def __iter__(self):  # type: ignore[no-untyped-def]
        import time

        for _ in range(self._chunks):
            time.sleep(self._gap)
            yield b" "

    async def __aiter__(self):  # type: ignore[no-untyped-def]
        for _ in range(self._chunks):
            await asyncio.sleep(self._gap)
            yield b" "


def trickling() -> httpx.Response:
    return httpx.Response(200, stream=_TrickleStream())


@respx.mock
def test_the_timeout_bounds_the_whole_attempt_not_each_read() -> None:
    import time

    route = respx.post(ENDPOINT).mock(side_effect=lambda request: trickling())
    client = LogDuckClient(
        api_key="ld_k", source="s", throw_on_error=True, timeout=0.5, max_retry_delay=0
    )

    started = time.monotonic()
    with pytest.raises(LogDuckError) as excinfo:
        client.send("user.signup")

    # 40 bytes 0.1s apart would take 4s. The budget is timeout + max_retry_delay
    # = 0.5s, which leaves no room for the 1s retry.
    assert time.monotonic() - started < 1.5
    assert excinfo.value.message == "Request timed out (after 1 attempt)"
    assert excinfo.value.status is None
    assert route.call_count == 1


@respx.mock
async def test_async_timeout_bounds_the_whole_attempt_not_each_read() -> None:
    import time

    respx.post(ENDPOINT).mock(side_effect=lambda request: trickling())
    client = AsyncLogDuckClient(
        api_key="ld_k", source="s", throw_on_error=True, timeout=0.5, max_retry_delay=0
    )

    started = time.monotonic()
    with pytest.raises(LogDuckError, match=r"^Request timed out \(after 1 attempt\)$"):
        await client.send("user.signup")
    assert time.monotonic() - started < 1.5


@respx.mock
def test_a_retry_that_would_overrun_the_budget_is_not_attempted() -> None:
    import time

    def slow_503(request: httpx.Request) -> httpx.Response:
        time.sleep(0.6)
        return httpx.Response(503, text="boom")

    # Budget 1s + 0s: 0.6s spent, so the 1s retry wait does not fit.
    route = respx.post(ENDPOINT).mock(side_effect=slow_503)
    client = LogDuckClient(
        api_key="ld_k", source="s", throw_on_error=True, timeout=1.0, max_retry_delay=0
    )

    with pytest.raises(LogDuckError, match="after 1 attempt"):
        client.send("user.signup")
    assert route.call_count == 1


@respx.mock
def test_a_retry_inside_the_budget_is_attempted() -> None:
    route = respx.post(ENDPOINT).mock(side_effect=[httpx.Response(503), accepted()])
    client = LogDuckClient(api_key="ld_k", source="s", timeout=1.0, max_retry_delay=1.0)

    assert client.send("user.signup") is not None
    assert route.call_count == 2


def test_the_per_phase_timeouts_shrink_toward_one_deadline() -> None:
    import time

    from logduck.client import _RemainingTimeouts

    timeouts = _RemainingTimeouts(time.monotonic() + 0.3)
    first = timeouts.get("read")
    time.sleep(0.1)

    assert first <= 0.3
    assert timeouts.get("read") < first
    assert timeouts["connect"] < first
    time.sleep(0.3)
    assert timeouts.get("write") == pytest.approx(0.001)  # expired, but never 0


# -- event loops -----------------------------------------------------------


def test_one_async_client_works_across_event_loops() -> None:
    # httpx pools are bound to the loop that opened them; asyncio.run per job,
    # async_to_sync and Celery each start a new loop, and every send after the
    # first loop used to fail with "Event loop is closed".
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Accept(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            out = b'{"success":true,"eventId":"e","time":"t"}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Accept)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        client = AsyncLogDuckClient(
            api_key="ld_k", source="s", throw_on_error=True,
            base_url=f"http://127.0.0.1:{server.server_port}",
        )
        first = asyncio.run(client.send("user.signup"))
        second = asyncio.run(client.send("user.signup"))
        asyncio.run(client.aclose())
    finally:
        server.shutdown()

    assert first is not None and second is not None


async def test_a_closed_async_client_fails_instead_of_reopening() -> None:
    client = AsyncLogDuckClient(api_key="ld_k", source="s", throw_on_error=True)
    await client.aclose()

    with pytest.raises(LogDuckError, match="closed"):
        await client.send("user.signup")


# -- base_url --------------------------------------------------------------


@pytest.mark.parametrize(
    "base_url",
    [
        "api.logduck.com",
        "ftp://api.logduck.com",
        "https://",
        "http://api.logduck.com",
        "http://example.com:8080",
        "https://api.logduck.com:notaport",
    ],
)
@respx.mock
def test_an_unusable_base_url_is_a_configuration_error(base_url: str) -> None:
    route = respx.route().mock(return_value=accepted())
    client = LogDuckClient(api_key="ld_k", source="s", base_url=base_url, throw_on_error=True)

    assert client.validate_configuration() is False
    with pytest.raises(LogDuckError, match="base_url") as excinfo:
        client.send("user.signup")
    assert excinfo.value.status == 400
    assert route.call_count == 0  # refused locally, never retried


@pytest.mark.parametrize(
    "base_url",
    [
        "https://api.logduck.com",
        "https://self-hosted.example.com/logduck/",
        "http://localhost:5001",
        "http://127.0.0.1:8080",
        "http://[::1]:8080",
    ],
)
def test_https_and_local_http_base_urls_are_accepted(base_url: str) -> None:
    assert LogDuckClient(api_key="ld_k", source="s", base_url=base_url).validate_configuration()


# -- sizes and inputs the server would refuse ------------------------------


@respx.mock
def test_refuses_a_body_over_64_kib_before_sending() -> None:
    # data just under its own 56 KiB limit, plus fields of control characters,
    # each escaped as \u0001 - six bytes apiece. The server answered 413.
    route = respx.post(ENDPOINT).mock(return_value=accepted())
    client = LogDuckClient(api_key="ld_k", source="\x01" * 200, throw_on_error=True)

    with pytest.raises(LogDuckError) as excinfo:
        client.send(
            "a.b",
            subject="\x01" * 500,
            session_id="\x01" * 256,
            message="\x01" * 500,
            data={"k": "x" * (56 * 1024 - 8)},
        )

    assert excinfo.value.status == 413
    assert excinfo.value.code == "PAYLOAD_TOO_LARGE"
    assert "the limit is 65536" in excinfo.value.message
    assert not route.called


@pytest.mark.parametrize(
    ("data", "fits"),
    [
        # Python writes 1e+16 (5 bytes); JSON.stringify writes 10000000000000000 (17).
        ({"v": [1e16] * 9000}, False),
        # 1e-05 (6 bytes with the comma) against 0.00001 (8): 7,000 is 56,000
        # bytes to the server, 7,500 is 60,000 - though only 45,000 in Python.
        ({"v": [1e-5] * 7000}, True),
        ({"v": [1e-5] * 7500}, False),
        # 5.0 against 5: 60,000 bytes in Python, 30,000 to the server, which
        # accepts it, so the SDK must too.
        ({"v": [5.0] * 15000}, True),
    ],
)
@respx.mock
def test_measures_data_as_the_server_does(data: dict, fits: bool) -> None:
    respx.post(ENDPOINT).mock(return_value=accepted())
    client = LogDuckClient(api_key="ld_k", source="s", throw_on_error=True)

    if fits:
        assert client.send("a.b", data=data) is not None
    else:
        with pytest.raises(LogDuckError, match="over the limit of 57344"):
            client.send("a.b", data=data)


@pytest.mark.parametrize(
    ("value", "javascript"),
    [
        (0.0, "0"), (-0.0, "0"), (5.0, "5"), (0.1, "0.1"), (123.456, "123.456"),
        (1e16, "10000000000000000"), (1.5e16, "15000000000000000"), (-1e16, "-10000000000000000"),
        (1e20, "100000000000000000000"), (1e21, "1e+21"), (1.25e30, "1.25e+30"),
        (1e-5, "0.00001"), (1e-6, "0.000001"), (1e-7, "1e-7"), (1.5e-7, "1.5e-7"),
        (5e-324, "5e-324"),
    ],
)
def test_numbers_are_measured_as_javascript_writes_them(value: float, javascript: str) -> None:
    from logduck.client import _js_number

    assert _js_number(value) == javascript


@pytest.mark.parametrize("field", ["subject", "session_id", "message", "emoji"])
@respx.mock
def test_a_lone_surrogate_is_refused_with_the_field_named(
    field: str, strict_client: LogDuckClient
) -> None:
    # A file name decoded with surrogateescape, for one.
    route = respx.post(ENDPOINT).mock(return_value=accepted())

    with pytest.raises(LogDuckError) as excinfo:
        strict_client.send("a.b", **{field: "file-\udcff"})

    assert excinfo.value.status == 400
    assert excinfo.value.message == (
        f"{field} contains a lone surrogate (U+DCFF), which is not valid Unicode text"
    )
    assert not route.called


@respx.mock
def test_a_lone_surrogate_in_data_is_refused_with_a_clear_message(
    strict_client: LogDuckClient,
) -> None:
    respx.post(ENDPOINT).mock(return_value=accepted())

    with pytest.raises(LogDuckError, match=r"^data contains a lone surrogate \(U\+D800\)"):
        strict_client.send("a.b", data={"name": "\ud800"})


@respx.mock
def test_a_date_is_refused_as_time(strict_client: LogDuckClient) -> None:
    # It went out as "2026-12-23", which the server refuses: no time, no zone.
    route = respx.post(ENDPOINT).mock(return_value=accepted())

    with pytest.raises(LogDuckError, match="time must be an aware datetime") as excinfo:
        strict_client.send("a.b", time=date(2026, 12, 23))  # type: ignore[arg-type]

    assert excinfo.value.status == 400
    assert not route.called


# -- wrongly typed settings and IDs -----------------------------------------


@respx.mock
def test_an_id_may_be_an_int_or_a_uuid(client: LogDuckClient) -> None:
    route = respx.post(ENDPOINT).mock(return_value=accepted())
    session = uuid.uuid4()

    client.user_id = 42  # type: ignore[assignment]
    client.send("order.placed", subject=9127, session_id=session)  # type: ignore[arg-type]

    sent = json.loads(route.calls.last.request.content)
    assert (sent["subject"], sent["sessionid"], sent["userid"]) == ("9127", str(session), "42")
    assert client.validate_configuration() is True


@respx.mock
def test_a_field_of_the_wrong_type_is_named(strict_client: LogDuckClient) -> None:
    route = respx.post(ENDPOINT).mock(return_value=accepted())

    with pytest.raises(LogDuckError, match="message must be a string, not a dict"):
        strict_client.send("order.placed", message={})  # type: ignore[arg-type]
    strict_client.user_id = ["a"]  # type: ignore[assignment]
    with pytest.raises(LogDuckError, match="default user_id must be a string, not a list"):
        strict_client.send("order.placed")

    assert strict_client.validate_configuration() is False
    assert not route.called


@pytest.mark.parametrize("cls", [LogDuckClient, AsyncLogDuckClient])
@pytest.mark.parametrize(
    "option",
    [{"timeout": "30"}, {"timeout": httpx.Timeout(5)}, {"max_retry_delay": None}],
)
def test_a_wrongly_typed_limit_is_refused_by_the_constructor(cls: type, option: dict) -> None:
    with pytest.raises(TypeError, match="must be a number of seconds"):
        cls("ld_test_key", "test-suite", **option)


# -- the connection ---------------------------------------------------------


@respx.mock
async def test_the_key_never_follows_a_redirect() -> None:
    respx.post(ENDPOINT).mock(
        return_value=httpx.Response(307, headers={"Location": "https://elsewhere.example/"})
    )
    elsewhere = respx.post("https://elsewhere.example/").mock(return_value=accepted())

    with httpx.Client(follow_redirects=True) as http:
        assert LogDuckClient("ld_test_key", "test-suite", http_client=http).send("a.b") is None
    async with httpx.AsyncClient(follow_redirects=True) as async_http:
        async_client = AsyncLogDuckClient("ld_test_key", "test-suite", http_client=async_http)
        assert await async_client.send("a.b") is None

    assert not elsewhere.called


async def test_the_async_client_recovers_after_a_burst_that_timed_out() -> None:
    hanging = True

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            if hanging:
                await asyncio.sleep(30)
            length = int(head.lower().split(b"content-length: ")[1].split(b"\r\n")[0])
            await reader.readexactly(length)
            body = accepted().content
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0, backlog=1024)
    port = server.sockets[0].getsockname()[1]
    client = AsyncLogDuckClient(
        "ld_test_key",
        "test-suite",
        base_url=f"http://127.0.0.1:{port}",
        timeout=1,
        retry_enabled=False,
    )

    burst = await asyncio.gather(*(client.send("a.b") for _ in range(300)))
    hanging = False
    after = await asyncio.gather(*(client.send("a.b") for _ in range(5)))

    assert burst == [None] * 300
    assert all(after)
    await client.aclose()
    server.close()


@respx.mock
def test_an_unknown_response_charset_is_read_as_utf8(client: LogDuckClient) -> None:
    respx.post(ENDPOINT).mock(
        return_value=httpx.Response(
            200, content=accepted().content, headers={"Content-Type": "application/json; charset=x"}
        )
    )

    assert client.send("a.b") is not None
