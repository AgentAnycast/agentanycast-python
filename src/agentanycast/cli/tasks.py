"""Persistent A2A JSON-RPC calls over a trusted loopback endpoint."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, uuid4, uuid5

import click
import httpx


@click.command("task")
@click.argument(
    "action",
    type=click.Choice(
        ["check", "submit", "pending", "show", "answer", "cancel", "fetch", "history"]
    ),
)
@click.argument("message_id", required=False)
@click.option("--artifact-id", help="Exact completed task artifact ID for fetch.")
@click.option("--output", type=click.Path(path_type=Path), help="New local file for fetch.")
@click.option("--max-bytes", type=click.IntRange(min=1), help="Maximum accepted size for fetch.")
@click.option("--reply-to", help="Original journal message ID for an answer.")
@click.option("--text", help="User message. Use - to read from stdin.")
@click.option("--before", help="For history, list calls older than this message ID.")
@click.option("--endpoint", envvar="AGENTANYCAST_A2A_URL")
@click.option("--service", envvar="AGENTANYCAST_A2A_SERVICE", required=True)
@click.option("--subject", envvar="AGENTANYCAST_A2A_SUBJECT", required=True)
@click.option("--tenant", default="", envvar="AGENTANYCAST_A2A_TENANT")
@click.option(
    "--journal",
    type=click.Path(path_type=Path),
    envvar="AGENTANYCAST_A2A_JOURNAL",
    default="~/.agentanycast/calls.sqlite",
    show_default=True,
)
def task(
    action: str,
    message_id: str | None,
    artifact_id: str | None,
    output: Path | None,
    max_bytes: int | None,
    reply_to: str | None,
    text: str | None,
    before: str | None,
    endpoint: str | None,
    service: str,
    subject: str,
    tenant: str,
    journal: Path,
) -> None:
    """Submit, inspect, answer, fetch from or cancel a private A2A task. Output is JSON.

    Set AGENTANYCAST_A2A_TOKEN to the current bearer token. Retain a unique
    MESSAGE_ID per submission or answer, including across interrupted calls.

    Use check to test ListTasks without submitting work or creating a journal.
    Use history offline to find a message ID in the original journal.
    It reports acknowledgements only, not current remote task states.

    For fetch, set AGENTANYCAST_ARTIFACT_URL and AGENTANYCAST_ARTIFACT_TOKEN
    separately for the authorized file endpoint.
    """
    if action == "fetch":
        if not artifact_id or output is None or max_bytes is None:
            raise click.UsageError("Fetch requires --artifact-id, --output and --max-bytes.")
    elif any(value is not None for value in (artifact_id, output, max_bytes)):
        raise click.UsageError("Use --artifact-id, --output and --max-bytes for fetch only.")
    if (action in {"pending", "history", "check"}) != (message_id is None) or message_id == "":
        raise click.UsageError(
            "Supply MESSAGE_ID for every action except check, pending and history."
        )
    if before is not None and (action != "history" or not before):
        raise click.UsageError("Use --before MESSAGE_ID for history only.")
    if (action == "answer") != bool(reply_to):
        raise click.UsageError("Use --reply-to ORIGINAL_MESSAGE_ID for answer only.")
    if (action in {"submit", "answer"}) != (text is not None):
        raise click.UsageError("Supply --text for submit and answer only.")
    if text == "-":
        text = sys.stdin.read()
    if text is not None and not text.strip():
        raise click.UsageError("Supply a nonempty message.")
    if action == "history":
        click.echo(json.dumps(_history(journal, service, subject, tenant, before)))
        return
    if not endpoint:
        raise click.UsageError("Set AGENTANYCAST_A2A_URL or --endpoint.")
    _check_endpoint(endpoint)
    token = _token("AGENTANYCAST_A2A_TOKEN")
    if action == "check":
        result = asyncio.run(_check_service(endpoint, token, tenant))
        click.echo(json.dumps(result))
        if result.get("error"):
            raise click.exceptions.Exit(1)
        return
    try:
        journal = journal.expanduser()
        journal.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        result = asyncio.run(
            _execute(
                "show" if action == "fetch" else action,
                message_id,
                reply_to,
                text,
                endpoint,
                service,
                subject,
                tenant,
                journal,
                token,
            )
        )
    except ImportError as exc:
        raise click.ClickException("Install the Python SDK with the a2a extra.") from exc
    except (OSError, sqlite3.Error) as exc:
        raise click.ClickException(f"Cannot open or update call journal: {exc}") from exc
    if action == "fetch" and not result.get("error"):
        assert artifact_id and output and max_bytes
        result = asyncio.run(_fetch(result, artifact_id, output, max_bytes))
    click.echo(json.dumps(result, ensure_ascii=False))
    if result.get("error"):
        raise click.exceptions.Exit(1)


def _history(
    journal: Path, service: str, subject: str, tenant: str, before: str | None
) -> dict[str, Any]:
    """Read existing references even when the A2A endpoint and credentials are unavailable."""
    scope = (service, subject, tenant)
    try:
        # The normal journal constructor creates missing files. A typo here must
        # never look like a valid but empty submission history.
        uri = journal.expanduser().resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            bound = ""
            args: tuple[Any, ...] = scope
            if before is not None:
                row = db.execute(
                    "SELECT rowid FROM a2a_calls WHERE service_id=? AND subject_id=? "
                    "AND tenant=? AND message_id=?",
                    (*scope, before),
                ).fetchone()
                if row is None:
                    raise click.ClickException("Unknown message ID in this journal scope.")
                bound = " AND rowid < ?"
                args = (*scope, row[0])
            rows = db.execute(
                "SELECT message_id AS messageId, task_id AS taskId, acknowledgement "
                "FROM a2a_calls WHERE service_id=? AND subject_id=? AND tenant=?"
                + bound
                + " ORDER BY rowid DESC LIMIT 51",
                args,
            ).fetchall()
    except (sqlite3.Error, OSError) as exc:
        raise click.ClickException("Cannot read the original A2A call journal.") from exc
    return {
        "localOnly": True,
        "calls": [dict(row) for row in rows[:50]],
        "nextBefore": rows[49]["messageId"] if len(rows) > 50 else None,
    }


def _check_endpoint(endpoint: str, *, tls: bool = False) -> None:
    try:
        url = httpx.URL(endpoint)
        port = url.port
    except httpx.InvalidURL as exc:
        raise click.UsageError("Invalid private HTTP endpoint.") from exc
    if (
        url.scheme != ("https" if tls else "http")
        or url.host not in {"127.0.0.1", "::1"}
        or not port
        or url.userinfo
        or url.query
        or url.fragment
    ):
        if tls:
            raise click.UsageError("Use an HTTPS loopback endpoint with an explicit port.")
        raise click.UsageError("Use an explicit loopback import such as http://127.0.0.1:8100/a2a.")


async def _check_service(endpoint: str, token: str, tenant: str) -> dict[str, Any]:
    """Probe only ListTasks. Do not forward upstream task or error bodies to the host."""
    rpc_id = str(uuid4())
    # An unused context avoids requesting the user's full inbox.
    params: dict[str, Any] = {"contextId": str(uuid4()), "pageSize": 1, "historyLength": 0}
    if tenant:
        params["tenant"] = tenant
    try:
        async with httpx.AsyncClient(timeout=8, trust_env=False, follow_redirects=False) as http:
            response = await http.post(
                endpoint,
                headers={"Authorization": f"Bearer {token}", "A2A-Version": "1.0"},
                json={"jsonrpc": "2.0", "id": rpc_id, "method": "ListTasks", "params": params},
            )
    except httpx.TransportError:
        return {"error": "Check the loopback listener or existing tunnel.", "kind": "unreachable"}
    status = response.status_code
    if status != 200:
        kind, reason = {
            401: ("authentication", "Sign in again or refresh the application token."),
            403: ("permission", "Check the service grant and task listing permission."),
            404: ("route", "Check the configured JSON-RPC path."),
        }.get(status, ("http", "Check the service and its HTTP route."))
        return {"error": reason, "kind": kind, "httpStatus": status}
    invalid = {"error": "Check the A2A JSON-RPC 1.0 binding.", "kind": "protocol"}
    try:
        body = response.json()
    except ValueError:
        return invalid
    if not isinstance(body, dict) or body.get("jsonrpc") != "2.0" or body.get("id") != rpc_id:
        return invalid
    if "error" in body:
        if not isinstance(body["error"], dict) or "result" in body:
            return invalid
        code = body["error"].get("code")
        if code == -32009:
            return {"kind": "version", "error": "Check support for A2A version 1.0."}
        if code in (-32601, -32004):
            return {
                "kind": "unsupported",
                "error": "ListTasks unavailable. Use the original service.",
            }
        return invalid
    result = body.get("result")
    if not isinstance(result, dict) or not isinstance(result.get("tasks"), list):
        return invalid
    return {"listTasks": True, "httpStatus": status, "tested": ["ListTasks"]}


def _token(name: str) -> str:
    token = os.environ.get(name, "")
    if not token or not token.isascii() or not token.isprintable() or " " in token:
        raise click.UsageError(f"Set {name} to a valid bearer token.")
    return token


async def _fetch(
    result: dict[str, Any], artifact_id: str, output: Path, max_bytes: int
) -> dict[str, Any]:
    from agentanycast.artifacts import ArtifactDownloadError, download_artifact

    failure = {"messageId": result["messageId"], "artifactId": artifact_id}
    task_data = result.get("task", {})
    if task_data.get("status", {}).get("state") != "TASK_STATE_COMPLETED":
        return {**failure, "error": "A completed task is required."}
    matches = [a for a in task_data.get("artifacts", []) if a.get("artifactId") == artifact_id]
    if len(matches) != 1:
        return {**failure, "error": "Expected exactly one matching artifact."}
    parts = matches[0].get("parts", [])
    meta = matches[0].get("metadata", {})
    size, digest = meta.get("size"), meta.get("sha256")
    if (
        type(size) not in (int, float)
        or not 0 < size <= min(max_bytes, 2**53 - 1)
        or int(size) != size
        or not isinstance(digest, str)
    ):
        return {**failure, "error": "Missing or invalid file metadata, or size exceeds limit."}
    endpoint = os.environ.get("AGENTANYCAST_ARTIFACT_URL", "")
    _check_endpoint(endpoint)
    # Never derive a credential destination from the remote task or reuse the RPC token.
    if len(parts) != 1 or parts[0].get("url") != endpoint:
        return {**failure, "error": "Expected a single URL matching AGENTANYCAST_ARTIFACT_URL."}
    token = _token("AGENTANYCAST_ARTIFACT_TOKEN")
    try:
        if output.exists() or output.is_symlink():
            raise FileExistsError
        async with httpx.AsyncClient(
            base_url=endpoint,
            headers={"Authorization": f"Bearer {token}"},
            trust_env=False,
            timeout=30,
        ) as client:
            await download_artifact(
                client,
                endpoint,
                output,
                size=int(size),
                sha256=digest,
                chunk_size=256 * 1024,
                overwrite=False,
            )
    except FileExistsError:
        return {**failure, "error": "Output already exists."}
    except (ValueError, ArtifactDownloadError) as exc:
        return {**failure, "error": str(exc)}
    except (OSError, httpx.HTTPError):
        return {**failure, "error": "Cannot retrieve or publish the artifact."}
    return {
        **failure,
        "taskId": task_data["id"],
        "output": str(output),
        "bytes": int(size),
        "sha256": digest.lower(),
    }


async def _execute(
    action: str,
    message_id: str | None,
    reply_to: str | None,
    text: str | None,
    endpoint: str,
    service: str,
    subject: str,
    tenant: str,
    journal: Path,
    token: str,
) -> dict[str, Any]:
    from a2a.client import ClientConfig, ClientFactory
    from a2a.client.errors import A2AClientError
    from a2a.types import a2a_pb2 as pb
    from a2a.utils.constants import TERMINAL_TASK_STATES
    from a2a.utils.errors import A2AError, TaskNotFoundError
    from google.protobuf.json_format import MessageToDict

    from agentanycast.a2a_recovery import A2ACallJournal, InvocationConflictError

    status = None

    async def record_status(response: httpx.Response) -> None:
        nonlocal status
        status = response.status_code

    def failure() -> dict[str, Any]:
        reason = {
            200: "verify task visibility and acknowledgement with the original service",
            401: "check or refresh the application token",
            403: "check peer pairing and application permissions",
            404: "check the imported route and task visibility",
            502: "check the remote peer, relay and upstream service",
        }.get(status or 0, "check the local listener, service and A2A binding")
        return {"error": reason, "httpStatus": status, "messageId": message_id}

    async with httpx.AsyncClient(
        headers={"Authorization": f"Bearer {token}"},
        timeout=100,
        trust_env=False,
        follow_redirects=False,
        event_hooks={"response": [record_status]},
    ) as http:
        card = pb.AgentCard(
            supported_interfaces=[
                pb.AgentInterface(url=endpoint, protocol_binding="JSONRPC", protocol_version="1.0")
            ],
            capabilities=pb.AgentCapabilities(),
        )
        client = ClientFactory(ClientConfig(httpx_client=http, streaming=False)).create(card)
        calls = A2ACallJournal(
            journal, client, service_id=service, subject_id=subject, tenant=tenant
        )
        try:
            if action == "pending":
                page = ""
                waiting: list[dict[str, Any]] = []
                messages = calls.task_messages()
                seen = set()
                while True:
                    batch = await client.list_tasks(
                        pb.ListTasksRequest(
                            tenant=tenant, status=pb.TASK_STATE_INPUT_REQUIRED, page_token=page
                        )
                    )
                    waiting.extend(
                        {
                            "replyTo": messages.get((item.id, item.context_id)),
                            "task": MessageToDict(item),
                        }
                        for item in batch.tasks
                        if item.status.state == pb.TASK_STATE_INPUT_REQUIRED
                    )
                    page = batch.next_page_token
                    if not page:
                        return {"pending": waiting}
                    if page in seen:
                        raise click.ClickException("Service repeated a task page token.")
                    seen.add(page)
            assert message_id
            if action == "cancel":
                result = await calls.cancel(message_id)
            elif action == "show":
                result = await calls.recover(message_id)
            else:
                context_id = str(
                    uuid5(NAMESPACE_URL, json.dumps([service, subject, tenant, message_id]))
                )
                task_id = ""
                if reply_to:
                    origin = await calls.recover(reply_to)
                    if origin.task is None:
                        return failure() | {"replyTo": reply_to}
                    if origin.task.status.state != pb.TASK_STATE_INPUT_REQUIRED:
                        # A repeated answer can read its journal entry after the
                        # task has advanced. Never send a new answer in this state.
                        try:
                            previous = calls.get(message_id)
                        except KeyError as exc:
                            raise click.ClickException(
                                "The original task is not awaiting input."
                            ) from exc
                        if previous.task_id != origin.task.id:
                            raise click.ClickException("Answer ID belongs to another task.")
                    task_id = origin.task.id
                    context_id = origin.task.context_id
                status = None
                result = await calls.submit(
                    pb.SendMessageRequest(
                        message=pb.Message(
                            role=pb.ROLE_USER,
                            message_id=message_id,
                            task_id=task_id,
                            context_id=context_id,
                            parts=[pb.Part(text=text)],
                        )
                    )
                )
                if result.invocation.acknowledgement == "task" and result.task is None:
                    result = await calls.recover(message_id)
        except KeyError as exc:
            raise click.ClickException("Unknown message ID in the local journal.") from exc
        except InvocationConflictError as exc:
            raise click.ClickException(str(exc)) from exc
        except TaskNotFoundError:
            return {"error": "task unavailable to this subject", "messageId": message_id}
        except (A2AClientError, A2AError, httpx.HTTPError):
            return failure()
        output: dict[str, Any] = {
            "messageId": message_id,
            "acknowledgement": result.invocation.acknowledgement,
        }
        if action == "cancel":
            if result.invocation.acknowledgement == "message":
                return {**output, "error": "direct message has no task to cancel"}
            if result.task is None:
                return failure() | output | {"cancellation": "unconfirmed"}
            if result.task.status.state == pb.TASK_STATE_CANCELED:
                output["cancellation"] = "confirmed"
            elif result.task.status.state in TERMINAL_TASK_STATES:
                output["cancellation"] = "not_canceled"
                output["error"] = "Task already ended. Inspect the returned result."
            else:
                output["cancellation"] = "unconfirmed"
                output["error"] = "Cancellation did not reach CANCELED. Inspect the returned task."
        if result.task is not None:
            return {**output, "task": MessageToDict(result.task)}
        if result.message is not None:
            return {**output, "message": MessageToDict(result.message)}
        if result.invocation.acknowledgement == "message":
            return {**output, "error": "direct reply was returned only on the original call"}
        return failure() | output
