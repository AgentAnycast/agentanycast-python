"""Track A2A task submissions and recover their references through read operations."""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Literal, cast

import httpx
from a2a.client import Client
from a2a.client.errors import A2AClientError
from a2a.types import a2a_pb2 as pb
from a2a.utils.constants import TERMINAL_TASK_STATES
from a2a.utils.errors import TaskNotCancelableError, TaskNotFoundError

from agentanycast.exceptions import AgentAnycastError

Acknowledgement = Literal["unknown", "task", "message"]


class InvocationConflictError(AgentAnycastError):
    """The message ID was already recorded with a different scope or request."""


@dataclass(frozen=True)
class Invocation:
    message_id: str
    service_id: str
    subject_id: str
    tenant: str
    context_id: str
    task_id: str
    acknowledgement: Acknowledgement


@dataclass(frozen=True)
class InvocationResult:
    invocation: Invocation
    task: pb.Task | None = None
    message: pb.Message | None = None


class A2ACallJournal:
    """Journal calls made by one authenticated subject to a pinned A2A client.

    Use an explicitly configured non-streaming client. Service and subject IDs
    must come from trusted application configuration, including after credential
    refresh. Reuse the journal and message ID across client restarts. The journal
    saves identifiers and an intent digest before sending and keeps the request
    body, credentials and results with the application.
    """

    def __init__(
        self,
        path: str | Path,
        client: Client,
        *,
        service_id: str,
        subject_id: str,
        tenant: str = "",
        allow_idempotent_retry: bool = False,
    ) -> None:
        if not service_id or not subject_id:
            raise ValueError("service_id and subject_id are required")
        self._path = Path(path).resolve()
        self._client = client
        self._scope = (service_id, subject_id, tenant)
        self._allow_idempotent_retry = allow_idempotent_retry
        os.close(os.open(self._path, os.O_CREAT | os.O_WRONLY, 0o600))
        with closing(self._connect()) as database, database:
            database.execute(
                """
                CREATE TABLE IF NOT EXISTS a2a_calls (
                    message_id TEXT PRIMARY KEY,
                    service_id TEXT NOT NULL,
                    subject_id TEXT NOT NULL,
                    tenant TEXT NOT NULL,
                    digest TEXT NOT NULL,
                    context_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    acknowledgement TEXT NOT NULL DEFAULT 'unknown'
                )
                """
            )

    def _connect(self) -> sqlite3.Connection:
        database = sqlite3.connect(self._path)
        database.row_factory = sqlite3.Row
        return database

    def _load(self, database: sqlite3.Connection, message_id: str) -> sqlite3.Row:
        row = database.execute(
            "SELECT * FROM a2a_calls WHERE message_id = ?", (message_id,)
        ).fetchone()
        if row is None:
            raise KeyError(message_id)
        if (row["service_id"], row["subject_id"], row["tenant"]) != self._scope:
            raise InvocationConflictError("invocation belongs to another service or subject")
        return cast(sqlite3.Row, row)

    def _invocation(self, row: sqlite3.Row) -> Invocation:
        return Invocation(
            row["message_id"],
            *self._scope,
            row["context_id"],
            row["task_id"],
            cast(Acknowledgement, row["acknowledgement"]),
        )

    def get(self, message_id: str) -> Invocation:
        """Return the locally recorded state without contacting the service."""
        with closing(self._connect()) as database:
            return self._invocation(self._load(database, message_id))

    def task_messages(self) -> dict[tuple[str, str], str]:
        """Map each known task and context to its earliest acknowledged local call."""
        with closing(self._connect()) as database:
            rows = database.execute(
                """
                SELECT task_id, context_id, message_id FROM a2a_calls
                WHERE service_id = ? AND subject_id = ? AND tenant = ?
                    AND acknowledgement = 'task'
                ORDER BY rowid DESC
                """,
                self._scope,
            )
            return {(row["task_id"], row["context_id"]): row["message_id"] for row in rows}

    def _prepare(self, request: pb.SendMessageRequest) -> tuple[pb.SendMessageRequest, str]:
        outbound = pb.SendMessageRequest()
        outbound.CopyFrom(request)
        if outbound.tenant and outbound.tenant != self._scope[2]:
            raise InvocationConflictError("request tenant does not match the journal scope")
        outbound.tenant = self._scope[2]
        if not outbound.message.message_id:
            raise ValueError("set and retain the A2A message ID before submitting")
        return outbound, sha256(outbound.SerializeToString(deterministic=True)).hexdigest()

    def _checked_invocation(self, row: sqlite3.Row, digest: str) -> Invocation:
        if row["digest"] != digest:
            raise InvocationConflictError("message ID was reused with a different request")
        return self._invocation(row)

    async def submit(self, request: pb.SendMessageRequest) -> InvocationResult:
        """Send at most once from this entry point, including across restarts."""
        outbound, digest = self._prepare(request)
        message = outbound.message
        with closing(self._connect()) as database, database:
            created = database.execute(
                """
                INSERT INTO a2a_calls
                    (message_id, service_id, subject_id, tenant, digest, context_id, task_id)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(message_id) DO NOTHING
                """,
                (message.message_id, *self._scope, digest, message.context_id, message.task_id),
            ).rowcount
            record = self._checked_invocation(self._load(database, message.message_id), digest)
        if not created:
            return InvocationResult(record)
        return await self._send(outbound, record)

    async def retry_idempotent(self, request: pb.SendMessageRequest) -> InvocationResult:
        """Explicitly retry a recorded unknown call under the original service's policy.

        Enable this only for a pinned service that guarantees durable receipt
        deduplication and rejects expired attempts. The service enforces its
        retry window and current authorization.
        """
        if not self._allow_idempotent_retry:
            raise ValueError("idempotent retry must be enabled for this service")
        outbound, digest = self._prepare(request)
        with closing(self._connect()) as database:
            row = self._load(database, outbound.message.message_id)
            record = self._checked_invocation(row, digest)
        if record.acknowledgement != "unknown":
            return InvocationResult(record)
        return await self._send(outbound, record)

    async def _send(self, outbound: pb.SendMessageRequest, record: Invocation) -> InvocationResult:
        try:
            events = [event async for event in self._client.send_message(outbound)]
        except (A2AClientError, httpx.TransportError):
            return InvocationResult(self.get(record.message_id))
        if len(events) == 1:
            event = events[0]
            if event.HasField("task") and self._matches(record, event.task):
                return self._acknowledge(record, "task", task=event.task)
            if event.HasField("message") and (
                not record.context_id or record.context_id == event.message.context_id
            ):
                return self._acknowledge(record, "message", message=event.message)
        return InvocationResult(self.get(record.message_id))

    async def recover(self, message_id: str) -> InvocationResult:
        """Resolve a task from its original service, leaving ambiguous calls unknown.

        For a lost initial response, the service must preserve the provided
        context ID and expose the original message ID through task history.
        A lost follow-up response requires the follow-up ID in task history.
        """
        record = self.get(message_id)
        if record.acknowledgement == "message":
            return InvocationResult(record)
        try:
            task_id = record.task_id
            if not task_id and record.context_id:
                listed = await self._client.list_tasks(
                    pb.ListTasksRequest(
                        tenant=record.tenant,
                        context_id=record.context_id,
                        history_length=50,
                    )
                )
                candidates = [
                    task.id
                    for task in listed.tasks
                    if self._matches(record, task)
                    and any(item.message_id == message_id for item in task.history)
                ]
                if listed.next_page_token or len(candidates) != 1:
                    return InvocationResult(record)
                task_id = candidates[0]
            if not task_id:
                return InvocationResult(record)
            task = await self._client.get_task(
                pb.GetTaskRequest(
                    id=task_id,
                    tenant=record.tenant,
                    history_length=50 if record.acknowledgement == "unknown" else 0,
                )
            )
        except (A2AClientError, httpx.TransportError, TaskNotFoundError):
            return InvocationResult(record)
        if (
            task.id == task_id
            and self._matches(record, task)
            and (
                record.acknowledgement == "task"
                or any(item.message_id == message_id for item in task.history)
            )
        ):
            return self._acknowledge(record, "task", task=task)
        return InvocationResult(record)

    async def cancel(self, message_id: str) -> InvocationResult:
        """Cancel a verified task and resolve races by reading its original service.

        Only TASK_STATE_CANCELED confirms cancellation. A missing task in the
        result means its current state could not be verified. Never replay a
        cancellation or the original submission after losing the response.
        """
        current = await self.recover(message_id)
        if current.task is None or current.task.status.state in TERMINAL_TASK_STATES:
            return current
        record = current.invocation
        try:
            task = await self._client.cancel_task(
                pb.CancelTaskRequest(id=record.task_id, tenant=record.tenant)
            )
        except (TaskNotCancelableError, A2AClientError, httpx.TransportError):
            return await self.recover(message_id)
        if task is None or not self._matches(record, task):
            return await self.recover(message_id)
        if task.status.state != pb.TASK_STATE_CANCELED:
            return await self.recover(message_id)
        return InvocationResult(record, task=task)

    @staticmethod
    def _matches(record: Invocation, task: pb.Task) -> bool:
        return bool(
            task.id
            and (not record.task_id or record.task_id == task.id)
            and (not record.context_id or record.context_id == task.context_id)
        )

    def _acknowledge(
        self,
        record: Invocation,
        acknowledgement: Acknowledgement,
        *,
        task: pb.Task | None = None,
        message: pb.Message | None = None,
    ) -> InvocationResult:
        task_id = task.id if task is not None else record.task_id
        context_id = task.context_id if task is not None else record.context_id
        if message is not None and message.context_id:
            context_id = message.context_id
        with closing(self._connect()) as database, database:
            database.execute(
                """
                UPDATE a2a_calls SET acknowledgement = ?, task_id = ?, context_id = ?
                WHERE message_id = ? AND acknowledgement = 'unknown'
                """,
                (acknowledgement, task_id, context_id, record.message_id),
            )
            recorded = self._invocation(self._load(database, record.message_id))
        if (recorded.acknowledgement, recorded.task_id, recorded.context_id) != (
            acknowledgement,
            task_id,
            context_id,
        ):
            raise InvocationConflictError("the service returned conflicting outcomes for this call")
        return InvocationResult(recorded, task=task, message=message)
