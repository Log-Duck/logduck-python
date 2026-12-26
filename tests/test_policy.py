"""The retry rules, tested without any HTTP.

These are the decisions both clients defer to, so pinning them here is what
keeps the sync and async paths from diverging.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from logduck._policy import (
    RETRY_AFTER_FALLBACK_SECONDS,
    Fail,
    Retry,
    Succeed,
    decide_response,
    parse_retry_after,
)


def decide(status: int, *, attempt: int = 1, headers: dict | None = None, cap: float = 10.0):
    return decide_response(
        status=status,
        headers=httpx.Headers(headers or {}),
        body="",
        attempt=attempt,
        max_attempts=2,
        max_retry_delay=cap,
    )


def test_2xx_succeeds() -> None:
    assert isinstance(decide(200), Succeed)


def test_5xx_retries_while_attempts_remain() -> None:
    assert isinstance(decide(503, attempt=1), Retry)


def test_5xx_fails_once_attempts_run_out() -> None:
    assert isinstance(decide(503, attempt=2), Fail)


def test_4xx_never_retries() -> None:
    # It will fail identically the second time; retrying only doubles the load.
    for status in (400, 401, 403, 404, 422):
        assert isinstance(decide(status, attempt=1), Fail), status


def test_429_retries_when_the_wait_is_within_the_cap() -> None:
    decision = decide(429, headers={"Retry-After": "5"}, cap=10)

    assert isinstance(decision, Retry)
    assert decision.delay == 5.0


def test_429_gives_up_when_the_wait_exceeds_the_cap() -> None:
    # The server rate-limits in one-minute windows. Blocking a caller for a
    # full window is worse than dropping the event, so the failure carries
    # retry_after and lets the application queue it instead.
    decision = decide(429, headers={"Retry-After": "45"}, cap=10)

    assert isinstance(decision, Fail)
    assert decision.error.retry_after == 45.0


def test_header_lookup_is_case_insensitive() -> None:
    decision = decide(429, headers={"retry-after": "5"}, cap=10)

    assert isinstance(decision, Retry)
    assert decision.delay == 5.0


def test_missing_retry_after_assumes_a_full_window() -> None:
    assert parse_retry_after(None) == RETRY_AFTER_FALLBACK_SECONDS


def test_unparseable_retry_after_assumes_a_full_window() -> None:
    # Anything else would risk rounding down to zero and hammering a server
    # that just asked us to back off.
    assert parse_retry_after("soon") == RETRY_AFTER_FALLBACK_SECONDS


def test_retry_after_accepts_delta_seconds() -> None:
    assert parse_retry_after("30") == 30.0


def test_retry_after_accepts_an_http_date() -> None:
    # The spec allows either form. Treating the date form as unparseable would
    # fall back to a full minute and delay events needlessly.
    when = datetime.now(UTC) + timedelta(seconds=45)
    header = when.strftime("%a, %d %b %Y %H:%M:%S GMT")

    assert 43 <= parse_retry_after(header) <= 46


def test_a_retry_after_in_the_past_is_clamped_to_zero() -> None:
    when = datetime.now(UTC) - timedelta(seconds=30)
    header = when.strftime("%a, %d %b %Y %H:%M:%S GMT")

    assert parse_retry_after(header) == 0.0


# -- error bodies ----------------------------------------------------------


def error_body(code: str, message: str = "", **details: object) -> str:
    error: dict[str, object] = {"code": code}
    if message:
        error["message"] = message
    if details:
        error["details"] = details
    return json.dumps({"error": error, "statusCode": 0})


def decide_body(status: int, body: str, *, headers: dict | None = None, attempt: int = 1):
    return decide_response(
        status=status,
        headers=httpx.Headers(headers or {}),
        body=body,
        attempt=attempt,
        max_attempts=2,
        max_retry_delay=10_000,
    )


def test_the_event_cap_is_never_retried_even_when_the_wait_fits() -> None:
    # Nothing clears the cap before the billing cycle resets, so a retry is
    # only another request spent on the same refusal.
    decision = decide_body(
        429,
        error_body("EVENT_CAP_EXCEEDED", "cap", resetsAt="2027-01-01T00:00:00.000Z"),
        headers={"Retry-After": "5"},
    )

    assert isinstance(decision, Fail)
    assert decision.error.code == "EVENT_CAP_EXCEEDED"
    assert decision.error.retry_after == 5.0
    assert decision.error.message == (
        "Monthly event cap reached for this project; resets at 2027-01-01T00:00:00.000Z"
    )


def test_the_event_cap_without_retry_after_has_no_retry_after() -> None:
    # The 60s rate-limit fallback would have a queue resend every minute until
    # the cycle ends.
    decision = decide_body(429, error_body("EVENT_CAP_EXCEEDED"))

    assert isinstance(decision, Fail)
    assert decision.error.retry_after is None
    assert decision.error.message == "Monthly event cap reached for this project"


def test_a_rate_limit_keeps_its_code_and_its_fallback() -> None:
    decision = decide_body(429, error_body("RATE_LIMIT_ERROR", "Rate limit exceeded"), attempt=2)

    assert isinstance(decision, Fail)
    assert decision.error.code == "RATE_LIMIT_ERROR"
    assert decision.error.retry_after == RETRY_AFTER_FALLBACK_SECONDS


def test_a_429_with_a_body_that_is_not_json_is_a_rate_limit() -> None:
    decision = decide_body(429, "<html>Too Many Requests</html>", headers={"Retry-After": "5"})

    assert isinstance(decision, Retry)


@pytest.mark.parametrize("status", [400, 401, 403, 413])
def test_a_4xx_reports_the_servers_message(status: int) -> None:
    decision = decide_body(status, error_body("SOME_CODE", "Environment is archived"))

    assert isinstance(decision, Fail)
    assert decision.error.message == "Environment is archived"
    assert decision.error.code == "SOME_CODE"
    assert "Environment is archived" in decision.warning


@pytest.mark.parametrize(
    ("status", "message"),
    [
        (400, "Validation error"),
        (401, "API key missing, invalid, expired or revoked"),
        (
            403,
            "Refused: the project or environment is archived, "
            "or this key does not allow this origin",
        ),
        (413, "Payload too large"),
        (404, "Request failed with status 404"),
    ],
)
def test_a_4xx_without_a_server_message_gets_a_default(status: int, message: str) -> None:
    for body in ("", "not json", "[]", '{"error":"flat string"}', '{"error":{"message":7}}'):
        decision = decide_body(status, body)

        assert isinstance(decision, Fail)
        assert decision.error.message == message, body
        assert decision.error.code is None


def test_a_final_5xx_includes_the_servers_message() -> None:
    decision = decide_body(500, error_body("INTERNAL_ERROR", "boom"), attempt=2)

    assert isinstance(decision, Fail)
    assert decision.error.message == "Request failed with status 500 after 2 attempts: boom"
    assert decision.error.code == "INTERNAL_ERROR"


@pytest.mark.parametrize("header", ["nan", "inf", "-inf"])
def test_a_non_finite_retry_after_assumes_a_full_window(header: str) -> None:
    assert parse_retry_after(header) == RETRY_AFTER_FALLBACK_SECONDS


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_a_redirect_is_not_retried_and_names_the_target(status: int) -> None:
    decision = decide(status, headers={"Location": "https://example.invalid/v1/events"})

    assert isinstance(decision, Fail)
    assert decision.error.status == status
    assert decision.error.message == (
        f"Request was redirected with status {status} to "
        "https://example.invalid/v1/events; check base_url"
    )


def test_a_retry_that_does_not_fit_the_budget_is_not_attempted() -> None:
    def with_remaining(status: int, remaining: float, headers: dict | None = None):
        return decide_response(
            status=status, headers=httpx.Headers(headers or {}), body="",
            attempt=1, max_attempts=2, max_retry_delay=10.0, remaining=remaining,
        )

    assert isinstance(with_remaining(503, 1.5), Retry)
    assert isinstance(with_remaining(503, 1.0), Fail)  # must end before the budget does
    assert isinstance(with_remaining(429, 6.0, {"Retry-After": "5"}), Retry)
    assert isinstance(with_remaining(429, 4.0, {"Retry-After": "5"}), Fail)
