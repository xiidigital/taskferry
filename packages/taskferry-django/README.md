# taskferry-django

Django integration for [Taskferry](https://github.com/xiidigital/taskferry).

```mermaid
flowchart BT
    DJ["Django"]
    TPD["taskferry-django"]
    TP["taskferry"]

    DJ --> TPD --> TP
```

This package supports **Django 6.0+ native `django.tasks`**. Django introduced
that API in 6.0; this package imports it directly and does not integrate the
third-party `django-tasks` backport. Taskferry does **not** invent a parallel API. This
package supplies a backend for the standard `TASKS` setting, so your `@task` code
never changes while the engine behind it becomes a configuration choice.

```bash
pip install taskferry-django taskferry-procrastinate
```

## Your code never changes

```python
# myapp/tasks.py
from django.tasks import task


@task
def resize_image(image_id: int) -> None: ...
```

```python
# anywhere
resize_image.enqueue(42)
```

## Settings

```python
TASKS = {"default": {"BACKEND": "taskferry_django.TaskferryBackend"}}

TASKFERRY = {
    "backends": {
        "celery": {"factory": "celery", "app": "myproject.celery:app"},
        "gcp": {
            "factory": "cloudtasks",
            "project": "my-project",
            "location": "us-central1",
            "url": "https://example.run.app/_taskferry/execute",
        },
    },
    "routes": [
        {"kind": "task", "queue": "local-workers", "backend": "celery"},
        {"kind": "task", "queue": "serverless", "backend": "gcp"},
    ],
    "defaults": {"task": "celery"},
}
```

For Celery, configure broker/result storage on `myproject.celery:app` itself;
the backend name in Taskferry chooses the Celery execution adapter, while Celery
chooses its broker and optional result store. Change the queue routes or default
to move Django tasks between Celery and Cloud Tasks without changing task code.

With no `TASKFERRY` setting at all, everything runs locally — a fresh project works
immediately and is obviously not production.

### Choosing execution and storage

Choose an engine through `TASKFERRY.backends` and route queues with the usual
`routes`/`defaults` configuration. Django's native Tasks API is the enqueue
interface; it does not include a production queue or durable task store. Provider
integrations are separate optional distributions:

```bash
pip install taskferry-django taskferry-celery[celery]
# If Redis is your chosen Celery broker and/or result backend:
pip install 'taskferry-celery[redis]'
# If RabbitMQ is your chosen Celery broker:
pip install 'taskferry-celery[rabbitmq]'
# For GCP push delivery:
pip install taskferry-django 'taskferry-cloudtasks[gcp]'
```

Celery's broker and result backend are configured on the Celery app, independently
of Taskferry routing. Redis is optional; Celery can use other supported brokers
and result stores, or run without result storage. The `rabbitmq` extra is an
installation alias; Celery includes its AMQP transport. RabbitMQ can also use
Celery's transient `rpc://` result backend, or pair with a separate database
result backend. The Taskferry Celery adapter
advertises result retrieval only when `app.conf.result_backend` is configured.
Cloud Tasks is a push queue: it cannot report execution state or persist return
values, so persist progress and results in application-owned storage if required.

Taskferry serializes task names and arguments as JSON; pass identifiers or other
JSON-safe values, never ORM instances or pickled objects. Cloud Tasks provides
time-bounded task-name deduplication when an idempotency key is supplied; Celery
does not, so keyed submissions are rejected there. Cloud Tasks and Celery retry
through their native engines according to the Taskferry retry policy. Delivery
can be duplicated: make task handlers idempotent. Celery revoke is best effort
and does not interrupt a running handler; Cloud Tasks does not expose cancellation.
Taskferry has no portable progress reporting contract yet. Celery's persisted
state can show queued/started/terminal state when configured, but richer progress
belongs in application storage.

### Portable per-task retries

Declare retry intent with Taskferry's provider-neutral `RetryPolicy`. Django 6.1
passes custom `@task()` options to the configured backend's task class, so use
the native decorator form:

```python
from django.tasks import task
from taskferry import Backoff, RateLimitPolicy, RetryPolicy, TimeoutPolicy


@task(
    retry_policy=RetryPolicy(
        max_attempts=4,  # includes the first attempt
        backoff=Backoff.EXPONENTIAL,
        initial_delay=2,
        max_delay=30,
        jitter=True,
        retry_on=("ConnectionError", "myapp.errors.TemporaryFailure"),
    )
)
def refresh_index(index_id: int) -> None: ...
```

For Django 6.0, whose `@task` does not accept backend-specific keyword
arguments, attach the same policy before decorating:

```python
from django.tasks import task
from taskferry import RetryPolicy
from taskferry_django import with_retry_policy


@task
@with_retry_policy(RetryPolicy(max_attempts=4, initial_delay=2))
def refresh_index(index_id: int) -> None: ...
```

With no policy, the backend keeps the current behavior: one attempt. A policy
uses total attempts including the first; exception filters match exception class
names or fully qualified class names, and `no_retry_on` takes precedence over
`retry_on`. Delays are deterministic in the portable policy; Celery applies
jitter when requested. Exactly one layer owns retries: by default the selected
provider applies the policy. `owner=RetryOwner.APPLICATION` reserves retrying
for application code and configures one provider attempt; `RetryOwner.NONE`
disables retries.

### Portable timeout and global rate limit

For Django 6.1, the bridge accepts `timeout_policy` and `rate_limit_policy` on
`@task()`:

```python
@task(
    timeout_policy=TimeoutPolicy(seconds=90),
    rate_limit_policy=RateLimitPolicy(max_starts=10, per_seconds=60),
)
def refresh_index(index_id: int) -> None: ...
```

For Django 6.0, attach them with `with_timeout_policy()` and
`with_rate_limit_policy()` inside `@task`, so the metadata is attached to the
function before Django creates its `Task` object:

```python
from django.tasks import task
from taskferry import RateLimitPolicy, TimeoutPolicy
from taskferry_django import with_rate_limit_policy, with_timeout_policy


@task
@with_rate_limit_policy(RateLimitPolicy(max_starts=10, per_seconds=60))
@with_timeout_policy(TimeoutPolicy(seconds=90))
def refresh_index(index_id: int) -> None: ...
```

Celery receives a per-message hard `time_limit`, rounded up to whole seconds.
The Cloud Tasks adapter does **not** advertise `TIMEOUT`: its HTTP dispatch
deadline can end the request and trigger redelivery, but cannot guarantee that a
handler process already running has stopped. A Django task with
`timeout_policy` therefore fails capability validation before it is queued on
Cloud Tasks. `backend_options.cloudtasks.dispatch_deadline` remains available as
an explicitly provider-specific request deadline; it is not an execution timeout.

The rate policy is enforced in `taskferry-django`, not delegated to Celery or a
Cloud Tasks queue. It spaces initial dispatches evenly
(`per_seconds / max_starts`), with no burst allowance, and uses the configured
Django database so every producer sharing that database reserves from the same
schedule. Run `python manage.py migrate` after installing or upgrading the
adapter, and include `taskferry_django` in `INSTALLED_APPS` so Django discovers
its migration. The default quota key is the task's module path; set `key` to make
multiple tasks share one quota. Future slots become native deferred deliveries,
so no worker waits and no new service is required. Automatic provider retries
remain governed by `RetryPolicy` and do not reserve another rate-limit slot.
Queue backlogs can still delay actual starts beyond their reserved schedule.

This adapter does not turn Django tasks into a workflow engine: parent/child
workflow state and stale-child reconciliation remain application-owned. A
consumer can use the portable task id and attempt from `TaskContext` to reconcile
its own durable workflow records.

Cloud Tasks supports a per-task `RetryConfig`, which overrides queue retry
settings. Taskferry sets it for every submitted task, including a one-attempt
configuration when no policy is declared, so queue-wide retries do not silently
change Django task semantics. Cloud Tasks has no jitter setting; jitter is
ignored there. Its backoff durations have whole-second precision, so a policy
with subsecond or immediate delays, more than 100 attempts, or backoff over one
hour is rejected at submission. It has no exception-class
filter: the receiver acknowledges a non-matching exception with HTTP 204 to stop
further delivery and logs it. Cloud Tasks deletes completed and exhausted tasks,
so this does not create a durable failure record. Persist outcomes in your own
storage when you need them. The `gcp` extra requires `google-cloud-tasks>=2.26`
for task-level retry configuration.

### `TaskContext` and provider ids

Tasks declared with Django's native `@task(takes_context=True)` receive Django's
`TaskContext` from the Taskferry dispatcher. `context.task_result.id` is the
portable Taskferry execution id; the enqueue result exposes the provider's
separate native id as `result.provider_id` (for example, a Celery task UUID or a
Cloud Tasks resource name). Reading `provider_id` does not require `get_result()`
or a provider state lookup.

Context tasks are accepted only on backends that supply the portable execution
id and current attempt: the local thread backend, Celery, and Cloud Tasks. Other
adapters reject them before enqueueing until they can provide that metadata.
Celery uses its retry counter; Cloud Tasks uses
`X-CloudTasks-TaskRetryCount + 1`; the thread backend counts its own retry loop.
The context result is marked `RUNNING`, has current arguments and the observed
start time, and reports the current attempt. `enqueued_at` is `None` because the
dispatcher cannot recover the provider's enqueue timestamp. Prior attempt errors
and worker history are not persisted by Taskferry; worker ids are included only
when the engine exposes the current worker id. These fields are not a substitute
for a durable Django `TaskResult` store, and `get_result()` remains unsupported.

## What else you get

**Enqueue after commit.** The classic race — a worker reaching a row before the
transaction that created it commits — with the classic fix:

```python
from django.db import transaction
from taskferry_django import task_on_commit


def create_order(request):
    with transaction.atomic():
        order = Order.objects.create(...)
        task_on_commit("myapp.tasks:process_order", order.id)
```

**System checks.** `manage.py check` builds every configured backend, because
"the adapter is installed" and "the adapter works with these options" are
different questions:

```text
taskferry.E002  the Taskferry backend 'heavy' cannot be built: CloudRunJobBackend
               needs both 'project' and 'location'
taskferry.W003  DEBUG is False but these Taskferry backends run in this process and
               lose pending work on restart: fast
```

**The CLI, with settings loaded.**

```bash
python manage.py taskferry doctor
python manage.py taskferry capabilities pg
```

**Jobs and inline execution**, through the same runtime:

```python
from taskferry_django import get_runtime

get_runtime().jobs.submit("build-cog", image="gdal:latest", profile="heavy")
```

## The dependency direction

`taskferry` never imports Django. The test suite for the core runs — and CI runs
it — in an environment where Django is not installed. The same `TASKFERRY` dict
works verbatim in a FastAPI service, a CLI or a library.

## License

Apache-2.0.
