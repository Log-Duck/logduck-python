# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project
follows [Semantic Versioning](https://semver.org/).

## [0.1.0] - 2026-12-23

The first beta. Until 1.1.0, a new minor version may contain breaking changes; this file lists them. Higher-numbered releases were pre-launch builds and are withdrawn; nothing in this version is kept for them.

### Added

- `LogDuckClient` and `AsyncLogDuckClient`: send an event to LogDuck. One retry on a 5xx, a network failure or a short rate limit, under one `Idempotency-Key`.
- Errors are logged and `send` returns `None`, or `LogDuckError` is raised with `throw_on_error`. It carries the server's status, `code` and message, and `retry_after` on a 429.
- `user_id` on an event, with a default on the client, and where the user is: `user_ip`, or `user_country`, `user_region` and `user_city`, or `user_latitude` and `user_longitude`.
- `data` may hold `datetime`, `date`, `Decimal`, `UUID`, `Enum` and sets.
- Checks the event against the server's rules before sending it: field lengths, the type's characters, 56 KiB of `data` and 64 KiB in all.
- A send never blocks longer than `timeout + max_retry_delay`, retry included (40 seconds by default).
- The API key is sent over https only (http for localhost), never to a redirect's target, and never written to a log.
- Python 3.11 to 3.15.

[0.1.0]: https://github.com/Log-Duck/logduck-python/releases/tag/v0.1.0
