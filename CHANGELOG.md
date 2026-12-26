# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project
follows [Semantic Versioning](https://semver.org/).

## [0.1.0] - 2026-12-23

The first beta. Until 1.1.0, a new minor version may contain breaking changes; this file lists them. The higher-numbered releases below came before it. They were pre-launch and are being retired from the registry, and their numbers can't be reused. 1.0.0 still sends the old `sessionId` wire name.

### Changed

- An event type the server would refuse, such as `order-placed`, is refused before it is sent.
- Requires Python 3.11 or newer; tested on 3.11 to 3.15. 3.9 and 3.10 are end of life.
- `timeout` limits each attempt as a whole, not each network read, and a send
  never blocks longer than `timeout + max_retry_delay` (40 s by default). A
  retry that would not end inside that total is not attempted.
- `base_url` must be an absolute `https` URL; plain `http` is accepted only for
  `localhost`, `127.0.0.1` and `::1`.
- A 4xx error now carries the server's own message. The defaults for 401 and 403
  were wrong: a 403 means the project or environment is archived, or the key
  does not allow this origin.

### Added

- `user_id` on an event: the end user who acted, with the client's `user_id` as the default for events that set none.
- Where the end user is: `user_ip`, `user_country`, `user_region`, `user_city`, `user_latitude` and `user_longitude`.
- `LogDuckError.code`: the server's error code, e.g. `EVENT_CAP_EXCEEDED`.
- `data` may hold `datetime`, `date`, `Decimal`, `UUID`, `Enum` and sets.
- The constructors list every option, so IDEs, type checkers and `help()` see them.

### Fixed

- `send` raised `TypeError` with `throw_on_error=False` when `data` held a
  `datetime`, `Decimal` or `UUID`. Nothing the caller passes now escapes `send`
  by default.
- The monthly event cap (`EVENT_CAP_EXCEEDED`) was treated as a rate limit and
  given a 60-second `retry_after`. It is never retried, and `retry_after` is the
  time until the cycle resets, or `None`.
- A `datetime` without a timezone, in `time` or in `data`, is refused before
  sending; the server rejected it with a 400.
- `data` over 56 KiB as JSON is refused before sending, as the server would,
  and measured as the server measures it: a large float such as `1e16` is
  written out in full by JavaScript.
- A whole request body over 64 KiB is refused before sending, with status 413
  and code `PAYLOAD_TOO_LARGE`.
- An API key read with a trailing newline is trimmed. A key holding a control
  character is a configuration error, and it is never written to a log or an
  error message; httpx's error quoted it in three log lines per event.
- An invalid `base_url` is a configuration error: `validate_configuration()`
  reports it and a send fails at once instead of being retried.
- A redirect is not retried, and the error names where it pointed.
- One `AsyncLogDuckClient` works across event loops (`asyncio.run` per job,
  `async_to_sync`); every send after the first loop used to fail.
- A lone surrogate in any field, or a `date` passed as `time`, is refused with
  a clear message.
- Lengths are counted in UTF-16 code units, as the server counts them.
- A success response whose body is not a JSON object is a failure, not an
  `AttributeError`.

## 2.0.0 - 2026-08-04

### Changed

- **Breaking:** `session_id` is sent as `sessionid`, the server's CloudEvents
  name; the server discards the old `sessionId`. The keyword argument is unchanged.

### Added

- `message`, the push notification body.

## 1.0.0 - 2026-08-02

- First release: sync and async clients, idempotency keys reused across one
  retry, and `Retry-After` handling for 429.

[0.1.0]: https://github.com/Log-Duck/logduck-python/releases/tag/v0.1.0
