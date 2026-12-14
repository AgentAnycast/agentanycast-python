"""One host-owned work record shared by cooperating local assistants.

An optional local observation retains only a state and time alongside operation
metadata. Current task content always requires authentication at the original service.
Never infer a task by similarity or replay a send.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from time import time, time_ns
from typing import Any, cast
from uuid import uuid4

from a2a.client import Client
from a2a.types import a2a_pb2 as pb
from a2a.utils.constants import TERMINAL_TASK_STATES
from google.protobuf.json_format import MessageToDict

from agentanycast.continuity import Continuity
from agentanycast.delegation import KEY, fingerprint, receipt, valid_grant


class WorkError(Exception):
    """A safe, operator-facing reason for refusing a handoff."""


def digest(*values: str) -> str:
    return sha256(json.dumps(values, ensure_ascii=True).encode()).hexdigest()


class Work:
    """Coordinate one delegation on a single trusted local filesystem."""

    def __init__(
        self,
        path: Path,
        client: Client | None,
        *,
        service: str,
        subject: str,
        endpoint: str,
        tenant: str = "",
        coordinated: bool = False,
        previous: Path | None = None,
        local_summary: bool = False,
        trust: str = "",
        identity_mode: str = "unverified",
        grant: str = "",
        continuity: Continuity | None = None,
    ) -> None:
        if not path.is_absolute() or path.is_symlink() or not all((service, subject, endpoint)):
            raise WorkError("Use a private absolute work path and a configured service identity.")
        self.path = path
        self._client = client
        self.local_summary = local_summary
        self.identity_mode = identity_mode
        self.scope = digest("work-v1", service, subject, tenant, endpoint)
        if trust or identity_mode != "unverified":
            self.scope = digest("work-bound-v1", self.scope, trust, identity_mode)
        self.grant = grant
        if grant:
            if not valid_grant(grant):
                raise WorkError("Invalid owner grant reference.")
            # An old client, or a host without this grant, must never bypass owner checks.
            self.scope = digest(KEY, self.scope, grant)
        self.continuity = continuity
        if continuity is not None:
            if continuity.principal != dict(
                subject=subject, tenant=tenant, service=service, scope=self.scope
            ):
                raise WorkError("Check the host assignment and original service.")
            self.scope = digest("intent-bound-v1", self.scope, continuity.binding)
        self.tenant = tenant
        self.coordinated = coordinated
        self.previous = (
            Work(
                previous,
                client,
                service=service,
                subject=subject,
                endpoint=endpoint,
                tenant=tenant,
                trust=trust,
                identity_mode=identity_mode,
                grant=grant,
            )
            if previous is not None
            else None
        )

    @property
    def client(self) -> Client:
        if self._client is None:
            raise WorkError("A live client is required for this operation.")
        return self._client

    def _open(self, *, read_only: bool = False) -> sqlite3.Connection:
        if (
            self.path.is_symlink()
            or not self.path.is_file()
            or self.path.stat().st_mode & 0o077
            or self.path.stat().st_nlink != 1
        ):
            raise WorkError("Missing or non-private work record. Check the original workspace.")
        mode = "ro" if read_only else "rw"
        db = sqlite3.connect(self.path.as_uri() + "?mode=" + mode, uri=True)
        db.row_factory = sqlite3.Row
        return db

    def _intent(self, action: str, mid: str, text: str) -> str:
        return fingerprint(mid, text) if self.grant else digest(action, text)

    def reference(self) -> dict[str, Any]:
        """Local support reference only. The operator controls disclosure to the owner."""
        with closing(self._open(read_only=True)) as db:
            db.execute("BEGIN")
            row = self._binding(db)
            op = db.execute(
                "SELECT mid, action FROM operations ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            if not op:
                raise WorkError("Missing operation. Contact the original owner.")
            return {
                "source": "local",
                "live": False,
                "actions": [],
                "contextId": row["context"],
                "taskId": row["task"] or None,
                "messageId": op["mid"] if op["action"] != "cancel" else None,
                "lastAttempt": op["action"],
                "lastAttemptEvidence": "unknown",
                "next": "Ask the original owner to reconcile. Do not resubmit.",
            }

    def _reserve(
        self,
        action: str,
        text: str,
        revision: str,
        previous: str,
        question: str | None = None,
        *,
        recheck_of: str = "",
    ) -> str:
        # Commit before sending. A crash after this point must leave the
        # operation unresolved until the owner confirms it, never retry it.
        mid = str(uuid4())
        if action == "start":
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError as exc:
                raise WorkError(
                    "Work already exists. Check status instead of starting again."
                ) from exc
            os.close(fd)
        with closing(self._open()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if action == "start":
                db.execute(
                    "CREATE TABLE work_v1(scope TEXT, context TEXT, task TEXT, recheck_of TEXT)"
                )
                db.execute(
                    "INSERT INTO work_v1 VALUES(?,?,?,?)",
                    (self.scope, str(uuid4()), "", recheck_of),
                )
                db.execute("""CREATE TABLE operations(
                    mid TEXT PRIMARY KEY, action TEXT, revision TEXT UNIQUE,
                    intent TEXT, question TEXT UNIQUE)""")
            else:
                self._binding(db)
                last = db.execute(
                    "SELECT mid FROM operations ORDER BY rowid DESC LIMIT 1"
                ).fetchone()
                if not last or last["mid"] != previous:
                    raise WorkError("Another assistant acted first. Refresh status.")
            try:
                db.execute(
                    "INSERT INTO operations VALUES (?,?,?,?,?)",
                    (mid, action, revision, self._intent(action, mid, text), question),
                )
            except sqlite3.IntegrityError as exc:
                raise WorkError("Already attempted. Refresh status.") from exc
        return mid

    def _binding(self, db: sqlite3.Connection) -> sqlite3.Row:
        rows = db.execute("SELECT * FROM work_v1").fetchall()
        if len(rows) != 1 or rows[0]["scope"] != self.scope:
            raise WorkError("Work scope mismatch. Restore the original endpoint and account.")
        return cast(sqlite3.Row, rows[0])

    def _identity(self) -> dict[str, str]:
        if self.identity_mode == "service":
            return {
                "identityMode": "service",
                "identityNotice": "共享服务身份 / Shared service identity",
            }
        return {"identityMode": self.identity_mode}

    def local(self) -> dict[str, Any]:
        """Local metadata only. Never expose a revision, task content or write capability."""
        if not self.local_summary:
            raise WorkError("Local summary disabled by host.")
        with closing(self._open(read_only=True)) as db:
            db.execute("BEGIN")
            binding = self._binding(db)
            last = db.execute("SELECT * FROM operations ORDER BY rowid DESC LIMIT 1").fetchone()
            if last is None or last["action"] not in {"start", "answer", "cancel"}:
                raise WorkError("Incomplete work record. Check with the owner.")
            result: dict[str, Any] = {
                **self._identity(),
                "source": "local",
                "live": False,
                "actions": [],
                "lastAttempt": last["action"],
                "lastVerified": None,
                "lastAttemptEvidence": "unknown",
                "next": "Authenticate and check work status. Do not resubmit.",
            }
            # Earlier versions do not have an observation table. A local reservation
            # alone never implies the service accepted an operation.
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='work_observation'"
            ).fetchone():
                row = db.execute(
                    "SELECT * FROM work_observation WHERE slot=1 AND task=? AND context=?",
                    (binding["task"], binding["context"]),
                ).fetchone()
                if row:
                    if (
                        type(row["checked"]) is not int
                        or row["checked"] <= 0
                        or row["state"] not in pb.TaskState.values()
                    ):
                        raise WorkError("Invalid observation. Verify with the original service.")
                    if row["mid"] == last["mid"]:
                        if last["action"] != "cancel":
                            result["lastAttemptEvidence"] = (
                                "owner-receipt" if self.grant else "seen-in-history"
                            )
                        elif row["state"] == pb.TASK_STATE_CANCELED:
                            result["lastAttemptEvidence"] = "canceled-state-observed"
                    result["lastVerified"] = {
                        "source": "GetTask",
                        "atUnixMs": row["checked"] // 1_000_000,
                        "state": pb.TaskState.Name(row["state"]),
                        "predatesLastAttempt": row["mid"] != last["mid"],
                    }
            return result

    async def _read(self) -> tuple[pb.Task, sqlite3.Row]:
        task, last, evidence = await self._observe(allow_partial=False)
        if evidence.get("ownerEffect") == "unknown":
            raise WorkError("Check the original effect with the owner before any recheck.")
        return task, last

    async def _observe(self, *, allow_partial: bool) -> tuple[pb.Task, sqlite3.Row, dict[str, Any]]:
        with closing(self._open()) as db:
            db.execute("BEGIN")
            binding = self._binding(db)
            ops = db.execute("SELECT * FROM operations ORDER BY rowid").fetchall()
        if not ops or ops[0]["action"] != "start":
            raise WorkError("Incomplete work record. Check with the owner.")
        context = binding["context"]
        task_id = binding["task"]
        pinned = bool(task_id)
        if not task_id:
            listed = await self.client.list_tasks(
                pb.ListTasksRequest(context_id=context, tenant=self.tenant, history_length=0)
            )
            if (
                listed.next_page_token
                or listed.total_size not in (0, 1)
                or len(listed.tasks) != 1
                or listed.tasks[0].context_id != context
            ):
                raise WorkError(
                    "No unique task confirmed. Use work reference with the owner. Never resubmit."
                )
            task_id = listed.tasks[0].id
        if not task_id:
            raise WorkError("Missing original task identifier.")
        started = time_ns()
        task = await self.client.get_task(
            pb.GetTaskRequest(id=task_id, tenant=self.tenant, history_length=50)
        )
        if task.id != task_id or task.context_id != context:
            raise WorkError("The original task could not be verified.")
        if not task.status.state or task.status.state not in pb.TaskState.values():
            raise WorkError("Invalid task state. Check the original service.")
        user = [m for m in task.history if m.role == pb.ROLE_USER]
        sent = [op for op in ops if op["action"] != "cancel"]
        # A service may cap history. Only an exact suffix is consistent with
        # this profile. Never ignore a conflicting visible message or actor.
        if len(user) > len(sent) or any(
            m.message_id != op["mid"]
            or (m.task_id and m.task_id != task_id)
            or (m.context_id and m.context_id != context)
            or len(m.parts) != 1
            or not m.parts[0].HasField("text")
            or (self.grant and "\0" in m.parts[0].text)
            or self._intent(op["action"], op["mid"], m.parts[0].text) != op["intent"]
            for m, op in zip(user, sent[len(sent) - len(user) :], strict=True)
        ):
            raise WorkError("History changed. Use work reference with the original owner.")
        evidence: dict[str, Any] = {"source": "GetTask", "link": "history"}
        if self.grant:
            try:
                terms = receipt(
                    MessageToDict(task.metadata).get(KEY), self.grant, task.id, context, sent
                )
            except ValueError as exc:
                raise WorkError(
                    "Receipt unconfirmed. Use work reference with the owner. Do not resubmit."
                ) from exc
            evidence.update(link="owner-receipt", **terms)
        elif len(user) < len(sent):
            # A unique ListTasks hit alone cannot establish this association.
            # A pinned acknowledgement plus a fresh scoped GetTask can support
            # displaying a snapshot, never attributing an effect or writing.
            if not pinned or not allow_partial:
                raise WorkError(
                    "History incomplete. Use work reference with the owner. Do not resubmit."
                )
            evidence.update(link="task-only", lastAttemptEvidence="unknown")
            return task, ops[-1], evidence
        self._pin(context, task_id)
        if self.local_summary:
            self._remember(task, ops[-1]["mid"], started)
        return task, ops[-1], evidence

    def _remember(self, task: pb.Task, mid: str, started: int) -> None:
        # A slower, older query must not overwrite a newer observation or
        # associate a pre-answer snapshot with a concurrent operation.
        if task.status.state not in pb.TaskState.values():
            return
        checked = time_ns()
        with closing(self._open()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            binding = self._binding(db)
            if binding["task"] != task.id or binding["context"] != task.context_id:
                raise WorkError("Conflicting task identity.")
            last = db.execute("SELECT mid FROM operations ORDER BY rowid DESC LIMIT 1").fetchone()
            if not last or last["mid"] != mid:
                return
            db.execute("""CREATE TABLE IF NOT EXISTS work_observation(
                slot INTEGER PRIMARY KEY, task TEXT, context TEXT, mid TEXT,
                state INTEGER, started INTEGER, checked INTEGER)""")
            db.execute(
                """INSERT INTO work_observation VALUES(1,?,?,?,?,?,?)
                ON CONFLICT(slot) DO UPDATE SET
                task=excluded.task, context=excluded.context, mid=excluded.mid,
                state=excluded.state, started=excluded.started, checked=excluded.checked
                WHERE excluded.started >= work_observation.started""",
                (task.id, task.context_id, mid, task.status.state, started, checked),
            )

    def _pin(self, context: str, task_id: str) -> None:
        with closing(self._open()) as db, db:
            db.execute(
                "UPDATE work_v1 SET task=? WHERE scope=? AND context=? AND task=''",
                (task_id, self.scope, context),
            )
            row = self._binding(db)
            if row["context"] != context or row["task"] != task_id:
                raise WorkError("Conflicting task identity.")

    def _view(self, task: pb.Task, last: sqlite3.Row, evidence: dict[str, Any]) -> dict[str, Any]:
        revision = sha256(task.SerializeToString(deterministic=True)).hexdigest()
        task.ClearField("history")
        if self.grant:
            task.ClearField("metadata")
        out: dict[str, Any] = {
            **self._identity(),
            "task": MessageToDict(task),
            "evidence": evidence,
            "actions": ["status"],
        }
        with closing(self._open()) as db:
            parent = self._binding(db)["recheck_of"]
            answered = db.execute(
                "SELECT 1 FROM operations WHERE question=?", (task.status.message.message_id,)
            ).fetchone()
        if parent:
            out["recheckOf"] = parent
        if evidence["link"] == "task-only":
            out["next"] = (
                "Read-only task snapshot. Confirm the last action with the owner. Do not resubmit."
            )
            return out
        if self.grant and (
            time() >= evidence["validUntil"]
            or not evidence["answer"]
            or not evidence["remaining"]
            or evidence["ownerEffect"] == "unknown"
        ):
            out["next"] = (
                "Read-only. Check the original grant, result and remaining budget with the owner."
            )
            return out
        out["revision"] = revision
        if last["action"] == "cancel":
            out["cancellation"] = (
                "confirmed"
                if task.status.state == pb.TASK_STATE_CANCELED
                else "not_canceled"
                if task.status.state in TERMINAL_TASK_STATES
                else "unconfirmed"
            )
        elif self.coordinated and task.status.state not in TERMINAL_TASK_STATES:
            if not self.grant:
                out["actions"].append("cancel")
            if (
                task.status.state == pb.TASK_STATE_INPUT_REQUIRED
                and task.status.message.message_id
                and not answered
                and "\0" not in task.status.message.message_id
                and task.status.message.role == pb.ROLE_AGENT
                and task.status.message.task_id in ("", task.id)
                and task.status.message.context_id in ("", task.context_id)
                and len(task.status.message.parts) == 1
                and task.status.message.parts[0].text.strip()
            ):
                out["actions"].append("answer")
        return out

    async def run(self, action: str, *, text: str = "", revision: str = "") -> dict[str, Any]:
        if self._client is None:
            raise WorkError("A live client is required for this operation.")
        if action not in {"start", "status", "answer", "cancel"}:
            raise WorkError("Unsupported operation.")
        if (action in {"answer", "cancel"}) != bool(revision):
            raise WorkError("Only answer and cancel require a confirmed revision.")
        if (action in {"start", "answer"}) != bool(text.strip()):
            raise WorkError("Supply nonempty text for start and answer only.")
        if self.grant and "\0" in text:
            raise WorkError("NUL in delegation text.")
        question = None
        if action == "start":
            parent = ""
            if self.previous is not None:
                original, _ = await self.previous._read()
                if original.status.state not in TERMINAL_TASK_STATES:
                    raise WorkError("Check the original work before starting a new investigation.")
                parent = original.id

            def initial() -> str:
                return self._reserve(action, text, "", "", recheck_of=parent)

            try:
                mid = (
                    self.continuity.commit({"actions": ["start"]}, action, text, initial)
                    if self.continuity
                    else initial()
                )
            except ValueError as exc:
                raise WorkError("Check current approval before starting work.") from exc
            with closing(self._open()) as db:
                context = self._binding(db)["context"]
            task_id = ""
        else:
            task, last, evidence = await self._observe(allow_partial=action == "status")
            view = self._view(task, last, evidence)
            if action == "status":
                return self.continuity.project(view) if self.continuity else view
            if (
                not self.coordinated
                or action not in view["actions"]
                or revision != view["revision"]
            ):
                raise WorkError(
                    "Read-only or stale work. Refresh status and confirm the current question."
                )
            question = task.status.message.message_id if action == "answer" else None

            def follow_up() -> str:
                return self._reserve(action, text, revision, last["mid"], question)

            try:
                mid = (
                    self.continuity.commit(view, action, text, follow_up)
                    if self.continuity
                    else follow_up()
                )
            except ValueError as exc:
                raise WorkError("Work changed or permission unavailable. Refresh status.") from exc
            context, task_id = task.context_id, task.id
        if action == "cancel":
            await self.client.cancel_task(pb.CancelTaskRequest(id=task_id, tenant=self.tenant))
        else:
            request = pb.SendMessageRequest(
                tenant=self.tenant,
                message=pb.Message(
                    message_id=mid,
                    task_id=task_id,
                    context_id=context,
                    role=pb.ROLE_USER,
                    parts=[pb.Part(text=text)],
                ),
            )
            if self.grant:
                request.metadata.update({KEY: {"grant": self.grant, "questionId": question or ""}})
            async for event in self.client.send_message(request):
                if (
                    not event.HasField("task")
                    or not event.task.id
                    or event.task.context_id != context
                ):
                    raise WorkError("No matching task acknowledgement. Do not resubmit.")
                self._pin(context, event.task.id)
        task, last, evidence = await self._observe(allow_partial=True)
        result = self._view(task, last, evidence)
        return self.continuity.project(result) if self.continuity else result
