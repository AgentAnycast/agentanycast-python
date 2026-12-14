from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest

pytest.importorskip("a2a")

from a2a.auth.user import User  # noqa: E402
from a2a.plugins import ServerRequest  # noqa: E402
from a2a.server.context import ServerCallContext  # noqa: E402
from a2a.types import a2a_pb2 as pb  # noqa: E402
from a2a.utils.errors import InternalError, InvalidParamsError, TaskNotFoundError  # noqa: E402

from agentanycast import a2a_receipts  # noqa: E402
from agentanycast.a2a_receipts import A2ASubmissionReceipts, AuthorizedIntent  # noqa: E402


class SignedIn(User):
    def __init__(self, name: str = "subject"):
        self._name = name

    @property
    def is_authenticated(self) -> bool:
        return True

    @property
    def user_name(self) -> str:
        return self._name


class Application:
    executions = 0
    authorised = 0
    version = "v1"
    constraint = "test-data"
    denied = False
    results_available = True

    async def authorize(self, params, context):
        self.authorised += 1
        if self.denied:
            raise InvalidParamsError("grant revoked")
        return AuthorizedIntent(
            context.user.user_name,
            context.tenant,
            "diagnose",
            self.version,
            {"data": self.constraint},
        )

    async def execute(self):
        self.executions += 1
        return pb.Task(id="task", context_id="project")

    async def lookup(self, query, context):
        assert query.id == "task"
        assert context.user.user_name == "subject"
        if self.results_available:
            return pb.Task(
                id="task", context_id="project", status=pb.TaskStatus(state=pb.TASK_STATE_COMPLETED)
            )
        return None

    def receipts(self, path: Path):
        return A2ASubmissionReceipts(
            path,
            service_id="owner",
            authorize=self.authorize,
            get_task=self.lookup,
            retry_window_seconds=30,
        )


def send(text: str = "Run a diagnosis") -> ServerRequest:
    return ServerRequest(
        "send_message",
        pb.SendMessageRequest(
            message=pb.Message(
                message_id="call-1",
                context_id="project",
                role=pb.ROLE_USER,
                parts=[pb.Part(text=text)],
            )
        ),
        ServerCallContext(user=SignedIn()),
    )


async def test_restart_reuses_task_and_checks_current_authorization(tmp_path: Path) -> None:
    app = Application()
    path = tmp_path / "receipts.sqlite"
    first = await app.receipts(path).wrap_server_call(send(), app.execute)
    replay = send()
    replay.payload.configuration.history_length = 4
    replay.payload.configuration.return_immediately = True
    result = await app.receipts(path).wrap_server_call(replay, app.execute)
    assert first.id == result.id == "task"
    assert result.status.state == pb.TASK_STATE_COMPLETED
    app.denied = True
    with pytest.raises(InvalidParamsError, match="grant revoked"):
        await app.receipts(path).wrap_server_call(send(), app.execute)
    app.denied = False
    app.results_available = False
    with pytest.raises(TaskNotFoundError):
        await app.receipts(path).wrap_server_call(send(), app.execute)
    assert app.executions == 1 and app.authorised == 4


@pytest.mark.parametrize("change", ["content", "contract", "constraint"])
async def test_same_id_with_different_effective_intent_is_rejected(tmp_path, change) -> None:
    app = Application()
    guard = app.receipts(tmp_path / "receipts.sqlite")
    await guard.wrap_server_call(send(), app.execute)
    retry = send("Run something else") if change == "content" else send()
    if change == "contract":
        app.version = "v2"
    if change == "constraint":
        app.constraint = "private-data"
    with pytest.raises(InvalidParamsError, match="different intent"):
        await guard.wrap_server_call(retry, app.execute)
    assert app.executions == 1


async def test_concurrent_duplicate_and_lost_execution_remain_pending(tmp_path: Path) -> None:
    app = Application()
    path = tmp_path / "receipts.sqlite"
    started = asyncio.Event()

    async def interrupted():
        await app.execute()
        started.set()
        await asyncio.Future()

    original = asyncio.create_task(app.receipts(path).wrap_server_call(send(), interrupted))
    try:
        await started.wait()
        with pytest.raises(InternalError, match="outcome is unknown"):
            await app.receipts(path).wrap_server_call(send(), app.execute)
    finally:
        original.cancel()
        with pytest.raises(asyncio.CancelledError):
            await original
    with pytest.raises(InternalError, match="outcome is unknown"):
        await app.receipts(path).wrap_server_call(send(), app.execute)
    assert app.executions == 1


async def test_expiration_removes_task_mapping_but_prevents_reexecution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = Application()
    now = 100.0
    monkeypatch.setattr(a2a_receipts, "time", lambda: now)
    path = tmp_path / "receipts.sqlite"
    await app.receipts(path).wrap_server_call(send(), app.execute)
    now += 30
    assert app.receipts(path).expire() == 1
    with sqlite3.connect(path) as conn:
        assert conn.execute(
            "SELECT state, digest, task_id, context_id FROM a2a_receipts"
        ).fetchall() == [("expired", None, None, None)]
    with pytest.raises(InvalidParamsError, match="retry window"):
        await app.receipts(path).wrap_server_call(send(), app.execute)
    assert app.executions == 1


async def test_receipt_isolation_by_authenticated_subject(tmp_path: Path) -> None:
    app = Application()
    guard = app.receipts(tmp_path / "receipts.sqlite")
    first = await guard.wrap_server_call(send(), app.execute)
    other = send()
    other.context = ServerCallContext(user=SignedIn("different-subject"))

    async def execute_for_other():
        app.executions += 1
        return pb.Task(id="different-task", context_id="project")

    second = await guard.wrap_server_call(other, execute_for_other)
    assert first.id == "task"
    assert second.id == "different-task"
    assert app.executions == app.authorised == 2
