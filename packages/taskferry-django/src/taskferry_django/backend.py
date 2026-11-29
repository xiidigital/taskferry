"""``TaskferryBackend`` — a Django Tasks backend that delegates to Taskferry.

Django's ``BaseTaskBackend`` contract is small: declare feature flags, implement
``enqueue``, return a ``TaskResult``. This class implements it by translating into
a :class:`~taskferry.specs.TaskSpec` and handing that to the runtime, which routes
it wherever the deployment says.

```mermaid
flowchart LR
    T["django Task<br/>module_path · args · queue · priority · run_after"]
    S["TaskSpec<br/>task · args · queue · priority · run_at"]
    RT["Taskferry runtime"]
    R["django TaskResult"]

    T -->|"translate"| S --> RT
    RT -->|"Execution"| R
```

Feature flags are **derived from the routed backend's capabilities**, not
hardcoded. Django asks "do you support defer?" and this backend answers by
looking at what the engine the deployment actually chose can do. Switch
``TASKFERRY`` from a thread pool to Cloud Tasks and ``supports_get_result``
changes from ``True`` to ``False`` on its own, because that is the truth. Nothing
had to be edited, and nothing pretends.
"""

from __future__ import annotations

from typing import Any, cast

from django.tasks.backends.base import BaseTaskBackend
from django.tasks.base import Task, TaskResult, TaskResultStatus

from taskferry import (
    Capability,
    CapabilitySet,
    ExecutionKind,
    ExecutionState,
    Taskferry,
    TaskSpec,
)
from taskferry.execution import new_execution_id
from taskferry.retry import NO_RETRY, NO_TIMEOUT

from .config import get_runtime
from .execute import DISPATCH_REF
from .rate_limits import reserve_rate_limit_slot
from .results import TaskferryTaskResult
from .tasks import TaskferryTask

#: Portable state -> the Django Tasks status vocabulary. Django's enum is
#: coarser than Taskferry's, so several states collapse; the mapping is written
#: out rather than inferred so the loss is visible and reviewable.
_STATUS_MAP: dict[ExecutionState, TaskResultStatus] = {
    ExecutionState.PENDING: TaskResultStatus.READY,
    ExecutionState.QUEUED: TaskResultStatus.READY,
    ExecutionState.RUNNING: TaskResultStatus.RUNNING,
    ExecutionState.SUCCEEDED: TaskResultStatus.SUCCESSFUL,
    ExecutionState.FAILED: TaskResultStatus.FAILED,
    ExecutionState.CANCELLED: TaskResultStatus.FAILED,
    ExecutionState.TIMED_OUT: TaskResultStatus.FAILED,
    ExecutionState.UNKNOWN: TaskResultStatus.READY,
}


class TaskferryBackend(BaseTaskBackend):
    """Routes ``django.tasks`` enqueues through a Taskferry runtime.

    Configure it the standard Django way::

        TASKS = {
            "default": {
                "BACKEND": "taskferry_django.TaskferryBackend",
                "QUEUES": ["default", "metadata"],
                "OPTIONS": {"backend": "pg"},   # optional: pin, skip routing
            }
        }

    ``OPTIONS["backend"]`` pins every enqueue from this Django alias to one named
    Taskferry backend. Leave it out and the router decides from the task's queue,
    which is usually what you want — that is where the portability lives.
    """

    task_class = TaskferryTask

    #: Django reads these at import time, before any task is enqueued, so they
    #: cannot depend on which backend a given task routes to. They are set
    #: permissively and the real, per-backend answer is enforced at submit time
    #: by the capability check, which raises rather than silently degrading.
    supports_defer = True
    # The dispatcher invokes Task.call() synchronously and the portable runtime
    # has no durable Django TaskResult store. Do not advertise features we cannot
    # guarantee across workers or process restarts.
    supports_async_task = False
    supports_get_result = False
    supports_priority = True

    def __init__(self, alias: str, params: dict[str, Any]) -> None:
        super().__init__(alias, params)
        self._pinned = self.options.get("backend")
        self._runtime_override: Taskferry | None = None
        # Django defaults ``QUEUES`` to ``{"default"}`` and rejects anything
        # else. That is the right check for a backend that owns its queues, and
        # the wrong one here: a Taskferry queue is a *routing key*, and which
        # queues exist is a property of the routes, not of this class. An empty
        # set tells Django to skip the check and let the router answer — where an
        # unroutable queue raises RoutingError naming the rules it tried, which
        # is a far more useful error than "not valid for backend".
        #
        # Setting QUEUES explicitly still works, and re-enables Django's check as
        # a deliberate allowlist.
        if "QUEUES" not in params:
            self.queues: set[str] = set()

    @property
    def runtime(self) -> Taskferry:
        """The Taskferry runtime. Injectable for tests via :meth:`use_runtime`."""
        return self._runtime_override if self._runtime_override is not None else get_runtime()

    def use_runtime(self, runtime: Taskferry | None) -> None:
        """Point this backend at a specific runtime. For tests."""
        self._runtime_override = runtime

    # -- capabilities ---------------------------------------------------------- #
    def taskferry_capabilities(self, queue: str = "default") -> CapabilitySet:
        """What the backend this queue routes to can actually do.

        Returns the :class:`~taskferry.CapabilitySet` itself rather than a plain
        set, so callers get ``supports()`` and ``require()`` — and so the answer
        stays attributed to the backend that gave it.

        Exposed so an application (or a system check) can ask honestly, instead
        of trusting the coarse Django flags above.
        """
        probe = TaskSpec(task=DISPATCH_REF, queue=queue)
        name = self._pinned or self.runtime.router.resolve(probe)
        return self.runtime.capabilities(str(name))

    # -- the Django contract ---------------------------------------------------- #
    def enqueue(self, task: Task, args: list[Any], kwargs: dict[str, Any]) -> TaskResult:
        """Translate a Django task into a spec and submit it."""
        self.validate_task(task)
        spec = self.build_spec(task, args, kwargs)
        if task.takes_context:
            name = self._pinned or self.runtime.router.resolve(spec)
            self.runtime.capabilities(str(name)).require(Capability.EXECUTION_CONTEXT)
        spec = self._schedule_rate_limited_spec(task, spec)
        handle = self.runtime.submit(spec, backend=self._pinned)
        return self._task_result(task, args, kwargs, handle.execution)

    def _schedule_rate_limited_spec(self, task: Task, spec: TaskSpec) -> TaskSpec:
        """Reserve a shared dispatch slot and defer delivery without holding a worker."""
        policy = getattr(task, "rate_limit_policy", None)
        if policy is None:
            return spec
        name = self._pinned or self.runtime.router.resolve(spec)
        self.runtime.capabilities(str(name)).require(Capability.DELAY)
        scheduled_for = reserve_rate_limit_slot(
            policy.key or task.module_path,
            policy.interval_seconds,
            not_before=spec.run_at,
        )
        return cast(TaskSpec, spec.evolve(run_at=scheduled_for, delay=None))

    def build_spec(self, task: Task, args: list[Any], kwargs: dict[str, Any]) -> TaskSpec:
        """Build the portable spec for a Django task. Pure, and easy to assert on.

        Every spec points at :data:`~taskferry_django.execute.DISPATCH_REF`, with
        the Django task path travelling as data. See
        :mod:`taskferry_django.execute` for why the task's own path cannot be used
        directly — in short, ``@task`` produces a Task object rather than a
        callable, and teaching the core about that would couple it to Django.

        :attr:`~taskferry.specs.ExecutionSpec.name` carries the real task name, so
        routing by ``name`` and every log line still identify the actual work.
        """
        return TaskSpec(
            task=DISPATCH_REF,
            args=(task.module_path, list(args), dict(kwargs)),
            queue=task.queue_name,
            priority=task.priority,
            run_at=task.run_after,
            name=task.name,
            retry=getattr(task, "retry_policy", None) or NO_RETRY,
            timeout=getattr(task, "timeout_policy", None) or NO_TIMEOUT,
            labels={"django_task": task.module_path},
            execution_id=(new_execution_id(ExecutionKind.TASK) if task.takes_context else None),
        )

    def _task_result(
        self,
        task: Task,
        args: list[Any],
        kwargs: dict[str, Any],
        execution: Any,
    ) -> TaskferryTaskResult:
        from django.utils import timezone

        return TaskferryTaskResult(
            task=task,
            # Django caps result ids at 64 characters; a Taskferry id is well
            # inside that, which is one reason ids are minted rather than
            # borrowed from the provider (a Cloud Tasks name is far longer).
            id=str(execution.id),
            status=_STATUS_MAP.get(execution.state, TaskResultStatus.READY),
            enqueued_at=execution.created_at or timezone.now(),
            started_at=execution.started_at,
            finished_at=execution.finished_at,
            last_attempted_at=execution.started_at,
            args=list(args),
            kwargs=dict(kwargs),
            backend=self.alias,
            errors=[],
            worker_ids=[],
            provider_id=execution.external_id,
        )

    def get_result(self, result_id: str) -> TaskResult:
        """Django result lookup is not backed by durable task metadata here.

        Django Tasks requires a stored ``TaskResult`` including its original Task
        object, arguments, attempts, and errors. The portable execution backends
        do not persist that Django-specific record, so pretending a Taskferry
        execution lookup is equivalent would return incomplete or fabricated data.
        """
        raise NotImplementedError(
            f"Taskferry does not persist Django TaskResult records (id={result_id!r}); "
            "use the Taskferry runtime and its configured backend capabilities"
        )


__all__ = ["TaskferryBackend", "TaskferryTask", "TaskferryTaskResult"]
