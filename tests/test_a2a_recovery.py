from __future__ import annotations

import asyncio
from pathlib import Path
from typing import cast

import httpx
import pytest

pytest.importorskip("a2a")

from a2a.client import Client  # noqa: E402
from a2a.types import a2a_pb2 as pb  # noqa: E402

from agentanycast.a2a_recovery import A2ACallJournal, InvocationConflictError  # noqa: E402


class Service:
    sends = 0
    queries = 0
    reply: pb.StreamResponse | None = None

    async def send_message(self, request):
        self.sends += 1
        await asyncio.sleep(0)
        if self.reply is None:
            raise httpx.ReadError("reply lost")
        yield self.reply

    async def list_tasks(self, request):
        self.queries += 1
        return self.tasks

    async def get_task(self, request):
        self.queries += 1
        return next(task for task in self.tasks.tasks if task.id == request.id)


def call(message_id: str = "request-1", text: str = "confirmed intent") -> pb.SendMessageRequest:
    return pb.SendMessageRequest(
        message=pb.Message(
            message_id=message_id,
            context_id="context",
            role=pb.ROLE_USER,
            parts=[pb.Part(text=text)],
        )
    )


def journal(path: Path, service: Service, service_id: str = "owner", subject_id: str = "caller"):
    return A2ACallJournal(path, cast(Client, service), service_id=service_id, subject_id=subject_id)


async def test_same_message_survives_restart_and_never_sends_twice(tmp_path: Path) -> None:
    path = tmp_path / "journal.sqlite"
    service = Service()
    before = journal(path, service)
    after = journal(path, service)
    first, duplicate = await asyncio.gather(before.submit(call()), after.submit(call()))
    assert first.invocation.acknowledgement == duplicate.invocation.acknowledgement == "unknown"
    assert service.sends == 1

    service.tasks = pb.ListTasksResponse(
        tasks=[pb.Task(id="real", context_id="context", history=[call().message])]
    )
    found = await after.recover("request-1")
    assert found.invocation.acknowledgement == "task"
    assert found.invocation.task_id == "real"
    assert journal(path, service).get("request-1") == found.invocation
    assert service.sends == 1

    with pytest.raises(InvocationConflictError):
        await after.submit(call(text="different intent"))
    with pytest.raises(InvocationConflictError):
        await journal(path, service, service_id="different owner").recover("request-1")
    with pytest.raises(InvocationConflictError):
        await journal(path, service, subject_id="different caller").recover("request-1")
    assert service.queries == 2


@pytest.mark.parametrize("case", ["absent", "missing_history", "duplicate", "incomplete_page"])
async def test_unproven_outcome_remains_unknown(tmp_path: Path, case: str) -> None:
    service = Service()
    client = journal(tmp_path / "journal.sqlite", service)
    await client.submit(call())
    service.tasks = pb.ListTasksResponse()
    if case != "absent":
        task = service.tasks.tasks.add(id="first", context_id="context")
        if case != "missing_history":
            task.history.append(call().message)
        if case == "duplicate":
            service.tasks.tasks.add(id="second", context_id="context", history=[call().message])
        if case == "incomplete_page":
            service.tasks.next_page_token = "page-2"
    result = await client.recover("request-1")
    assert result.invocation.acknowledgement == "unknown"
    assert result.task is None
    assert service.sends == service.queries == 1


@pytest.mark.parametrize("case", ["lost", "wrong_task", "wrong_context", "offline"])
async def test_cancel_reconciles_only_original_task(tmp_path: Path, case: str) -> None:
    class Owner(Service):
        cancellations = 0

        async def cancel_task(self, request):
            assert request.id == "real" and request.tenant == "team"
            self.cancellations += 1
            if case == "lost":
                self.tasks.tasks[0].status.state = pb.TASK_STATE_CANCELED
                raise httpx.ReadError("receipt lost")
            if case == "offline":
                raise httpx.ReadError("connection lost")
            return pb.Task(
                id="other" if case == "wrong_task" else "real",
                context_id="other" if case == "wrong_context" else "context",
                status=pb.TaskStatus(state=pb.TASK_STATE_CANCELED),
            )

        async def get_task(self, request):
            assert request.id == "real" and request.tenant == "team"
            if self.cancellations and case == "offline":
                raise httpx.ReadError("owner unavailable")
            return await super().get_task(request)

    service = Owner()
    path = tmp_path / "journal.sqlite"
    client = A2ACallJournal(
        path, cast(Client, service), service_id="owner", subject_id="caller", tenant="team"
    )
    await client.submit(call())
    service.tasks = pb.ListTasksResponse()
    assert (await client.cancel("request-1")).task is None
    assert service.cancellations == 0
    with pytest.raises(InvocationConflictError):
        await journal(path, service).cancel("request-1")
    task = service.tasks.tasks.add(id="real", context_id="context", history=[call().message])
    task.status.state = pb.TASK_STATE_INPUT_REQUIRED
    result = await client.cancel("request-1")
    if case == "offline":
        assert result.task is None
    else:
        assert result.task == task
        if case == "lost":
            assert result.task.status.state == pb.TASK_STATE_CANCELED
            assert (await client.cancel("request-1")).task == task
        else:
            assert result.task.status.state == pb.TASK_STATE_INPUT_REQUIRED
    assert service.sends == service.cancellations == 1


async def test_followup_resolves_only_its_own_message(tmp_path: Path) -> None:
    service = Service()
    client = journal(tmp_path / "journal.sqlite", service)
    followup = call("answer")
    followup.message.task_id = "task"
    await client.submit(followup)
    task = pb.Task(id="task", context_id="context", history=[call().message])
    service.tasks = pb.ListTasksResponse(tasks=[task])
    assert (await client.recover("answer")).invocation.acknowledgement == "unknown"
    from agentanycast.cli.tasks import _history

    def recorded():
        return _history(tmp_path / "journal.sqlite", "owner", "caller", "", None)["calls"]

    assert recorded() == [{"messageId": "answer", "taskId": "task", "acknowledgement": "unknown"}]
    service.tasks.tasks[0].history.append(followup.message)
    assert (await client.recover("answer")).invocation.acknowledgement == "task"
    assert recorded() == [{"messageId": "answer", "taskId": "task", "acknowledgement": "task"}]
    assert service.sends == 1 and service.queries == 2


async def test_direct_reply_records_acknowledgement_and_context(tmp_path: Path) -> None:
    service = Service()
    client = journal(tmp_path / "journal.sqlite", service)
    initial = call()
    initial.message.ClearField("context_id")
    service.reply = pb.StreamResponse(
        message=pb.Message(message_id="response", context_id="server")
    )
    result = await client.submit(initial)
    from agentanycast.cli.tasks import _history

    assert _history(tmp_path / "journal.sqlite", "owner", "caller", "", None)["calls"] == [
        {"messageId": "request-1", "taskId": "", "acknowledgement": "message"}
    ]
    assert result.message == service.reply.message
    assert result.invocation.acknowledgement == "message"
    assert result.invocation.context_id == "server"
    assert (await client.recover("request-1")).invocation == result.invocation
    assert service.sends == 1 and service.queries == 0


async def test_retry_requires_opt_in_and_a_matching_unknown_attempt(tmp_path: Path) -> None:
    service = Service()
    path = tmp_path / "journal.sqlite"
    original = journal(path, service)
    await original.submit(call())
    with pytest.raises(ValueError, match="must be enabled"):
        await original.retry_idempotent(call())
    reopened = A2ACallJournal(
        path,
        cast(Client, service),
        service_id="owner",
        subject_id="caller",
        allow_idempotent_retry=True,
    )
    with pytest.raises(InvocationConflictError, match="different request"):
        await reopened.retry_idempotent(call(text="different intent"))
    with pytest.raises(KeyError):
        await reopened.retry_idempotent(call(message_id="untracked"))
    service.reply = pb.StreamResponse(task=pb.Task(id="known", context_id="context"))
    result = await reopened.retry_idempotent(call())
    assert result.task is not None and result.task.id == "known"
    assert (await reopened.retry_idempotent(call())).invocation == result.invocation
    assert service.sends == 2


async def test_history_offline_scope_and_stable_pages(tmp_path: Path) -> None:
    import json

    from click.testing import CliRunner

    from agentanycast.cli.tasks import task

    path = tmp_path / "calls?#.sqlite"
    service = Service()
    runner = CliRunner()
    options = ["--service", "owner", "--subject", "caller", "--journal", str(path)]
    env = {
        "AGENTANYCAST_A2A_URL": None,
        "AGENTANYCAST_A2A_TOKEN": None,
        "AGENTANYCAST_A2A_TENANT": None,
    }

    def history(*args: str):
        return runner.invoke(task, ["history", *options, *args], env=env)

    assert history().exit_code != 0 and not path.exists()
    local = journal(path, service)
    for i in range(52):
        await local.submit(call(str(i)))
    await journal(path, service, "other").submit(call("other-service"))
    await journal(path, service, subject_id="other").submit(call("other-user"))
    tenant = A2ACallJournal(
        path, cast(Client, service), service_id="owner", subject_id="caller", tenant="private"
    )
    await tenant.submit(call("other-tenant"))
    initial = path.read_bytes()
    first = json.loads(history().output)
    assert first["localOnly"] and first["nextBefore"] == "2"
    assert first["calls"] == [
        {"messageId": str(i), "taskId": "", "acknowledgement": "unknown"} for i in range(51, 1, -1)
    ]
    for cursor in ("other-service", "other-user", "other-tenant", "absent"):
        assert history("--before", cursor).exit_code != 0
    assert path.read_bytes() == initial
    await local.submit(call("latest"))
    page = json.loads(history("--before", first["nextBefore"]).output)
    assert page["nextBefore"] is None
    assert [r["messageId"] for r in page["calls"]] == ["1", "0"]
    assert service.sends == 56 and service.queries == 0
    assert runner.invoke(task, ["show", "0", *options], env=env).exit_code == 2
