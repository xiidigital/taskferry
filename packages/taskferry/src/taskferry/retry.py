"""Retry intent — and, more importantly, who owns it.

Retries stack badly. If the application retries, and Taskferry retries, and the
engine retries, and the platform retries, five attempts become several hundred:

```mermaid
flowchart TD
    APP["Application"]
    TP["Taskferry"]
    ENGINE["Engine"]
    INFRA["Infrastructure"]

    APP -. "retry?" .-> TP
    TP -. "retry?" .-> ENGINE
    ENGINE -. "retry?" .-> INFRA
```

Taskferry's rule: **Taskferry never retries.** A :class:`RetryPolicy` is a portable
*declaration of intent* that a backend translates into its engine's native retry
configuration. :class:`RetryOwner` records who is actually going to act on it, so
the answer is written down rather than assumed.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import StrEnum


class Backoff(StrEnum):
    """How the delay between attempts grows."""

    NONE = "none"
    """Retry immediately."""

    FIXED = "fixed"
    """Always wait ``initial_delay``."""

    LINEAR = "linear"
    """Wait ``initial_delay * attempt``."""

    EXPONENTIAL = "exponential"
    """Wait ``initial_delay * 2 ** (attempt - 1)``."""


class RetryOwner(StrEnum):
    """Which layer performs the retry. Exactly one layer should."""

    BACKEND = "backend"
    """The engine retries natively (Procrastinate, Cloud Tasks, Cloud Run,
    Kubernetes). Taskferry translates the policy and then stays out of the way.
    This is the default and the recommended value."""

    APPLICATION = "application"
    """The caller retries. Taskferry passes ``max_attempts=1`` to the engine so
    the engine does not retry as well."""

    NONE = "none"
    """Nobody retries. A failure is final."""


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """Portable retry intent.

    Attributes:
        max_attempts: Total attempts including the first. ``1`` disables retries.
        backoff: Growth strategy for the delay between attempts.
        initial_delay: Seconds before the second attempt.
        max_delay: Ceiling for a computed delay, or ``None`` for no ceiling.
        jitter: Ask the engine to randomise the delay. Engines that cannot do
            this ignore the flag — it is a hint, not a capability requirement.
        retry_on: Exception type names (``"ConnectionError"``,
            ``"myapp.errors.Transient"``) that *should* be retried. Empty means
            "retry anything".
        no_retry_on: Exception type names that must never be retried. Takes
            precedence over :attr:`retry_on`.
        owner: Who performs the retry. See :class:`RetryOwner`.

    ``retry_on``/``no_retry_on`` are advisory: a backend that cannot filter by
    exception type advertises no such capability and ignores them. The contract
    suite asserts the backend says so rather than pretending.
    """

    max_attempts: int = 1
    backoff: Backoff = Backoff.EXPONENTIAL
    initial_delay: float = 1.0
    max_delay: float | None = 300.0
    jitter: bool = True
    retry_on: tuple[str, ...] = ()
    no_retry_on: tuple[str, ...] = ()
    owner: RetryOwner = RetryOwner.BACKEND

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        if self.initial_delay < 0:
            raise ValueError("initial_delay must be >= 0")
        if self.max_delay is not None and self.max_delay < 0:
            raise ValueError("max_delay must be >= 0 when set")

    @property
    def enabled(self) -> bool:
        """Whether this policy asks for any retry at all."""
        return self.max_attempts > 1 and self.owner is not RetryOwner.NONE

    @property
    def engine_attempts(self) -> int:
        """Attempts to configure on the engine.

        ``1`` unless the engine owns the retry — this is what stops two layers
        from multiplying their attempt counts.
        """
        return self.max_attempts if self.owner is RetryOwner.BACKEND else 1

    def delay_for(self, attempt: int) -> float:
        """Delay in seconds before ``attempt`` (1-based; ``delay_for(1)`` is 0).

        Pure and deterministic — :attr:`jitter` is applied by the engine, not
        here, so this stays testable.
        """
        if attempt <= 1:
            return 0.0
        match self.backoff:
            case Backoff.NONE:
                delay = 0.0
            case Backoff.FIXED:
                delay = self.initial_delay
            case Backoff.LINEAR:
                delay = self.initial_delay * (attempt - 1)
            case Backoff.EXPONENTIAL:
                delay = self.initial_delay * (2 ** (attempt - 2))
        if self.max_delay is not None:
            delay = min(delay, self.max_delay)
        return delay

    def should_retry(self, exc: BaseException, attempt: int) -> bool:
        """Whether ``exc`` on ``attempt`` warrants another try.

        Only backends that execute in-process (inline, local) can call this;
        remote engines apply their own equivalent from the translated policy.
        """
        if attempt >= self.max_attempts or self.owner is not RetryOwner.BACKEND:
            return False
        return self.accepts_exception(exc)

    def accepts_exception(self, exc: BaseException) -> bool:
        """Whether the exception passes this policy's type filters.

        This deliberately does not inspect the attempt count or owner. It is
        useful to push providers that must acknowledge a filtered exception to
        stop their queue from retrying it, while still allowing exhausted
        attempts to remain visible as failed deliveries.
        """
        names = _type_names(exc)
        if self.no_retry_on and names & set(self.no_retry_on):
            return False
        if self.retry_on:
            return bool(names & set(self.retry_on))
        return True

    def filtered_out(self, exc: BaseException, attempt: int) -> bool:
        """Whether a provider must stop delivery because a type filter vetoed it.

        This is distinct from an exhausted attempt: a push handler can acknowledge
        a filtered exception to prevent the queue from retrying, while leaving an
        exhausted final delivery as a provider-visible failure.
        """
        return (
            self.owner is RetryOwner.BACKEND
            and attempt < self.engine_attempts
            and not self.accepts_exception(exc)
        )


def _type_names(exc: BaseException) -> set[str]:
    """Every name ``exc`` can be matched by: bare and fully qualified, per MRO."""
    names: set[str] = set()
    for klass in type(exc).__mro__:
        if klass is object:
            break
        names.add(klass.__name__)
        names.add(f"{klass.__module__}.{klass.__qualname__}")
    return names


NO_RETRY = RetryPolicy(max_attempts=1, owner=RetryOwner.NONE)
"""Shared instance for "this must not be retried"."""


@dataclass(frozen=True, slots=True)
class TimeoutPolicy:
    """Portable wall-clock timeout intent.

    Attributes:
        seconds: Wall-clock budget, or ``None`` for no limit.
        cancel_on_timeout: Ask the engine to cancel the execution when the
            budget is exhausted rather than letting it run on.

    A backend that cannot enforce timeouts does not advertise
    :attr:`~taskferry.capabilities.Capability.TIMEOUT`, and a spec carrying one is
    rejected — an unenforced timeout is worse than no timeout. A policy that asks
    work to continue after the deadline also requires the separate
    ``TIMEOUT_CONTINUATION`` capability.
    """

    seconds: float | None = None
    cancel_on_timeout: bool = True

    def __post_init__(self) -> None:
        if self.seconds is None:
            return
        try:
            valid = (
                not isinstance(self.seconds, bool)
                and isinstance(self.seconds, (int, float))
                and math.isfinite(float(self.seconds))
                and self.seconds > 0
            )
        except (OverflowError, TypeError, ValueError):
            valid = False
        if not valid:
            raise ValueError("timeout seconds must be finite and positive when set")

    @property
    def enabled(self) -> bool:
        return self.seconds is not None


@dataclass(frozen=True, slots=True)
class RateLimitPolicy:
    """Portable paced-dispatch policy for Django task submissions.

    ``max_starts`` initial dispatches are scheduled evenly across
    ``per_seconds``. This is deliberately a paced limit with no burst allowance;
    adapters must not turn it into provider-local limits whose aggregate changes
    with worker count. Automatic provider retries remain governed by
    :class:`RetryPolicy`. ``key`` lets several tasks share one quota. If omitted,
    an integration uses the task's stable name as the key.
    """

    max_starts: int
    per_seconds: float
    key: str | None = None

    def __post_init__(self) -> None:
        if isinstance(self.max_starts, bool) or not isinstance(self.max_starts, int):
            raise ValueError("rate limit max_starts must be an integer")
        if self.max_starts < 1:
            raise ValueError("rate limit max_starts must be >= 1")
        try:
            valid_period = (
                not isinstance(self.per_seconds, bool)
                and isinstance(self.per_seconds, (int, float))
                and math.isfinite(float(self.per_seconds))
                and self.per_seconds > 0
            )
        except (OverflowError, TypeError, ValueError):
            valid_period = False
        if not valid_period:
            raise ValueError("rate limit per_seconds must be positive")
        try:
            interval = self.per_seconds / self.max_starts
            valid_interval = math.isfinite(interval) and interval > 0
        except (OverflowError, TypeError, ValueError):
            valid_interval = False
        if not valid_interval:
            raise ValueError("rate limit interval must be finite and positive")
        if self.key is not None and (
            not isinstance(self.key, str) or not self.key.strip() or len(self.key) > 255
        ):
            raise ValueError("rate limit key must contain 1 to 255 non-whitespace characters")

    @property
    def interval_seconds(self) -> float:
        """Minimum interval between scheduled initial dispatches."""
        return self.per_seconds / self.max_starts


NO_TIMEOUT = TimeoutPolicy()
"""Shared instance for "no wall-clock limit"."""


__all__ = [
    "NO_RETRY",
    "NO_TIMEOUT",
    "Backoff",
    "RateLimitPolicy",
    "RetryOwner",
    "RetryPolicy",
    "TimeoutPolicy",
]
