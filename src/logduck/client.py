"""Sync and async clients for posting events to LogDuck."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time as _time
import uuid
from collections.abc import Mapping, Set
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any
from urllib.parse import urlsplit

import httpx

from ._policy import Decision, Fail, Retry, Succeed, decide_response, decide_transport_error
from .errors import LogDuckError
from .models import LogDuckResponse

__all__ = ["LogDuckClient", "AsyncLogDuckClient"]

DEFAULT_BASE_URL = "https://api.logduck.com"

_LIMITS = {
    "type": 100,
    "source": 200,
    "subject": 500,
    "session_id": 256,
    "message": 500,
    "emoji": 32,
    "user_id": 128,
}

#: The server's rule for a type, which it lowercases first.
_TYPE_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9_.]*")

_COUNTRY_PATTERN = re.compile(r"[A-Za-z]{2}")

#: A name with none of these looks empty, so the server refuses it.
_VISIBLE_CHARACTER = re.compile(r"[^\s\u200b-\u200d\u2060\ufeff]")

_PLACE_NAME_MAX = 100

#: The most ``data`` may weigh, as compact JSON in UTF-8 bytes - the server's
#: own rule. The whole request body is capped at 64 KiB, which leaves room for
#: the other fields beside it.
MAX_DATA_BYTES = 56 * 1024

#: The most the whole request body may weigh, in bytes; the server answers 413
#: above it.
MAX_BODY_BYTES = 64 * 1024

logger = logging.getLogger("logduck")


def _api_key_problem(api_key: str) -> str | None:
    """Why the key cannot be sent, or ``None``. Never quotes the key itself.

    Only printable ASCII can go in a header. httpx refuses anything else with
    an error that echoes the value, which would put the key in the logs.
    """
    if not api_key:
        return "API key is not configured"
    if any(not " " <= c <= "~" for c in api_key):
        return "API key is invalid: it contains a character that is not printable ASCII"
    return None


_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _base_url_problem(base_url: str) -> str | None:
    """Why ``base_url`` cannot be used, or ``None``.

    It must be an absolute http(s) URL with a host. Plain http would send the
    API key in the clear, so it is allowed only for this machine.
    """
    try:
        parts = urlsplit(base_url)
        host = parts.hostname
        _ = parts.port  # raises ValueError for a malformed port
    except ValueError:
        return "base_url is not a valid URL"
    if parts.scheme not in ("http", "https") or not host:
        return "base_url must be an absolute http(s) URL, e.g. https://api.logduck.com"
    if parts.scheme == "http" and host not in _LOOPBACK_HOSTS:
        return "base_url must use https; plain http is allowed only for localhost"
    return None


def _require_seconds(name: str, value: Any) -> None:
    """Refuse a wrongly typed time limit where it is set, not on every later send."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a number of seconds, not {_type_name(value)}")


def _limit(seconds: float | None) -> float | None:
    """A usable time limit, or ``None`` for none (absent, non-positive or infinite)."""
    if seconds is None or not math.isfinite(seconds) or seconds <= 0:
        return None
    return float(seconds)


class _Budget:
    """The time limits of one send.

    Each attempt gets ``timeout``, and the whole send - attempts, retry waits
    and all - gets ``timeout + max_retry_delay``, measured from the start, so a
    send never blocks its caller for longer than that. A retry whose wait would
    not end inside the budget is not attempted.
    """

    def __init__(self, timeout: float | None, max_retry_delay: float) -> None:
        self._attempt = _limit(timeout)
        self._deadline = (
            None
            if self._attempt is None
            else _time.monotonic() + self._attempt + max(max_retry_delay, 0.0)
        )

    def remaining(self) -> float | None:
        """Seconds left in the budget, or ``None`` when there is no limit."""
        return None if self._deadline is None else self._deadline - _time.monotonic()

    def next_attempt(self) -> float | None:
        """The limit for the attempt about to start: ``timeout``, or less if less is left."""
        remaining = self.remaining()
        if remaining is None or self._attempt is None:
            return self._attempt
        return max(min(self._attempt, remaining), 0.0)


#: The smallest socket timeout handed to httpcore. Zero would make the socket
#: non-blocking rather than time out.
_MIN_PHASE_TIMEOUT = 0.001


class _RemainingTimeouts(dict[str, float]):
    """httpx's per-request timeouts, recomputed against one deadline.

    httpx applies its timeout to each phase - connect, write, each read - so a
    response that trickles in can take any length of time while no single read
    waits long. httpcore looks the value up as each phase starts, so returning
    what is left of the deadline bounds the attempt as a whole; the body is
    also checked against the deadline between chunks.
    """

    _PHASES = ("connect", "read", "write", "pool")

    def __init__(self, deadline: float) -> None:
        super().__init__({phase: self._left(deadline) for phase in self._PHASES})
        self._deadline = deadline

    @staticmethod
    def _left(deadline: float) -> float:
        return max(deadline - _time.monotonic(), _MIN_PHASE_TIMEOUT)

    def get(self, key: str, default: Any = None) -> Any:
        if key in self._PHASES:
            return self._left(self._deadline)
        return super().get(key, default)

    def __getitem__(self, key: str) -> float:
        if key in self._PHASES:
            return self._left(self._deadline)
        return super().__getitem__(key)


class _InvalidEvent(ValueError):
    """An event the server would refuse, caught before it is sent."""

    status = 400
    code: str | None = None


class _PayloadTooLarge(_InvalidEvent):
    """A body over :data:`MAX_BODY_BYTES`, refused as the server's 413 would."""

    status = 413
    code = "PAYLOAD_TOO_LARGE"


def _utf16_len(value: str) -> int:
    """Length as the server counts it: UTF-16 code units, as JavaScript does.

    ``len()`` counts code points, so a character outside the Basic Multilingual
    Plane - most emoji - counts once here and twice there, and an event that
    passed this check would come back a 400.
    """
    return len(value.encode("utf-16-le", "surrogatepass")) // 2


def _type_name(value: Any) -> str:
    return f"a {type(value).__name__}"


def _id_text(value: Any) -> Any:
    """An ID as text: a database key is often an ``int`` or a ``UUID``."""
    if isinstance(value, (int, uuid.UUID)) and not isinstance(value, bool):
        return str(value)
    return value


def _lone_surrogate(name: str, value: str) -> str | None:
    """A lone UTF-16 surrogate is not Unicode text and has no UTF-8 form.

    It turns up in strings decoded with ``surrogateescape``, such as a file
    name that is not valid UTF-8, and the request body cannot carry it.
    """
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        return (
            f"{name} contains a lone surrogate (U+{ord(value[exc.start]):04X}), "
            "which is not valid Unicode text"
        )
    return None


@dataclass(frozen=True)
class _Event:
    """The arguments of one ``send``, as the caller passed them."""

    type: str
    subject: str | None
    session_id: str | None
    message: str | None
    time: datetime | str | None
    data: Mapping[str, Any] | None
    emoji: str | None
    user_id: str | None
    user_ip: str | None
    user_country: str | None
    user_region: str | None
    user_city: str | None
    user_latitude: float | Decimal | None
    user_longitude: float | Decimal | None


def _location_problem(event: _Event) -> str | None:
    """What is wrong with where the event says its user is, or ``None``. The server's rules."""
    # The format is left to the server: ipaddress accepts forms it refuses.
    if event.user_ip is not None and not event.user_ip.strip():
        return "user_ip must not be blank; leave it out instead"
    if event.user_country is not None and not _COUNTRY_PATTERN.fullmatch(event.user_country):
        return 'user_country must be a two-letter ISO 3166-1 code, e.g. "NO"'
    for name, place in (("user_region", event.user_region), ("user_city", event.user_city)):
        if place is None:
            continue
        if not _VISIBLE_CHARACTER.search(place):
            return f"{name} must not be blank; leave it out instead"
        if _utf16_len(place.strip()) > _PLACE_NAME_MAX:
            return f"{name} exceeds {_PLACE_NAME_MAX} characters"
        if event.user_country is None:
            return f"user_country is required with {name}"
    if (event.user_latitude is None) != (event.user_longitude is None):
        return "user_latitude and user_longitude must be set together"
    for name, degrees, limit in (
        ("user_latitude", event.user_latitude, 90),
        ("user_longitude", event.user_longitude, 180),
    ):
        if degrees is None:
            continue
        # Written so that NaN fails too. A bool is an int, but never a position.
        if (
            isinstance(degrees, bool)
            or not isinstance(degrees, (int, float, Decimal))
            or not abs(float(degrees)) <= limit
        ):
            return f"{name} must be a number between -{limit} and {limit}"
    return None


def _coordinate(degrees: float | Decimal) -> str:
    """Two decimals, about 1 km: what the server keeps.

    Rounding here means an exact position never leaves the process. A string
    because CloudEvents has no decimal type.
    """
    return f"{float(degrees):.2f}"


def _js_number(value: float) -> str:
    """``value`` as JavaScript's ``Number.prototype.toString`` writes it.

    Both pick the shortest digits that round-trip, so only the layout
    differs: JavaScript writes ``1e16`` as ``10000000000000000`` and ``1e-5``
    as ``0.00001``, where Python writes ``1e+16`` and ``1e-05``.
    """
    if value == 0:
        return "0"
    sign = "-" if value < 0 else ""
    mantissa, _, exponent = repr(abs(value)).partition("e")
    whole, _, fraction = mantissa.partition(".")
    digits = whole + fraction
    # value = 0.<digits> * 10**point
    point = len(whole) + (int(exponent) if exponent else 0)
    stripped = digits.lstrip("0")
    point -= len(digits) - len(stripped)
    digits = stripped.rstrip("0")
    k = len(digits)

    if k <= point <= 21:
        return sign + digits + "0" * (point - k)
    if 0 < point <= 21:
        return sign + digits[:point] + "." + digits[point:]
    if -6 < point <= 0:
        return sign + "0." + "0" * -point + digits
    e = point - 1
    exp = f"e{'+' if e >= 0 else '-'}{abs(e)}"
    return sign + (digits if k == 1 else digits[0] + "." + digits[1:]) + exp


def _js_json_size(encoded: str) -> int:
    """UTF-8 size of ``encoded`` as the server measures it: ``JSON.stringify`` of the parsed value.

    Numbers are where the two differ. Parsing the JSON back with hooks for its
    number tokens sees each one as written, and a large float can be three
    times longer in JavaScript (``1e+16`` against ``10000000000000000``).
    """
    delta = 0

    def number(token: str) -> None:
        nonlocal delta
        value = float(token)
        written = _js_number(value) if math.isfinite(value) else "null"
        delta += len(written) - len(token)

    json.loads(encoded, parse_float=number, parse_int=number)
    return len(encoded.encode("utf-8")) + delta


def _json_default(value: Any) -> Any:
    """Encode the common types ``json`` refuses, in the form the server expects.

    A ``datetime`` must carry a timezone: a bare local time cannot be placed on
    the timeline, and assuming UTC would mislabel it for every caller not
    running in UTC, so it is refused rather than guessed at.
    """
    if isinstance(value, datetime):
        if value.utcoffset() is None:
            raise _InvalidEvent(
                f"data contains a datetime without a timezone ({value.isoformat()}); "
                "use an aware datetime, e.g. datetime.now(timezone.utc)"
            )
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        # A JSON number, as the other SDKs send it. NaN and infinities have no
        # JSON form and are refused by allow_nan=False.
        return float(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Set):
        return list(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _dumps(value: Any) -> str:
    # Compact, and UTF-8 rather than \u escapes: that is the form the server
    # measures data in, and escapes would triple the size of non-Latin text.
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
        default=_json_default,
    )


class _BaseClient:
    """Configuration, validation and payload building.

    The two clients differ only in how they perform a request and how they
    sleep; everything else lives here or in :mod:`logduck._policy`.
    """

    def __init__(
        self,
        api_key: str,
        source: str,
        *,
        user_id: str | None = None,
        throw_on_error: bool = False,
        retry_enabled: bool = True,
        max_retry_delay: float = 10.0,
        timeout: float = 30.0,
        base_url: str = DEFAULT_BASE_URL,
    ) -> None:
        from . import __version__

        if timeout is not None:
            _require_seconds("timeout", timeout)
        _require_seconds("max_retry_delay", max_retry_delay)

        # Surrounding whitespace is trimmed: a key read from a file or an env
        # var commonly carries a trailing newline, and no key contains one.
        self.api_key = (api_key or "").strip()
        self.source = source or ""
        #: The user ID for events that set none of their own. Set it at sign-in
        #: and to ``None`` at sign-out, in an app with one signed-in user. Not
        #: for a server that handles several users, where it would put one
        #: person's ID on another's events.
        self.user_id = user_id
        self.throw_on_error = throw_on_error
        self.retry_enabled = retry_enabled
        self.max_retry_delay = max_retry_delay
        self.timeout = timeout
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self._user_agent = f"LogDuck-Python/{__version__}"

        key_problem = _api_key_problem(self.api_key)
        if key_problem:
            logger.warning("LogDuck %s - all requests will fail", key_problem)
        if not self.source:
            logger.warning("LogDuck source is not configured - all requests will fail")
        url_problem = _base_url_problem(self.base_url)
        if url_problem:
            logger.warning("LogDuck %s - all requests will fail", url_problem)

    def __repr__(self) -> str:
        # Deliberately without the API key.
        return f"{type(self).__name__}(source={self.source!r}, base_url={self.base_url!r})"

    # -- configuration -----------------------------------------------------

    def validate_configuration(self) -> bool:
        """Check the configuration without sending anything.

        Returns ``False`` and logs a warning for each problem, which makes it
        useful as a startup assertion.
        """
        valid = True

        key_problem = _api_key_problem(self.api_key)
        if key_problem:
            logger.warning("LogDuck validation failed: %s", key_problem)
            valid = False
        elif not self.api_key.startswith("ld_"):
            logger.warning("LogDuck validation failed: API key must start with 'ld_'")
            valid = False

        if not self.source:
            logger.warning("LogDuck validation failed: source is not configured")
            valid = False
        elif _utf16_len(self.source) > _LIMITS["source"]:
            logger.warning(
                "LogDuck validation failed: source exceeds %d characters", _LIMITS["source"]
            )
            valid = False

        user_id_problem = self._default_user_id_problem()
        if user_id_problem:
            logger.warning("LogDuck validation failed: %s", user_id_problem)
            valid = False

        url_problem = _base_url_problem(self.base_url)
        if url_problem:
            logger.warning("LogDuck validation failed: %s", url_problem)
            valid = False

        return valid

    def _default_user_id_problem(self) -> str | None:
        user_id = _id_text(self.user_id)
        if user_id is None:
            return None
        if not isinstance(user_id, str):
            return f"default user_id must be a string, not {_type_name(user_id)}"
        if _utf16_len(user_id) > _LIMITS["user_id"]:
            return f"default user_id exceeds {_LIMITS['user_id']} characters"
        return None

    # -- request construction ---------------------------------------------

    def _validate_event(self, event: _Event) -> str | None:
        type, time, data = event.type, event.time, event.data
        configuration_problem = _api_key_problem(self.api_key) or _base_url_problem(
            self.base_url
        )
        if configuration_problem:
            return configuration_problem
        for name in (
            "type", "subject", "session_id", "message", "emoji", "user_id",
            "user_ip", "user_country", "user_region", "user_city",
        ):
            text = getattr(event, name)
            if text is not None and not isinstance(text, str):
                return f"{name} must be a string, not {_type_name(text)}"
        if not type or not type.strip():
            return "type is required"
        if _utf16_len(type) > _LIMITS["type"]:
            return f"type exceeds {_LIMITS['type']} characters"
        if not _TYPE_PATTERN.fullmatch(type):
            return (
                "type may contain only letters, digits, underscores and dots, "
                "and must start with a letter"
            )
        if not self.source:
            return "source is not configured"
        if _utf16_len(self.source) > _LIMITS["source"]:
            return f"source exceeds {_LIMITS['source']} characters"
        for name in ("subject", "session_id", "message", "emoji", "user_id"):
            text = getattr(event, name)
            if text is not None and _utf16_len(text) > _LIMITS[name]:
                return f"{name} exceeds {_LIMITS[name]} characters"
        if event.user_id is None and (problem := self._default_user_id_problem()):
            return problem
        if location_problem := _location_problem(event):
            return location_problem
        # The server requires a zone, and silently assuming UTC would mislabel
        # every local time - datetime.now() and datetime.utcnow() are both naive.
        if time is not None and not isinstance(time, (datetime, str)):
            # A date is the likely mistake: it would go out as "2026-12-23",
            # which the server refuses for want of a time and a zone.
            return (
                f"time must be an aware datetime or an ISO 8601 string with an offset, "
                f"not {_type_name(time)}"
            )
        if isinstance(time, datetime) and time.utcoffset() is None:
            return "time has no timezone; use an aware datetime, e.g. datetime.now(timezone.utc)"
        for name, value in (
            ("type", type), ("source", self.source), ("subject", event.subject),
            ("session_id", event.session_id), ("message", event.message), ("time", time),
            ("emoji", event.emoji), ("user_id", self._user_id_for(event)),
            ("user_ip", event.user_ip), ("user_region", event.user_region),
            ("user_city", event.user_city),
        ):
            if isinstance(value, str) and (problem := _lone_surrogate(name, value)):
                return problem
        if data is not None and not isinstance(data, Mapping):
            return "data must be a mapping"
        return None

    def _user_id_for(self, event: _Event) -> str | None:
        """``None`` falls back to the default; empty is how an event says it has no user."""
        return _id_text(self.user_id if event.user_id is None else event.user_id) or None

    def _body(self, event: _Event) -> bytes:
        """The request body, serialised before anything is sent.

        Data the SDK cannot encode, or that the server would refuse as too
        large, then goes through the same failure path as any other invalid
        event instead of surfacing as an exception from inside httpx.
        """
        payload: dict[str, Any] = {"type": event.type, "source": self.source}

        # Absent fields are omitted rather than sent as null, so the payload
        # stays honest about what the caller actually set.
        # Lowercase on the wire: a CloudEvents extension attribute name must be
        # lowercase alphanumeric, and the server discards what it does not
        # recognise rather than erroring.
        time, latitude, longitude = event.time, event.user_latitude, event.user_longitude
        optional = {
            "subject": event.subject,
            "sessionid": event.session_id,
            "message": event.message,
            "time": time.isoformat() if isinstance(time, datetime) else time,
            "emoji": event.emoji,
            "userid": self._user_id_for(event),
            "userip": event.user_ip,
            "usercountry": event.user_country,
            "userregion": event.user_region,
            "usercity": event.user_city,
            "userlat": None if latitude is None else _coordinate(latitude),
            "userlon": None if longitude is None else _coordinate(longitude),
        }
        payload.update({name: value for name, value in optional.items() if value is not None})

        data = event.data
        body = _dumps(payload)
        if data is not None:
            encoded = _dumps(dict(data))
            if problem := _lone_surrogate("data", encoded):
                raise _InvalidEvent(problem)
            size = _js_json_size(encoded)
            if size > MAX_DATA_BYTES:
                raise _InvalidEvent(
                    f"data is {size} bytes as JSON, over the limit of {MAX_DATA_BYTES}"
                )
            # Spliced in rather than serialised twice. `body` always ends in "}".
            body = f'{body[:-1]},"data":{encoded}}}'

        raw = body.encode("utf-8")
        if len(raw) > MAX_BODY_BYTES:
            raise _PayloadTooLarge(
                f"Event is {len(raw)} bytes as JSON; the limit is {MAX_BODY_BYTES}"
            )
        return raw

    def _prepare(self, event: _Event) -> bytes | None:
        """Validate and serialise the event, or fail and return ``None``.

        With ``throw_on_error`` off nothing the caller passed may escape as an
        exception, so anything unexpected - a wrongly typed argument, a value
        with no JSON form - is caught here and reported like a validation error.
        """
        cause: Exception | None = None
        status, code = 400, None
        try:
            event = replace(
                event,
                subject=_id_text(event.subject),
                session_id=_id_text(event.session_id),
                user_id=_id_text(event.user_id),
            )
            error = self._validate_event(event)
            if error is None:
                return self._body(event)
        except _InvalidEvent as exc:
            error, cause, status, code = str(exc), exc, exc.status, exc.code
        except Exception as exc:
            error, cause = f"the event could not be serialised as JSON: {exc}", exc

        failure = LogDuckError(error, status=status, code=code)
        failure.__cause__ = cause
        self._fail(failure, f"validation failed: {error}")
        return None

    def _headers(self, idempotency_key: str) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "X-API-Key": self.api_key,
            "Idempotency-Key": idempotency_key,
            "User-Agent": self._user_agent,
        }

    @property
    def _url(self) -> str:
        return f"{self.base_url}/v1/events"

    @property
    def _max_attempts(self) -> int:
        return 2 if self.retry_enabled else 1

    # -- outcome handling --------------------------------------------------

    def _fail(self, error: LogDuckError, warning: str) -> None:
        """Raise, or log and carry on, depending on ``throw_on_error``.

        Callers return ``None`` after this rather than returning its result:
        it either raises or produces nothing, and pretending otherwise hides
        that from the type checker.
        """
        if self.throw_on_error:
            raise error
        logger.warning("LogDuck %s", warning, exc_info=error)

    def _parse(self, body: str, status: int) -> LogDuckResponse | None:
        try:
            payload = json.loads(body)
        except (ValueError, RecursionError) as exc:
            self._fail(
                LogDuckError(f"Failed to parse response: {exc}", status=status, body=body),
                "event failed: could not parse response",
            )
            return None
        if not isinstance(payload, Mapping):
            self._fail(
                LogDuckError(
                    "Failed to parse response: expected a JSON object", status=status, body=body
                ),
                "event failed: could not parse response",
            )
            return None
        return LogDuckResponse(
            success=bool(payload.get("success", False)),
            event_id=str(payload.get("eventId", "")),
            time=str(payload.get("time", "")),
        )

    def _decide(
        self,
        status: int,
        headers: Mapping[str, str],
        text: str,
        attempt: int,
        remaining: float | None,
    ) -> Decision:
        return decide_response(
            status=status,
            headers=headers,
            body=text,
            attempt=attempt,
            max_attempts=self._max_attempts,
            max_retry_delay=self.max_retry_delay,
            remaining=remaining,
        )

    def _transport_failure(
        self, exc: Exception, attempt: int, remaining: float | None
    ) -> Decision:
        """A request that got no response.

        httpx refuses a header or URL it cannot encode with an error quoting
        the offending value, which could be the API key, so that one is
        reported in fixed words, carries no cause, and is not retried: it
        would be refused identically the second time.
        """
        if isinstance(exc, httpx.LocalProtocolError):
            return Fail(
                LogDuckError("Request could not be encoded (an invalid header or URL)"),
                "event failed: the request could not be encoded (an invalid header or URL)",
            )
        # The budget running out is reported exactly like an attempt timing out.
        timed_out = isinstance(exc, (httpx.TimeoutException, TimeoutError))
        return decide_transport_error(
            reason="Request timed out" if timed_out else str(exc),
            attempt=attempt,
            max_attempts=self._max_attempts,
            remaining=remaining,
        )

    @staticmethod
    def _unexpected(exc: Exception) -> Decision:
        """A failure that is neither a response nor a network error.

        Something the SDK did not anticipate - an API key httpx refuses as a
        header value, a bug in a custom transport. Retrying would most likely
        meet it again, so it fails at once, but like everything else rather
        than escaping.
        """
        error = LogDuckError(f"Request failed: {exc}")
        error.__cause__ = exc
        return Fail(error, f"event failed: {exc}")


def _idempotency_key() -> str:
    """The server requires 16-36 characters of ``[A-Za-z0-9_-]``.

    A UUID is 36 with hyphens, so it fits exactly.
    """
    return str(uuid.uuid4())


class LogDuckClient(_BaseClient):
    """Sends events to LogDuck.

    ::

        logduck = LogDuckClient(api_key="ld_...", source="checkout-api")
        logduck.send("order.placed", subject="order_9127")

    One client per process is enough. Use it as a context manager, or call
    :meth:`close`, to release the underlying connection pool.
    """

    def __init__(
        self,
        api_key: str,
        source: str,
        *,
        user_id: str | None = None,
        throw_on_error: bool = False,
        retry_enabled: bool = True,
        max_retry_delay: float = 10.0,
        timeout: float = 30.0,
        base_url: str = DEFAULT_BASE_URL,
        http_client: httpx.Client | None = None,
    ) -> None:
        super().__init__(
            api_key,
            source,
            user_id=user_id,
            throw_on_error=throw_on_error,
            retry_enabled=retry_enabled,
            max_retry_delay=max_retry_delay,
            timeout=timeout,
            base_url=base_url,
        )
        self._owns_client = http_client is None
        self._http = http_client or httpx.Client(timeout=self.timeout)

    def send(
        self,
        type: str,  # shadows the builtin, but it is the wire field name and reads well as a kwarg
        *,
        subject: str | None = None,
        session_id: str | None = None,
        message: str | None = None,
        time: datetime | str | None = None,
        data: Mapping[str, Any] | None = None,
        emoji: str | None = None,
        user_id: str | None = None,
        user_ip: str | None = None,
        user_country: str | None = None,
        user_region: str | None = None,
        user_city: str | None = None,
        user_latitude: float | Decimal | None = None,
        user_longitude: float | Decimal | None = None,
    ) -> LogDuckResponse | None:
        """Send one event.

        Returns the created event, or ``None`` when the send failed and
        ``throw_on_error`` is off (the default).

        ``user_id`` is who acted, ``subject`` what it happened to. ``user_ip``
        or the fields after it say where that person is, for a server that
        sends events on their behalf; see the README.

        Never blocks longer than ``timeout + max_retry_delay`` (40 s by
        default): ``timeout`` limits each attempt as a whole, and a retry that
        would not end inside that total is not attempted.
        """
        body = self._prepare(
            _Event(
                type, subject, session_id, message, time, data, emoji, user_id, user_ip,
                user_country, user_region, user_city, user_latitude, user_longitude,
            )
        )
        if body is None:
            return None

        # One key for the whole call, reused across retries: that is what makes
        # a retry safe, since the server deduplicates on it.
        key = _idempotency_key()
        budget = _Budget(self.timeout, self.max_retry_delay)

        for attempt in range(1, self._max_attempts + 1):
            try:
                status, headers, text = self._attempt(body, key, budget.next_attempt())
            except httpx.HTTPError as exc:
                decision = self._transport_failure(exc, attempt, budget.remaining())
            except Exception as exc:
                decision = self._unexpected(exc)
            else:
                decision = self._decide(status, headers, text, attempt, budget.remaining())
                if isinstance(decision, Succeed):
                    return self._parse(text, status)

            if isinstance(decision, Retry):
                logger.warning("LogDuck %s", decision.reason)
                _time.sleep(decision.delay)
                continue

            assert isinstance(decision, Fail)
            self._fail(decision.error, decision.warning)
            return None

        return None  # pragma: no cover - the loop always returns

    def _attempt(
        self, body: bytes, key: str, limit: float | None
    ) -> tuple[int, httpx.Headers, str]:
        """One request, bounded as a whole - connect, headers and body - by ``limit``."""
        request = self._http.build_request(
            "POST", self._url, content=body, headers=self._headers(key), timeout=limit
        )
        deadline = None if limit is None else _time.monotonic() + limit
        if deadline is not None:
            request.extensions["timeout"] = _RemainingTimeouts(deadline)

        response = self._http.send(request, stream=True, follow_redirects=False)
        try:
            content = bytearray()
            for chunk in response.iter_bytes():
                content += chunk
                if deadline is not None and _time.monotonic() > deadline:
                    raise httpx.ReadTimeout("Request timed out", request=request)
        finally:
            response.close()

        return response.status_code, response.headers, content.decode("utf-8", errors="replace")

    def close(self) -> None:
        """Close the connection pool, unless it was passed in."""
        if self._owns_client:
            self._http.close()

    def __enter__(self) -> LogDuckClient:
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()


class AsyncLogDuckClient(_BaseClient):
    """The async counterpart of :class:`LogDuckClient`.

    ::

        async with AsyncLogDuckClient(api_key="ld_...", source="api") as logduck:
            await logduck.send("order.placed")

    Exists so an async web handler never has to make a blocking HTTP call just
    to record that something happened.

    One client can serve several event loops in turn - ``asyncio.run`` per
    job, ``async_to_sync``, a test per loop. httpx ties a connection pool to
    the loop that opened it, so the client opens a fresh pool whenever it is
    used from a different loop. A ``http_client`` you pass in is used as it
    is, on whatever loop it belongs to.
    """

    def __init__(
        self,
        api_key: str,
        source: str,
        *,
        user_id: str | None = None,
        throw_on_error: bool = False,
        retry_enabled: bool = True,
        max_retry_delay: float = 10.0,
        timeout: float = 30.0,
        base_url: str = DEFAULT_BASE_URL,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        super().__init__(
            api_key,
            source,
            user_id=user_id,
            throw_on_error=throw_on_error,
            retry_enabled=retry_enabled,
            max_retry_delay=max_retry_delay,
            timeout=timeout,
            base_url=base_url,
        )
        self._given = http_client
        self._pool: tuple[asyncio.AbstractEventLoop, httpx.AsyncClient] | None = None
        self._closed = False

    def _http(self) -> httpx.AsyncClient:
        """The httpx client for the running loop, opened on first use there.

        The previous loop's pool is dropped rather than closed: closing it
        needs that loop, which is typically already gone.
        """
        if self._given is not None:
            return self._given
        if self._closed:
            raise RuntimeError("Cannot send a request, as the client has been closed.")
        loop = asyncio.get_running_loop()
        pool = self._pool
        if pool is None or pool[0] is not loop:
            # No cap on connections. httpx's own pool of 100 loses a slot for a
            # request cancelled while it waits for one, so a burst that timed
            # out would leave the client unable to send at all.
            limits = httpx.Limits(max_connections=None, max_keepalive_connections=20)
            pool = (loop, httpx.AsyncClient(timeout=self.timeout, limits=limits))
            self._pool = pool
        return pool[1]

    async def send(
        self,
        type: str,  # shadows the builtin, but it is the wire field name and reads well as a kwarg
        *,
        subject: str | None = None,
        session_id: str | None = None,
        message: str | None = None,
        time: datetime | str | None = None,
        data: Mapping[str, Any] | None = None,
        emoji: str | None = None,
        user_id: str | None = None,
        user_ip: str | None = None,
        user_country: str | None = None,
        user_region: str | None = None,
        user_city: str | None = None,
        user_latitude: float | Decimal | None = None,
        user_longitude: float | Decimal | None = None,
    ) -> LogDuckResponse | None:
        """Send one event. See :meth:`LogDuckClient.send`.

        Cancelling the task cancels the send: :class:`asyncio.CancelledError`
        propagates whatever ``throw_on_error`` says, because it is the caller's
        decision rather than a failure.
        """
        body = self._prepare(
            _Event(
                type, subject, session_id, message, time, data, emoji, user_id, user_ip,
                user_country, user_region, user_city, user_latitude, user_longitude,
            )
        )
        if body is None:
            return None

        key = _idempotency_key()
        budget = _Budget(self.timeout, self.max_retry_delay)

        for attempt in range(1, self._max_attempts + 1):
            # CancelledError is a BaseException, so neither handler below
            # catches it and a cancelled send stays cancelled. The TimeoutError
            # is asyncio.timeout()'s own, raised only when the limit expires.
            limit = budget.next_attempt()
            try:
                async with asyncio.timeout(limit):
                    # The key must not follow a redirect, whatever the client passed in does.
                    response = await self._http().post(
                        self._url,
                        content=body,
                        headers=self._headers(key),
                        timeout=limit,
                        follow_redirects=False,
                    )
            except (httpx.HTTPError, TimeoutError) as exc:
                decision = self._transport_failure(exc, attempt, budget.remaining())
            except Exception as exc:
                decision = self._unexpected(exc)
            else:
                decision = self._decide(
                    response.status_code, response.headers, response.text, attempt,
                    budget.remaining(),
                )
                if isinstance(decision, Succeed):
                    return self._parse(response.text, response.status_code)

            if isinstance(decision, Retry):
                logger.warning("LogDuck %s", decision.reason)
                await asyncio.sleep(decision.delay)
                continue

            assert isinstance(decision, Fail)
            self._fail(decision.error, decision.warning)
            return None

        return None  # pragma: no cover - the loop always returns

    async def aclose(self) -> None:
        """Close the connection pool, unless it was passed in."""
        if self._given is not None:
            return
        self._closed = True
        pool, self._pool = self._pool, None
        # A pool opened on another loop cannot be closed from this one.
        if pool is not None and pool[0] is asyncio.get_running_loop():
            await pool[1].aclose()

    async def __aenter__(self) -> AsyncLogDuckClient:
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        await self.aclose()
