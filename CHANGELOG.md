# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project
follows [Semantic Versioning](https://semver.org/).

## [1.1.0] - Unreleased

1.1.0 starts the version line LogDuck launches with. The earlier 2.x and 3.x releases were pre-launch and are being retired from the registry; their history is kept below.

### Changed

- Requires Python 3.11 or newer; tested on 3.11 to 3.15. 3.9 and 3.10 are end of life.
- A 4xx error now carries the server's own message. The defaults for 401 and 403
  were wrong: a 403 means the project or environment is archived, or the key
  does not allow this origin.

### Added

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
- `data` over 56 KiB as JSON is refused before sending, as the server would.
- Lengths are counted in UTF-16 code units, as the server counts them.
- A success response whose body is not a JSON object is a failure, not an
  `AttributeError`.

## [2.0.0] - 2026-08-04

### Changed

- **Breaking:** `session_id` is sent as `sessionid`, the server's CloudEvents
  name; the server discards the old `sessionId`. The keyword argument is unchanged.

### Added

- `message`, the push notification body.

## [1.0.0] - 2026-08-02

- First release: sync and async clients, idempotency keys reused across one
  retry, and `Retry-After` handling for 429.

[Unreleased]: https://github.com/Log-Duck/logduck-python/compare/v2.0.0...HEAD
[2.0.0]: https://github.com/Log-Duck/logduck-python/compare/v1.0.0...v2.0.0
[1.0.0]: https://github.com/Log-Duck/logduck-python/releases/tag/v1.0.0
