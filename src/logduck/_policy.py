"""What to do about a response, decided once for both clients.

The sync and async clients differ only in how they perform a request and how
they sleep. Keeping the *policy* — what counts as retryable, how long to wait,
what error to raise — in one place is what stops the two drifting apart, and
makes the rules testable without any HTTP at all.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

from .errors import LogDuckError

__all__ = ["Retry", "Fail", "Succeed", "Decision", "decide_response", "decide_transport_error"]

#: Delay before retrying a 5xx or a network failure.
TRANSIENT_RETRY_SECONDS = 1.0

#: The server rate-limits in fixed one-minute windows, so a missing or
#: unparseable ``Retry-After`` cannot mean less than a full window. Assume the
#: maximum rather than retrying immediately and adding load to a server that
#: just asked us to back off.
RETRY_AFTER_FALLBACK_SECONDS = 60.0

#: The 429 code for the project's monthly event cap, as opposed to the
#: per-minute rate limit (``RATE_LIMIT_ERROR``).
EVENT_CAP_EXCEEDED = "EVENT_CAP_EXCEEDED"


@dataclass(frozen=True)
class Retry:
    """Wait ``delay`` seconds, then send the same request again."""

    delay: float
    reason: str


@dataclass(frozen=True)
class Fail:
    """Give up. ``error`` is raised or logged depending on ``throw_on_error``."""

    error: LogDuckError
    warning: str


@dataclass(frozen=True)
class Succeed:
    """The response is a 2xx; the caller parses the body."""


Decision = Retry | Fail | Succeed


def decide_response(
    *,
    status: int,
    headers: Mapping[str, str],
    body: str,
    attempt: int,
    max_attempts: int,
    max_retry_delay: float,
    remaining: float | None = None,
) -> Decision:
    """Classify an HTTP response.

    ``remaining`` is what is left of the send's time budget, in seconds, or
    ``None`` for no budget. A retry whose wait would not end before the budget
    does is not attempted.
    """
    if 200 <= status < 300:
        return Succeed()

    code, server_message, details = _error_info(body)

    if status == 429 and code == EVENT_CAP_EXCEEDED:
        # The project's monthly cap. Nothing clears it before the billing cycle
        # resets, so retrying - now or after a minute - only spends requests on
        # the same refusal. Retry-After, when present, is the time to the reset.
        resets_at = details.get("resetsAt")
        message = "Monthly event cap reached for this project"
        if isinstance(resets_at, str) and resets_at:
            message += f"; resets at {resets_at}"
        return Fail(
            LogDuckError(
                message,
                status=status,
                body=body,
                retry_after=_retry_after_seconds(_get_header(headers, "retry-after")),
                code=code,
            ),
            f"event dropped: {message}",
        )

    # 429 is the one 4xx worth retrying: the server tells us when its window
    # resets, and the unchanged Idempotency-Key makes the retry safe.
    if status == 429:
        retry_after = parse_retry_after(_get_header(headers, "retry-after"))

        if (
            attempt < max_attempts
            and retry_after <= max_retry_delay
            and _fits(retry_after, remaining)
        ):
            return Retry(retry_after, f"rate limited, retrying in {retry_after:.0f}s")

        # Out of attempts, or the wait is longer than a caller should be
        # blocked for. Surface retry_after so the event can be queued.
        return Fail(
            LogDuckError(
                f"Rate limit exceeded. Retry after {retry_after:.0f}s.",
                status=status,
                body=body,
                retry_after=retry_after,
                code=code,
            ),
            f"event dropped: rate limit exceeded, retry after {retry_after:.0f}s",
        )

    # A redirect is never followed: the POST would have to be replayed against
    # a URL nobody configured. It is a wrong base_url, and retrying meets it again.
    if status < 400:
        location = _get_header(headers, "location")
        message = f"Request was redirected with status {status}"
        if location:
            message += f" to {location}"
        message += "; check base_url"
        return Fail(
            LogDuckError(message, status=status, body=body, code=code),
            f"event failed: {message}",
        )

    # Any other 4xx is our fault and will fail identically next time.
    if 400 <= status < 500:
        message = server_message or _client_error_message(status)
        return Fail(
            LogDuckError(message, status=status, body=body, code=code),
            f"event failed: {message}",
        )

    if attempt < max_attempts and _fits(TRANSIENT_RETRY_SECONDS, remaining):
        return Retry(
            TRANSIENT_RETRY_SECONDS,
            f"request failed with status {status}, retrying",
        )

    message = f"Request failed with status {status} after {_attempts(attempt)}"
    if server_message:
        message += f": {server_message}"
    return Fail(
        LogDuckError(message, status=status, body=body, code=code),
        f"event failed after {_attempts(attempt)}",
    )


def decide_transport_error(
    *, reason: str, attempt: int, max_attempts: int, remaining: float | None = None
) -> Decision:
    """Classify a network failure or timeout — no response ever arrived.

    ``reason`` is the text reported for it, chosen by the caller so that it
    never echoes a header value.
    """
    if attempt < max_attempts and _fits(TRANSIENT_RETRY_SECONDS, remaining):
        return Retry(TRANSIENT_RETRY_SECONDS, f"request failed ({reason}), retrying")

    return Fail(
        LogDuckError(f"{reason} (after {_attempts(attempt)})"),
        f"event failed after {_attempts(attempt)}: {reason}",
    )


def _fits(wait: float, remaining: float | None) -> bool:
    """A wait fits when it ends before the budget does, leaving the retry some time."""
    return remaining is None or wait < remaining


def _attempts(count: int) -> str:
    return "1 attempt" if count == 1 else f"{count} attempts"


def parse_retry_after(header: str | None) -> float:
    """Seconds to wait on a rate limit, falling back to a full window.

    ``Retry-After`` may be delta-seconds or an HTTP-date. Treating the date
    form as unparseable would fall back to a full minute and drop events that
    were only seconds away from being sendable.
    """
    seconds = _retry_after_seconds(header)
    return RETRY_AFTER_FALLBACK_SECONDS if seconds is None else seconds


def _retry_after_seconds(header: str | None) -> float | None:
    """Seconds from either form of ``Retry-After``; ``None`` when absent or unreadable."""
    if not header:
        return None

    try:
        seconds = float(header)
    except ValueError:
        pass
    else:
        # float() also accepts "nan" and "inf", which no server means.
        return max(0.0, seconds) if math.isfinite(seconds) else None

    try:
        when = parsedate_to_datetime(header)
    except (TypeError, ValueError):
        return None

    if when is None:
        return None

    # An HTTP-date without a timezone is UTC by definition.
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)

    return max(0.0, (when - datetime.now(UTC)).total_seconds())


def _get_header(headers: Mapping[str, str], name: str) -> str | None:
    """Case-insensitive lookup, since a plain dict is allowed here in tests."""
    for key, value in headers.items():
        if key.lower() == name:
            return value
    return None


def _error_info(body: str) -> tuple[str | None, str | None, Mapping[str, Any]]:
    """The server's ``{"error": {"code", "message", "details"}}``, as far as it is there.

    Anything else - an empty body, HTML from a proxy, a different shape - gives
    nothing rather than an error: the status alone still decides what happens.
    """
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        return None, None, {}

    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        return None, None, {}

    code = error.get("code")
    message = error.get("message")
    details = error.get("details")
    return (
        code if isinstance(code, str) and code else None,
        message if isinstance(message, str) and message else None,
        details if isinstance(details, dict) else {},
    )


def _client_error_message(status: int) -> str:
    """Used only when the server's body did not say what was wrong."""
    return {
        400: "Validation error",
        401: "API key missing, invalid, expired or revoked",
        403: (
            "Refused: the project or environment is archived, "
            "or this key does not allow this origin"
        ),
        413: "Payload too large",
    }.get(status, f"Request failed with status {status}")
