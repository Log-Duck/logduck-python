# LogDuck Python SDK

Official Python SDK for [LogDuck](https://logduck.com) — send events from your
app and get notified about the ones that matter.

Python 3.11+ (tested on CPython 3.11–3.15). Sync and async clients, both built on `httpx`.

> **Beta.** The API may still change: until 1.1.0, a new minor version may contain
> breaking changes. The [changelog](https://github.com/Log-Duck/logduck-python/blob/main/CHANGELOG.md) lists them.

```bash
pip install logduck
```

## Quick start

Two settings are required: your API key, and a `source` naming the app sending
the event.

```python
import os
from logduck import LogDuckClient

logduck = LogDuckClient(api_key=os.environ["LOGDUCK_API_KEY"], source="checkout-api")

logduck.send("order.placed")
```

That is the whole minimal setup. Create an API key in your project settings —
see [Authentication](https://logduck.com/docs#authentication).

Async, so a web handler never blocks just to record that something happened:

```python
import os
from logduck import AsyncLogDuckClient

async with AsyncLogDuckClient(
    api_key=os.environ["LOGDUCK_API_KEY"], source="checkout-api"
) as logduck:
    await logduck.send("order.placed")
```

## Every option

Only `api_key` and `source` are required. The values below are the defaults you
get by omitting each one.

```python
import os
from datetime import datetime, timezone

from logduck import LogDuckClient

logduck = LogDuckClient(
    api_key=os.environ["LOGDUCK_API_KEY"],  # required — your key, starts with `ld_`
    source="checkout-api",                  # required — which app sent this, max 200 chars
    user_id=None,                           # optional — user ID for events without one, see The end user
    throw_on_error=False,                   # optional, default False — True raises instead of returning None
    retry_enabled=True,                     # optional, default True  — retry once on 5xx, network errors and 429
    max_retry_delay=10.0,                   # optional, default 10.0  — the longest wait for a retry, seconds
    timeout=30.0,                           # optional, default 30.0  — the limit on one attempt as a whole, seconds
    base_url="https://api.logduck.com",     # optional — override only for a self-hosted deployment; https, or http for localhost
    # http_client=httpx.Client(),           # optional — bring your own; it is not closed for you
)

logduck.send(
    "order.placed",                                 # required — max 100 chars, naming rule below
    subject="order_9127",                           # optional — what it happened to, max 500 chars
    session_id="sess_8f21c",                        # optional — groups related events, max 256 chars
    message="Order placed on the Pro plan",         # optional — the push notification body, max 500 chars
    time=datetime.now(timezone.utc),                # optional — must carry a timezone; defaults to when the server received it
    data={"total": 4999, "currency": "NOK"},        # optional — a mapping, max 56 KiB as compact JSON
    emoji="🛒",                                      # optional — shown next to the event, max 32 chars
    user_id="user_42",                              # optional — who did it, max 128 chars; more under The end user
)
```

Length limits count UTF-16 code units, as the server does, so most emoji count
as two.

**`data`** may also hold `datetime` and `date` (sent as ISO 8601), `Decimal`
(as a number), `UUID` (as a string), `Enum` (as its value) and sets (as lists).
A `datetime` without a timezone is refused, in `data` and in `time` alike: the
server cannot place it. A `time` given as a string must include its offset.
An event whose `data` holds anything else, `NaN` or an infinity is refused before
it is sent. Send an integer above 2^53 as a string: the server reads JSON numbers
as doubles and would round it.

The server answers 400 to an empty field name in `data`, one that starts and ends
with two underscores, more than 20 levels, and field names of over 1,300 bytes
together.

`subject`, `session_id` and `user_id` may also be an `int` or a `UUID`, which is
sent as text.

The API key is trimmed of surrounding whitespace. A key that is empty or holds
anything but printable ASCII, or a `base_url` that is not an absolute `https` URL (plain
`http` is accepted only for `localhost`, `127.0.0.1` and `::1`), is a
configuration error: `validate_configuration()` returns `False`, and every send
fails at once without a request. The key never appears in a log line or an error.

One client per process is enough, the async one included: it works across event
loops, so a module-level `AsyncLogDuckClient` is fine under `asyncio.run` per
job, Django's `async_to_sync` or Celery. httpx ties a connection pool to the loop
that opened it, so the client opens a fresh pool when it is used from a new loop.
A `http_client` you pass in is used as it is, and belongs to its own loop. Both
clients support the context-manager
protocol, which releases the connection pool; call `close()` / `aclose()` if you
would rather manage it yourself.

**`message` is what a push notification shows.** Without it the body falls back
to listing the first few `data` keys, which reads like `total: 4999, currency:
NOK` rather than "Order placed on the Pro plan".

**Wire names.** The event is a CloudEvents 1.0 document, and a CloudEvents
extension attribute name must be lowercase alphanumeric — so `session_id` goes
out as `sessionid`. The SDK maps it for you; you only need this when comparing
against the raw HTTP API.

**Naming `type`:** letters, digits, `_` and `.`, starting with a letter. So
`order.placed` and `user.signup_completed` are fine; `order-placed` is refused
before it is sent. The server lowercases the type. Dots are the conventional
separator.

## The end user

An event can say who acted and where they are:

```python
logduck.send(
    "order.placed",
    subject="order_9127",     # what it happened to
    user_id="user_42",        # who did it
    user_ip="203.0.113.7",    # where they are; only from a server
)
```

**`user_id`** is your own id for the person. Use an opaque id, not an email address. In an app with one signed-in user, set the default instead, with the `user_id` option or `logduck.user_id = "user_42"` at sign-in and `logduck.user_id = None` at sign-out. It applies to every event that sets none of its own; an empty `user_id` on an event sends no user id. Leave the default unset on a server that handles several users.

**Where the user is.** An event from your server is otherwise placed where the server is. Send one of these:

- `user_ip`: the user's address, for example the first address in `X-Forwarded-For`, without a port. LogDuck looks up the location and does not store the address. It is personal data, so your privacy notice should say that you send it. Leave it out in an app on the user's own device, where LogDuck already sees the address.
- `user_country` (two-letter code), with `user_region` and `user_city` by name. Add the region when the city's name is not unique in its country.
- `user_latitude` and `user_longitude`, together. They are rounded to 2 decimals, about 1 km, before they are sent.

If you set any of the last two, `user_ip` is ignored.

## Errors

By default `send` **never raises** — not for a failed request, and not for an
event it cannot send, such as data it cannot encode. It returns `None` and logs
a warning to the `logduck` logger — a logging SDK that raises can take down the
code it was only meant to observe. Cancelling an async `send` still raises
`CancelledError`.

```python
result = logduck.send("order.placed")

if result is None:
    # The event did not reach LogDuck. A warning has already been logged.
    ...
```

Pass `throw_on_error=True` to get a `LogDuckError` instead. Note that `try` /
`except` only catches anything when that option is on — with the default, the
`except` below would never run:

```python
import os
import time

from logduck import LogDuckClient, LogDuckError

logduck = LogDuckClient(
    api_key=os.environ["LOGDUCK_API_KEY"],
    source="checkout-api",
    throw_on_error=True,  # required, or the except below never fires
)

# Your own queue — the SDK does not provide one.
retry_queue: list[tuple[dict, float]] = []

event = {"type": "order.placed", "subject": "order_9127"}

try:
    logduck.send(**event)
except LogDuckError as error:
    if error.code == "EVENT_CAP_EXCEEDED":
        # The project's monthly cap: nothing is accepted until the cycle resets.
        ...
    elif error.retry_after is not None:
        # Rate limited for longer than the client will wait — queue it rather than lose it.
        retry_queue.append((event, time.time() + error.retry_after))
```

`LogDuckError` carries `message`, `status`, `code` (the server's error code),
`body` and `retry_after`. Its message is the server's own when the response has
one, except on a 429, where it also says how long to wait.

| Status | `code` | Meaning |
|---|---|---|
| 400 | `VALIDATION_ERROR` | The event was refused, e.g. a `type` that breaks the naming rule. Also raised client-side, without a request and with `code` `None`, for an event the server would refuse |
| 401 | `AUTHENTICATION_ERROR` | API key missing, invalid, expired or revoked |
| 403 | `AUTHORIZATION_ERROR` | The project or environment is archived, or the key does not allow this origin |
| 413 | `PAYLOAD_TOO_LARGE` | The request body is over 64 KiB. Also raised client-side, without a request |
| 429 | `RATE_LIMIT_ERROR` | Too many events this minute; see below |
| 429 | `EVENT_CAP_EXCEEDED` | The project's monthly event cap is reached. Never retried; `retry_after` is the time until the cycle resets, or `None` when unknown |
| — | `None` | No response: network failure or timeout (`status` is `None`) |

## Retries and rate limits

### The SDK sets `Idempotency-Key` for you

Every call generates an `Idempotency-Key` header, and reuses the **same** key on
the retry. The server deduplicates on it, so an event that timed out and got
retried is recorded once rather than twice.

You never set this header yourself. It is the main thing the SDK does for you
that raw HTTP does not — the endpoint *requires* the header (16–36 characters of
`[A-Za-z0-9_-]`) and rejects requests without one.

### What gets retried

| Response | Behaviour |
|---|---|
| 5xx, network failure, timeout | retried once after 1 second |
| 429 rate limit | retried once after the server's `Retry-After`, but only if that fits inside `max_retry_delay` |
| 429 `EVENT_CAP_EXCEEDED` | never retried — nothing clears it before the billing cycle resets |
| Any other 4xx, or a redirect | never retried — it will fail identically the second time |

The server rate-limits each API key in fixed one-minute windows, so `Retry-After`
can be as much as 60 seconds. Blocking your caller that long is rarely
acceptable, so beyond `max_retry_delay` the client gives up immediately and puts
the remaining wait on `error.retry_after`, letting you queue the event instead of
losing it.

### How long a send can take

A send never blocks longer than `timeout + max_retry_delay` — 40 seconds by
default. `timeout` limits each attempt as a whole (connecting, sending, and
reading the entire response), not each network read. The total is measured from
the start of `send`; a retry whose wait would not end inside it is not attempted,
and running out is reported as a timeout, exactly like an attempt that timed out. One exception, in the synchronous
client: a server that sends its response headers a few bytes at a time can keep
an attempt going past the limit.

## What the server adds

Every event comes back with more on it than you sent. LogDuck resolves the
request itself and stores the result as flat fields you cannot set — an event
can never claim an origin that is not its own:

| Field | |
|---|---|
| `sourcetype` | `server` or `client`, from the API key, when the key says |
| `requestip`, `requestagent` | The address and User-Agent the request came from — server keys only |
| `requestdevice`, `requestbrowser`, `requestuaversion` | Client keys only, in place of the two above: the User-Agent classified into a device class and browser family, and the classifier's version |
| `requestcountry`, `requestcontinent` | ISO 3166-1 alpha-2, and one of `AF`/`AN`/`AS`/`EU`/`NA`/`OC`/`SA` |
| `requestregion` | First-level subdivision — state, province or region — by name |
| `requestcity`, `requestcityid` | City name, and its GeoNames id, which tells Portland, Oregon from Portland, Maine |
| `requestlat`, `requestlon` | The city's approximate centre, as decimal-degree strings |
| `requesttimezone` | IANA name, e.g. `Europe/Brussels` |

A country resolves for nearly every routable address; a city for rather fewer.
Region and city are independent, so an address can resolve to one without the
other — do not guard one on the other. The last four are present **only**
alongside a city, and absent rather than guessed: the database answers them for
a country-only lookup too, from the country's centroid, which for anywhere
larger than a small country is wrong for most of the people in it.

These locate a city, not a device — the underlying accuracy radius is typically
5–200 km. If you need finer, resolve it yourself and put it in the event's data.

## Using the API without the SDK

The SDK is a convenience, not a requirement — `POST /v1/events` is a plain JSON
endpoint over HTTPS, usable from any language or from `curl`:

```bash
curl -X POST https://api.logduck.com/v1/events \
  -H "X-API-Key: ld_your_key_here" \
  -H "Idempotency-Key: $(uuidgen)" \
  -H "Content-Type: application/json" \
  -d '{"type":"order.placed","source":"checkout-api","subject":"order_9127"}'
```

Full request and response reference:
**[logduck.com/docs#api-reference](https://logduck.com/docs#api-reference)**.

Going direct means you take on what the SDK handles: generating a valid
`Idempotency-Key` per event and reusing it across retries, honouring
`Retry-After` on a 429, and deciding which failures are worth retrying.

## Logging

Warnings go to the standard `logduck` logger. To quieten them:

```python
import logging

logging.getLogger("logduck").setLevel(logging.ERROR)
```

## Development

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest
mypy
ruff check .
```

Releases are published by CI to PyPI via trusted publishing — no API token is
stored anywhere. Bump `__version__` in `src/logduck/__init__.py`, commit, then
tag: `git tag vX.Y.Z && git push origin vX.Y.Z`. The workflow refuses the release
if the tag and `__version__` disagree.

## License

MIT
