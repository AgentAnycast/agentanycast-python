"""Durable receipts for an application's non-streaming A2A submissions."""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Awaitable, Callable, Mapping
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from time import time
from typing import Any, cast

from a2a.plugins import ServerPlugin
from a2a.plugins.types import ServerRequest
from a2a.server.context import ServerCallContext
from a2a.types import a2a_pb2 as pb
from a2a.utils.errors import (
    InternalError,
    InvalidParamsError,
    TaskNotFoundError,
    UnsupportedOperationError,
)
from a2a.utils.task import validate_history_length


@dataclass(frozen=True)
class AuthorizedIntent:
    """Effective intent and authenticated scope returned by the owner policy."""

    subject_id: str
    tenant: str
    capability_id: str
    contract_version: str
    constraints: Mapping[str, str]


class A2ASubmissionReceipts(ServerPlugin):
    """Protect an A2A service with a durable receipt for each submission.

    Install on the owner service and use its task store and authorization policy.
    The authorizer runs on every submission, including replays. It must verify
    the authenticated subject, tenant, and the requested contract and constraints.
    The lookup callback must enforce the application's current task access rules.

    Use one stable service identity and one shared receipt database across all
    processes serving that identity. Keep expired receipt keys when restoring.
    """

    name = "agentanycast-submission-receipts"

    def __init__(
        self,
        path: str | Path,
        *,
        service_id: str,
        authorize: Callable[
            [pb.SendMessageRequest, ServerCallContext], Awaitable[AuthorizedIntent]
        ],
        get_task: Callable[[pb.GetTaskRequest, ServerCallContext], Awaitable[pb.Task | None]],
        retry_window_seconds: int,
    ) -> None:
        if not service_id or retry_window_seconds <= 0:
            raise ValueError("service_id and a positive retry window are required")
        self._path = Path(path).resolve()
        self._service_id = service_id
        self._authorize = authorize
        self._get_task = get_task
        self._retry_window = retry_window_seconds
        os.close(os.open(self._path, os.O_CREAT | os.O_WRONLY, 0o600))
        with closing(self._connect()) as database, database:
            database.executescript(
                """
                CREATE TABLE IF NOT EXISTS a2a_receipts (
                    key TEXT PRIMARY KEY,
                    digest TEXT,
                    retry_until REAL NOT NULL,
                    state TEXT NOT NULL DEFAULT 'pending',
                    task_id TEXT,
                    context_id TEXT
                );
                CREATE INDEX IF NOT EXISTS a2a_receipts_expiry
                    ON a2a_receipts(retry_until) WHERE state <> 'expired';
                """
            )

    def _connect(self) -> sqlite3.Connection:
        database = sqlite3.connect(self._path)
        database.row_factory = sqlite3.Row
        return database

    @staticmethod
    def _digest(parts: object) -> str:
        return sha256(json.dumps(parts, separators=(",", ":"), sort_keys=True).encode()).hexdigest()

    def _request_digest(self, params: pb.SendMessageRequest, intent: AuthorizedIntent) -> str:
        effective = pb.SendMessageRequest()
        effective.CopyFrom(params)
        effective.tenant = intent.tenant
        # Changing response history or switching to polling does not change
        # the work being accepted. Other configuration may affect execution.
        effective.configuration.ClearField("history_length")
        effective.configuration.ClearField("return_immediately")
        if not effective.configuration.ListFields():
            effective.ClearField("configuration")
        return self._digest(
            [
                intent.capability_id,
                intent.contract_version,
                dict(intent.constraints),
                effective.SerializeToString(deterministic=True).hex(),
            ]
        )

    async def wrap_server_call(
        self, request: ServerRequest, call: Callable[[], Awaitable[Any]]
    ) -> Any:
        if request.method == "send_message_streaming":
            raise UnsupportedOperationError(
                "This receipt policy supports non-streaming submissions"
            )
        if request.method != "send_message":
            return await call()
        params = cast(pb.SendMessageRequest, request.payload)
        context = request.context
        if not params.message.message_id or not context.user.is_authenticated:
            raise InvalidParamsError("An authenticated caller and message ID are required")
        validate_history_length(params.configuration)
        intent = await self._authorize(params, context)
        if (
            not intent.subject_id
            or not intent.capability_id
            or not intent.contract_version
            or intent.tenant != context.tenant
            or (params.tenant and params.tenant != intent.tenant)
        ):
            raise InvalidParamsError("The authenticated scope and execution intent must match")
        key = self._digest(
            [self._service_id, intent.subject_id, intent.tenant, params.message.message_id]
        )
        digest = self._request_digest(params, intent)
        created, receipt = self._reserve(key, digest)
        if not created:
            return await self._replay(receipt, digest, params, context)

        # The reserved receipt is committed before invoking the application.
        # If execution disconnects or raises, keeping the reservation avoids a
        # second dispatch while the original outcome is still uncertain.
        result = await call()
        if isinstance(result, pb.Task) and result.id:
            self._acknowledge(key, "task", result.id, result.context_id)
        elif isinstance(result, pb.Message):
            self._acknowledge(key, "message", "", result.context_id)
        else:
            raise InternalError("Submission completed without a usable A2A reference")
        return result

    def _reserve(self, key: str, digest: str) -> tuple[bool, sqlite3.Row]:
        with closing(self._connect()) as database, database:
            created = database.execute(
                "INSERT INTO a2a_receipts (key, digest, retry_until) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO NOTHING",
                (key, digest, time() + self._retry_window),
            ).rowcount
            self._expire_receipts(database, time(), key)
            row = database.execute("SELECT * FROM a2a_receipts WHERE key = ?", (key,)).fetchone()
        return bool(created), cast(sqlite3.Row, row)

    async def _replay(
        self,
        receipt: sqlite3.Row,
        digest: str,
        params: pb.SendMessageRequest,
        context: ServerCallContext,
    ) -> pb.Task:
        if receipt["state"] == "expired" or receipt["retry_until"] <= time():
            raise InvalidParamsError("The retry window for this message has expired")
        if receipt["digest"] != digest:
            raise InvalidParamsError("This message ID was already used with a different intent")
        if receipt["state"] == "message":
            raise UnsupportedOperationError("The original direct message was acknowledged")
        if receipt["state"] != "task":
            raise InternalError("Original submission outcome is unknown")

        query = pb.GetTaskRequest(id=receipt["task_id"], tenant=context.tenant)
        if params.configuration.HasField("history_length"):
            query.history_length = params.configuration.history_length
        task = await self._get_task(query, context)
        if task is None:
            raise TaskNotFoundError("The accepted task is no longer available")
        if task.id != receipt["task_id"] or task.context_id != receipt["context_id"]:
            raise InternalError("Authoritative task does not match the submission receipt")
        return task

    def _acknowledge(self, key: str, state: str, task_id: str, context_id: str) -> None:
        with closing(self._connect()) as database, database:
            changed = database.execute(
                "UPDATE a2a_receipts SET state = ?, task_id = ?, context_id = ? "
                "WHERE key = ? AND state = 'pending' AND retry_until > ?",
                (state, task_id, context_id, key, time()),
            ).rowcount
        if not changed:
            raise InternalError("Could not commit an acknowledgement within the retry window")

    def expire(self) -> int:
        """Clear expired mappings while retaining keys that prevent re-dispatch."""
        with closing(self._connect()) as database, database:
            return self._expire_receipts(database, time(), None)

    @staticmethod
    def _expire_receipts(database: sqlite3.Connection, now: float, key: str | None) -> int:
        condition = "key = ? AND retry_until <= ?" if key is not None else "retry_until <= ?"
        params = (key, now) if key is not None else (now,)
        return database.execute(
            "UPDATE a2a_receipts SET state = 'expired', digest = NULL, "
            "task_id = NULL, context_id = NULL WHERE state <> 'expired' AND " + condition,
            params,
        ).rowcount
