"""Django Task extensions for portable Taskferry options."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from django.tasks.base import Task

from taskferry.retry import RateLimitPolicy, RetryPolicy, TimeoutPolicy

_RETRY_POLICY_ATTRIBUTE = "__taskferry_retry_policy__"
_TIMEOUT_POLICY_ATTRIBUTE = "__taskferry_timeout_policy__"
_RATE_LIMIT_POLICY_ATTRIBUTE = "__taskferry_rate_limit_policy__"


@dataclass(frozen=True, slots=True, kw_only=True)
class TaskferryTask(Task):
    """Django's immutable Task with optional portable execution policies.

    Django 6.1 passes custom ``@task`` keyword arguments to the configured
    backend's ``task_class``. On Django 6.0, use the ``with_*_policy`` helpers to
    attach the same metadata to the function before Django wraps it.
    """

    retry_policy: RetryPolicy | None = None
    timeout_policy: TimeoutPolicy | None = None
    rate_limit_policy: RateLimitPolicy | None = None

    def __post_init__(self) -> None:
        _resolve_policy(self, "retry_policy", _RETRY_POLICY_ATTRIBUTE, RetryPolicy)
        _resolve_policy(self, "timeout_policy", _TIMEOUT_POLICY_ATTRIBUTE, TimeoutPolicy)
        _resolve_policy(self, "rate_limit_policy", _RATE_LIMIT_POLICY_ATTRIBUTE, RateLimitPolicy)

        # Task is a frozen dataclass; call the base implementation directly.
        Task.__post_init__(self)


def with_retry_policy(policy: RetryPolicy) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Attach a portable policy to a function before Django decorates it.

    This is the compatibility form for Django 6.0, whose ``@task`` decorator
    does not yet accept backend-specific keyword arguments::

        @task
        @with_retry_policy(RetryPolicy(max_attempts=4))
        def refresh_index(index_id: int) -> None:
            ...

    Django 6.1+ can express the same setting directly as
    ``@task(retry_policy=RetryPolicy(...))``.
    """
    return _policy_decorator(policy, RetryPolicy, _RETRY_POLICY_ATTRIBUTE, "retry_policy")


def with_timeout_policy(
    policy: TimeoutPolicy,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Attach a timeout policy before Django 6.1's ``@task`` decorator.

    Django 6.1+ can use ``@task(timeout_policy=TimeoutPolicy(...))`` directly.
    """
    return _policy_decorator(policy, TimeoutPolicy, _TIMEOUT_POLICY_ATTRIBUTE, "timeout_policy")


def with_rate_limit_policy(
    policy: RateLimitPolicy,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Attach a paced start-rate policy before Django 6.1's ``@task`` decorator.

    Django 6.1+ can use ``@task(rate_limit_policy=RateLimitPolicy(...))`` directly.
    """
    return _policy_decorator(
        policy, RateLimitPolicy, _RATE_LIMIT_POLICY_ATTRIBUTE, "rate_limit_policy"
    )


def _policy_decorator(
    policy: object, expected_type: type, attribute: str, policy_name: str
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    if not isinstance(policy, expected_type):
        type_name = f"{expected_type.__module__}.{expected_type.__qualname__}"
        raise TypeError(f"policy must be a {type_name} instance")

    def decorate(func: Callable[..., Any]) -> Callable[..., Any]:
        previous = getattr(func, attribute, None)
        if previous is not None and previous != policy:
            raise ValueError(f"{policy_name} was attached more than once with different values")
        setattr(func, attribute, policy)
        return func

    return decorate


def _resolve_policy(task: Task, field_name: str, attribute: str, expected_type: type) -> None:
    declared = getattr(task.func, attribute, None)
    configured = getattr(task, field_name)
    if declared is not None:
        if configured is not None and configured != declared:
            raise ValueError(
                f"{field_name} was set both in @task() and its compatibility decorator "
                "with different values"
            )
        if configured is None:
            object.__setattr__(task, field_name, declared)
    configured = getattr(task, field_name)
    if configured is not None and not isinstance(configured, expected_type):
        type_name = f"{expected_type.__module__}.{expected_type.__qualname__}"
        raise TypeError(f"{field_name} must be a {type_name} instance")


__all__ = [
    "TaskferryTask",
    "with_rate_limit_policy",
    "with_retry_policy",
    "with_timeout_policy",
]
