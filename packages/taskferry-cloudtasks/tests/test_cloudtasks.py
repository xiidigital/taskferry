"""The Cloud Tasks adapter — and the proof that swapping engines changes nothing.

The most important test in this file is
:meth:`TestEnginePortability.test_the_same_spec_reaches_two_different_engines`.
Everything else supports it.
"""

from __future__ import annotations

import json
import tomllib
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

import taskferry_cloudtasks
from taskferry import (
    BackendOptions,
    Backoff,
    Capability,
    ExecutionState,
    RetryOwner,
    RetryPolicy,
    TaskSpec,
    TimeoutPolicy,
)
from taskferry.contract import TaskBackendContract
from taskferry.core.correlation import Correlation
from taskferry.errors import (
    ConfigurationError,
    SerializationError,
    SubmissionError,
    UnsupportedCapability,
)
from taskferry.functions import FunctionRegistry
from taskferry.ports import ExecutionBackend
from taskferry_cloudtasks import CloudTasksBackend, handle_request, parse_request
from taskferry_cloudtasks.backend import MESSAGE_VERSION, build_message, cloud_tasks_retry_config
from taskferry_cloudtasks.receiver import RetrySuppressed


def test_package_version_matches_distribution_metadata() -> None:
    from pathlib import Path

    project_file = Path(__file__).parents[1] / "pyproject.toml"
    project = tomllib.loads(project_file.read_text())
    assert taskferry_cloudtasks.__version__ == project["project"]["version"]


class FakeTasksClient:
    def __init__(self, *, fail: bool = False) -> None:
        self.created: list[dict[str, Any]] = []
        self.fail = fail
        self.deleted: list[str] = []
        self.dispatch_count = 2

    def queue_path(self, project: str, location: str, queue: str) -> str:
        return f"projects/{project}/locations/{location}/queues/{queue}"

    def create_task(self, *, request: dict[str, Any]) -> SimpleNamespace:
        if self.fail:
            raise RuntimeError("RESOURCE_EXHAUSTED: queue is full")
        self.created.append(request)
        return SimpleNamespace(name=f"{request['parent']}/tasks/{len(self.created)}")

    def get_task(self, *, request: dict[str, Any]) -> SimpleNamespace:
        return SimpleNamespace(name=request["name"], dispatch_count=self.dispatch_count)

    def delete_task(self, *, request: dict[str, Any]) -> None:
        self.deleted.append(request["name"])


def make_backend(**overrides: Any) -> CloudTasksBackend:
    return CloudTasksBackend(
        project=overrides.pop("project", "my-project"),
        location=overrides.pop("location", "europe-west1"),
        url=overrides.pop("url", "https://svc.run.app/_taskferry/execute"),
        client=overrides.pop("client", FakeTasksClient()),
        **overrides,
    )


class TestCloudTasksContract(TaskBackendContract):
    def make_backend(self) -> ExecutionBackend:
        return make_backend()

    def success_spec(self) -> TaskSpec:
        return TaskSpec(task="myapp.tasks:send_email", args=(42,))


class TestSubmission:
    def test_execution_timeout_is_not_confused_with_the_http_dispatch_deadline(self) -> None:
        backend = make_backend()
        with pytest.raises(UnsupportedCapability, match="timeout"):
            backend.submit(TaskSpec(task="m:f", timeout=TimeoutPolicy(seconds=30)))

    def test_the_body_carries_the_portable_message(self) -> None:
        client = FakeTasksClient()
        backend = make_backend(client=client)
        backend.submit(TaskSpec(task="myapp.tasks:send_email", args=(42,), kwargs={"cc": "a@b"}))
        body = json.loads(client.created[0]["task"]["http_request"]["body"])
        assert body["task"] == "myapp.tasks:send_email"
        assert body["args"] == [42]
        assert body["kwargs"] == {"cc": "a@b"}

    def test_the_queue_selects_a_real_cloud_tasks_queue(self) -> None:
        client = FakeTasksClient()
        backend = make_backend(client=client)
        backend.submit(TaskSpec(task="m:f", queue="email"))
        assert client.created[0]["parent"].endswith("/queues/email")

    def test_a_delay_becomes_a_schedule_time(self) -> None:
        client = FakeTasksClient()
        backend = make_backend(client=client)
        backend.submit(TaskSpec(task="m:f", delay=timedelta(minutes=10)))
        assert "schedule_time" in client.created[0]["task"]

    def test_an_idempotency_key_becomes_a_task_name(self) -> None:
        """Cloud Tasks' own deduplication: a name is unique per queue."""
        client = FakeTasksClient()
        backend = make_backend(client=client)
        backend.submit(TaskSpec(task="m:f", idempotency_key="order-42"))
        assert client.created[0]["task"]["name"].endswith("/tasks/order-42")

    def test_an_unsafe_idempotency_key_is_sanitised(self) -> None:
        client = FakeTasksClient()
        backend = make_backend(client=client)
        backend.submit(TaskSpec(task="m:f", idempotency_key="order/42 #1"))
        assert client.created[0]["task"]["name"].endswith("/tasks/order-42--1")

    def test_an_oidc_token_is_attached_when_a_service_account_is_configured(self) -> None:
        """Without this the endpoint is open to anyone who finds the URL."""
        client = FakeTasksClient()
        backend = make_backend(client=client, service_account_email="runner@p.iam.example")
        backend.submit(TaskSpec(task="m:f"))
        oidc = client.created[0]["task"]["http_request"]["oidc_token"]
        assert oidc["service_account_email"] == "runner@p.iam.example"
        assert oidc["audience"] == "https://svc.run.app/_taskferry/execute"

    def test_correlation_travels_as_http_headers(self) -> None:
        """So a trace survives the hop through Google's infrastructure."""
        client = FakeTasksClient()
        backend = make_backend(client=client)
        correlation = Correlation.start()
        backend.submit(TaskSpec(task="m:f", correlation=correlation))
        headers = client.created[0]["task"]["http_request"]["headers"]
        assert headers["taskferry-correlation-id"] == correlation.correlation_id

    def test_backend_options_pass_through(self) -> None:
        client = FakeTasksClient()
        backend = make_backend(client=client)
        backend.submit(
            TaskSpec(
                task="m:f",
                backend_options=BackendOptions({"cloudtasks": {"dispatch_deadline": 900}}),
            )
        )
        assert client.created[0]["task"]["dispatch_deadline"] == 900

    def test_per_task_retry_policy_overrides_queue_retries(self) -> None:
        client = FakeTasksClient()
        make_backend(client=client).submit(
            TaskSpec(
                task="m:f",
                retry=RetryPolicy(
                    max_attempts=4,
                    backoff=Backoff.EXPONENTIAL,
                    initial_delay=3,
                    max_delay=12,
                    jitter=False,
                ),
            )
        )
        assert client.created[0]["task"]["retry_config"] == {
            "max_attempts": 4,
            "max_retry_duration": "0s",
            "min_backoff": "3s",
            "max_backoff": "12s",
            "max_doublings": 2,
        }

    def test_default_policy_disables_queue_level_retries_for_task(self) -> None:
        assert cloud_tasks_retry_config(RetryPolicy()) == {
            "max_attempts": 1,
            "max_retry_duration": "0s",
        }

    @pytest.mark.parametrize(
        ("policy", "expected"),
        [
            (
                RetryPolicy(max_attempts=4, backoff=Backoff.FIXED, initial_delay=3),
                {
                    "max_attempts": 4,
                    "max_retry_duration": "0s",
                    "min_backoff": "3s",
                    "max_backoff": "3s",
                    "max_doublings": 0,
                },
            ),
            (
                RetryPolicy(max_attempts=4, backoff=Backoff.LINEAR, initial_delay=2, max_delay=6),
                {
                    "max_attempts": 4,
                    "max_retry_duration": "0s",
                    "min_backoff": "2s",
                    "max_backoff": "6s",
                    "max_doublings": 0,
                },
            ),
        ],
    )
    def test_fixed_and_linear_retry_policies_are_mapped(self, policy, expected) -> None:
        assert cloud_tasks_retry_config(policy) == expected

    def test_subsecond_delay_is_rejected_instead_of_rounded(self) -> None:
        with pytest.raises(ConfigurationError, match="subsecond delay"):
            cloud_tasks_retry_config(RetryPolicy(max_attempts=2, initial_delay=0.5))

    def test_immediate_retry_is_rejected_because_cloud_tasks_requires_positive_backoff(
        self,
    ) -> None:
        with pytest.raises(ConfigurationError, match="immediate retries"):
            cloud_tasks_retry_config(
                RetryPolicy(max_attempts=2, backoff=Backoff.NONE, initial_delay=0)
            )

    def test_cloud_tasks_attempt_and_backoff_limits_are_validated(self) -> None:
        with pytest.raises(ConfigurationError, match="at most 100 attempts"):
            cloud_tasks_retry_config(RetryPolicy(max_attempts=101))
        with pytest.raises(ConfigurationError, match="up to 3600 seconds"):
            cloud_tasks_retry_config(
                RetryPolicy(max_attempts=2, initial_delay=3601, max_delay=None)
            )

    def test_a_create_failure_becomes_a_submission_error(self) -> None:
        backend = make_backend(client=FakeTasksClient(fail=True))
        with pytest.raises(SubmissionError) as caught:
            backend.submit(TaskSpec(task="m:f"))
        assert isinstance(caught.value.__cause__, RuntimeError)

    def test_the_state_stops_at_queued(self) -> None:
        """The last thing this backend can honestly observe."""
        backend = make_backend()
        assert backend.submit(TaskSpec(task="m:f")).state is ExecutionState.QUEUED


class TestCapabilities:
    def test_state_and_result_are_not_advertised(self) -> None:
        """Cloud Tasks reports nothing per task after creation, and this says so."""
        capabilities = make_backend().capabilities
        assert Capability.STATE not in capabilities
        assert Capability.RESULT not in capabilities

    def test_asking_for_state_is_refused_not_faked(self) -> None:
        """Better a clear refusal than a plausible UNKNOWN forever."""
        from taskferry.errors import UnsupportedCapability

        backend = make_backend()
        execution = backend.submit(TaskSpec(task="m:f"))
        with pytest.raises(UnsupportedCapability):
            backend.get(execution.id)

    def test_what_cloud_tasks_really_supports_is_advertised(self) -> None:
        capabilities = make_backend().capabilities
        for supported in (
            Capability.DELAY,
            Capability.RETRY,
            Capability.DEDUPLICATION,
            Capability.ATTEMPT_COUNT,
            Capability.DELETE_PENDING,
            Capability.EXECUTION_CONTEXT,
        ):
            assert supported in capabilities

    def test_attempt_count_uses_the_provider_task_without_state_lookup(self) -> None:
        client = FakeTasksClient()
        backend = make_backend(client=client)
        execution = backend.submit(TaskSpec(task="m:f"))

        assert Capability.STATE not in backend.capabilities
        assert backend.attempt_count(execution.id) == 2

    def test_delete_pending_calls_delete_task_without_claiming_cancellation(self) -> None:
        client = FakeTasksClient()
        backend = make_backend(client=client)
        execution = backend.submit(TaskSpec(task="m:f"))

        backend.delete_pending(execution.id)

        assert client.deleted == [execution.external_id]
        assert Capability.CANCEL not in backend.capabilities

    def test_a_handle_exposes_cloud_specific_attempts_and_pending_delete(self) -> None:
        from taskferry import ExecutionKind, Router, Taskferry, TaskferryConfig

        client = FakeTasksClient()
        backend = make_backend(client=client)
        runtime = Taskferry(
            config=TaskferryConfig.local(),
            backends={"cloudtasks": backend},
            router=Router(defaults={ExecutionKind.TASK: "cloudtasks"}),
        )
        handle = runtime.submit(TaskSpec(task="m:f"))

        assert handle.attempt_count() == 2
        handle.delete_pending()
        assert client.deleted == [handle.external_id]


class TestConfiguration:
    def test_missing_options_are_named_individually(self) -> None:
        with pytest.raises(ConfigurationError, match="project, location, url"):
            CloudTasksBackend()

    def test_the_url_requirement_is_explained(self) -> None:
        with pytest.raises(ConfigurationError, match="Cloud Tasks will POST"):
            CloudTasksBackend(project="p", location="eu")


class TestReceiver:
    def test_a_pushed_request_runs_the_task(self) -> None:
        registry = FunctionRegistry()
        registry.register(lambda a, b: a + b, name="tests:add")
        body = json.dumps(
            {"taskferry": MESSAGE_VERSION, "task": "tests:add", "args": [20, 22]}
        ).encode()
        assert handle_request(body, registry=registry) == 42

    def test_cloud_retry_header_is_passed_as_the_current_attempt(self) -> None:
        from taskferry.execution_context import current_task_execution

        registry = FunctionRegistry()
        registry.register(
            lambda: current_task_execution().attempt,  # type: ignore[union-attr]
            name="tests:attempt",
        )
        body = json.dumps({"taskferry": MESSAGE_VERSION, "task": "tests:attempt"}).encode()
        assert handle_request(body, {"X-CloudTasks-TaskRetryCount": "2"}, registry=registry) == 3

    def test_filtered_exception_is_acknowledged_with_a_suppression_marker(self) -> None:
        registry = FunctionRegistry()

        def permanent_failure() -> None:
            raise ValueError("not transient")

        registry.register(permanent_failure, name="tests:permanent")
        message = build_message(
            TaskSpec(
                task="tests:permanent",
                retry=RetryPolicy(max_attempts=3, retry_on=("ConnectionError",)),
            )
        )
        result = handle_request(
            json.dumps(message).encode(), {"X-CloudTasks-TaskRetryCount": "0"}, registry=registry
        )
        assert isinstance(result, RetrySuppressed)
        assert result.attempt == 1

    def test_matching_exception_remains_a_failed_delivery(self) -> None:
        registry = FunctionRegistry()

        def transient_failure() -> None:
            raise ConnectionError("temporary")

        registry.register(transient_failure, name="tests:transient")
        message = build_message(
            TaskSpec(
                task="tests:transient",
                retry=RetryPolicy(max_attempts=2, retry_on=("ConnectionError",)),
            )
        )
        with pytest.raises(ConnectionError, match="temporary"):
            handle_request(
                json.dumps(message).encode(),
                {"X-CloudTasks-TaskRetryCount": "1"},
                registry=registry,
            )

    def test_application_owned_policy_does_not_configure_cloud_retries(self) -> None:
        assert (
            cloud_tasks_retry_config(RetryPolicy(max_attempts=5, owner=RetryOwner.APPLICATION))[
                "max_attempts"
            ]
            == 1
        )

    def test_a_malformed_body_is_rejected_loudly(self) -> None:
        """A misconfigured endpoint must not look like a successful no-op."""
        with pytest.raises(SerializationError, match="not valid JSON"):
            parse_request(b"{not json")

    def test_a_version_mismatch_is_rejected(self) -> None:
        with pytest.raises(SerializationError, match="unsupported taskferry envelope version"):
            parse_request(json.dumps({"taskferry": "99", "task": "m:f"}).encode())

    def test_the_envelope_is_the_shared_one(self) -> None:
        """A Cloud Tasks body and a Procrastinate job argument are the same shape."""
        from taskferry.envelope import ENVELOPE_VERSION, build_envelope

        assert MESSAGE_VERSION == ENVELOPE_VERSION
        spec = TaskSpec(task="m:f", args=(1,))
        assert build_message(spec) == build_envelope(spec)

    def test_a_body_without_a_task_is_rejected(self) -> None:
        with pytest.raises(SerializationError, match="no 'task'"):
            parse_request(json.dumps({"taskferry": MESSAGE_VERSION}).encode())

    def test_an_allowlist_blocks_an_arbitrary_import(self) -> None:
        """This endpoint is reachable from the network. The allowlist is the point."""
        from taskferry.errors import FunctionResolutionError

        registry = FunctionRegistry(allowed_modules=["myapp"])
        body = json.dumps(
            {"taskferry": MESSAGE_VERSION, "task": "os:system", "args": ["echo pwned"]}
        ).encode()
        with pytest.raises(FunctionResolutionError, match="allowlist"):
            handle_request(body, registry=registry)

    def test_headers_restore_the_correlation(self) -> None:
        from taskferry.core.correlation import current_correlation

        seen: list[str] = []
        registry = FunctionRegistry()
        registry.register(
            lambda: seen.append(current_correlation().correlation_id),  # type: ignore[union-attr]
            name="tests:observe",
        )
        correlation = Correlation.start()
        body = json.dumps({"taskferry": MESSAGE_VERSION, "task": "tests:observe"}).encode()
        handle_request(body, correlation.to_headers(), registry=registry)
        assert seen == [correlation.correlation_id]

    def test_the_body_carries_correlation_when_headers_do_not(self) -> None:
        from taskferry.core.correlation import current_correlation

        seen: list[str] = []
        registry = FunctionRegistry()
        registry.register(
            lambda: seen.append(current_correlation().correlation_id),  # type: ignore[union-attr]
            name="tests:observe",
        )
        correlation = Correlation.start()
        message = build_message(TaskSpec(task="tests:observe", correlation=correlation))
        handle_request(json.dumps(message).encode(), registry=registry)
        assert seen == [correlation.correlation_id]


class TestEnginePortability:
    """The claim the whole project rests on, tested directly."""

    def test_the_same_spec_reaches_two_different_engines(self) -> None:
        """One spec object, two engines, no edits.

        Procrastinate polls PostgreSQL and runs a worker. Cloud Tasks pushes an
        HTTP request and runs no worker at all. If the spec needed even one field
        changed between them, the abstraction would be decorative.
        """
        from taskferry_procrastinate import ProcrastinateTaskBackend

        spec = TaskSpec(
            task="myapp.tasks:send_email",
            args=(42,),
            kwargs={"template": "welcome"},
            queue="email",
            delay=timedelta(minutes=5),
            idempotency_key="welcome-42",
            backend_options=BackendOptions(
                {
                    "procrastinate": {"lock": "user-42"},
                    "cloudtasks": {"dispatch_deadline": 900},
                }
            ),
        )

        class Deferrer:
            def __init__(self, kwargs: dict[str, Any], sink: list[dict[str, Any]]) -> None:
                self.kwargs, self.sink = kwargs, sink

            def defer(self, **payload: Any) -> int:
                self.sink.append({**self.kwargs, **payload})
                return 1

        deferred: list[dict[str, Any]] = []

        class App:
            def configure_task(self, **kwargs: Any) -> Deferrer:
                return Deferrer(kwargs, deferred)

        pg = ProcrastinateTaskBackend(app=App())
        push_client = FakeTasksClient()
        push = make_backend(client=push_client)

        pg_execution = pg.submit(spec)
        push_execution = push.submit(spec)

        # Both accepted the identical spec.
        assert pg_execution.state is ExecutionState.QUEUED
        assert push_execution.state is ExecutionState.QUEUED

        # Each honoured the portable fields in its own vocabulary...
        assert deferred[0]["queue"] == "email"
        assert push_client.created[0]["parent"].endswith("/queues/email")
        assert deferred[0]["queueing_lock"] == "welcome-42"
        assert push_client.created[0]["task"]["name"].endswith("/tasks/welcome-42")

        # ...read only its own options...
        assert deferred[0]["lock"] == "user-42"
        assert push_client.created[0]["task"]["dispatch_deadline"] == 900

        # ...and ignored the other engine's entirely.
        assert "dispatch_deadline" not in deferred[0]
        body = json.loads(push_client.created[0]["task"]["http_request"]["body"])
        assert "lock" not in body

    def test_the_capability_difference_is_visible_rather_than_hidden(self) -> None:
        """Same API, different honest answers — that is the capability model working."""
        from taskferry_procrastinate import ProcrastinateTaskBackend

        pg = ProcrastinateTaskBackend(app=object())
        push = make_backend()

        assert Capability.STATE in pg.capabilities
        assert Capability.STATE not in push.capabilities
        assert Capability.PRIORITY in pg.capabilities
        assert Capability.PRIORITY not in push.capabilities


# --------------------------------------------------------------------------- #
# Native async (CloudTasksAsyncClient)
# --------------------------------------------------------------------------- #
class FakeAsyncTasksClient:
    def __init__(self, *, fail: bool = False) -> None:
        self.created: list[dict[str, Any]] = []
        self.fail = fail

    async def create_task(self, *, request: dict[str, Any]) -> SimpleNamespace:
        if self.fail:
            raise RuntimeError("RESOURCE_EXHAUSTED: queue is full")
        self.created.append(request)
        return SimpleNamespace(name=f"{request['parent']}/tasks/{len(self.created)}")


class TestCloudTasksNativeAsync:
    """`asubmit` creates the task through the async client, skipping the thread."""

    async def test_asubmit_uses_the_injected_async_client(self) -> None:
        async_client = FakeAsyncTasksClient()
        backend = make_backend(async_client=async_client)
        execution = await backend.asubmit(TaskSpec(task="myapp:send", args=(1,)))
        assert execution.state is ExecutionState.QUEUED
        assert len(async_client.created) == 1
        parent = async_client.created[0]["parent"]
        assert parent == "projects/my-project/locations/europe-west1/queues/default"

    async def test_asubmit_carries_the_envelope_body(self) -> None:
        async_client = FakeAsyncTasksClient()
        backend = make_backend(async_client=async_client)
        await backend.asubmit(TaskSpec(task="myapp:send", args=(1,)))
        body = json.loads(async_client.created[0]["task"]["http_request"]["body"])
        assert body["task"] == "myapp:send"

    async def test_asubmit_wraps_client_errors_as_submission_error(self) -> None:
        backend = make_backend(async_client=FakeAsyncTasksClient(fail=True))
        with pytest.raises(SubmissionError):
            await backend.asubmit(TaskSpec(task="myapp:send"))

    async def test_asubmit_falls_back_to_the_thread_path_without_the_sdk(self) -> None:
        from taskferry_cloudtasks.backend import _has_cloud_tasks

        if _has_cloud_tasks():  # pragma: no cover - env dependent
            pytest.skip("google-cloud-tasks installed; native path exercised elsewhere")
        sync = FakeTasksClient()
        execution = await make_backend(client=sync).asubmit(TaskSpec(task="myapp:send"))
        assert execution.state is ExecutionState.QUEUED
        assert len(sync.created) == 1
