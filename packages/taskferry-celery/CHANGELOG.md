# Changelog — taskferry-celery

Follows [Semantic Versioning](https://semver.org/); versions independently of the
rest of the family.

## Unreleased

### Added

- Translate portable task execution timeouts into Celery's hard per-message
  `time_limit`, rounding up fractional seconds and rejecting conflicting
  provider-specific overrides.

### Changed

- Apply per-message retry jitter and attempt limits in the Celery dispatcher;
  reject automatic retry options that would introduce a second retry owner.

## [0.2.1] — 2026-11-27

### Added

- Propagate Celery's current retry number and worker hostname into execution
  context for adapters such as `taskferry-django`.
- Align `taskferry_celery.__version__` with the distribution version `0.2.1`.

## [0.2.0] — 2026-11-26

### Changed

- Advertise `RESULT` only when the configured Celery app has a result backend,
  and read successful values and failures from that backend.

### Added

- A `redis` extra for deployments that choose Redis as Celery broker or result
  backend. Celery and Redis remain optional dependencies.
- A `rabbitmq` convenience extra; RabbitMQ uses Celery's built-in AMQP transport
  and does not add a separate provider dependency.

## [0.1.0]

### Added

- `CeleryTaskBackend` — sends Taskferry tasks to a Celery app via `send_task`,
  translating `TaskSpec` (queue, priority, delay) out and Celery task state back.
- Honest capabilities: submit, state, cancel, delay, priority, retry.
  `result` and `deduplication` are deliberately not advertised.
- Engine-owned retries via the dispatcher's `self.retry`.
- `register_dispatcher` + `execute_message` worker side, with an optional
  `FunctionRegistry` import allowlist.
- Pure `map_state` status mapping and the shared JSON envelope.
- `taskferry.backends` entry point (`celery`). Contract-tested with a fake app;
  neither Celery nor a broker is required to run the tests.
