"""Work handoff through a host-selected private record."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import ssl
import sys
from pathlib import Path
from typing import Any

import click
import httpx

from agentanycast.cli.tasks import _check_endpoint, _token


@click.command("work")
@click.argument(
    "action", type=click.Choice(["start", "status", "reference", "local", "answer", "cancel"])
)
@click.option("--revision", default="", help="Revision returned by the last status check.")
def work(action: str, revision: str) -> None:
    """Use AGENTANYCAST_WORK_FILE. Read start and answer text from stdin."""
    try:
        from agentanycast.work import WorkError
    except ImportError as exc:
        raise click.ClickException("Install the Python SDK with the a2a extra.") from exc

    if bool(revision) != (action in {"answer", "cancel"}):
        raise click.UsageError("Use --revision for answer or cancel only.")
    text = sys.stdin.read() if action in {"answer", "start"} else ""
    try:
        result = asyncio.run(_run(action, revision, text))
    except WorkError as exc:
        result = {"error": str(exc)}
    except (OSError, sqlite3.Error):
        result = {"error": "Work record unavailable. Check the private workspace. Do not resubmit."}
    click.echo(json.dumps(result, ensure_ascii=False))
    if "error" in result:
        raise click.exceptions.Exit(1)


def _trust(endpoint: str) -> tuple[ssl.SSLContext | bool, str]:
    """Bind the record to a host-provisioned service CA before sending any token."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization

    from agentanycast.work import WorkError

    path = os.getenv("AGENTANYCAST_WORK_CA")
    _check_endpoint(endpoint, tls=path is not None)
    if path is None:
        return True, ""
    try:
        if not Path(path).is_absolute():
            raise ValueError
        certs = x509.load_pem_x509_certificates(Path(path).read_bytes())
        if (
            len(certs) != 1
            or not certs[0].extensions.get_extension_for_class(x509.BasicConstraints).value.ca
        ):
            raise ValueError
        # Load exactly these bytes, without platform roots, proxies or a second file read.
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(cadata=certs[0].public_bytes(serialization.Encoding.DER))
        return context, certs[0].fingerprint(hashes.SHA256()).hex()
    except (OSError, ValueError, x509.ExtensionNotFound) as exc:
        raise WorkError("Configure one dedicated service CA in an absolute PEM path.") from exc


async def _run(action: str, revision: str, text: str) -> dict[str, Any]:
    from a2a.client import ClientConfig, ClientFactory
    from a2a.client.errors import A2AClientError
    from a2a.types import a2a_pb2 as pb
    from a2a.utils.errors import A2AError, TaskNotFoundError

    from agentanycast.work import Work, WorkError

    endpoint = os.getenv("AGENTANYCAST_A2A_URL", "")
    verify, trust = _trust(endpoint)
    mode = os.getenv("AGENTANYCAST_WORK_IDENTITY", "unverified")
    if mode not in {"service", "user", "unverified"}:
        raise WorkError("Use service, user or unverified as the configured identity mode.")
    local_summary = os.getenv("AGENTANYCAST_WORK_SUMMARY") == "local"
    grant = os.getenv("AGENTANYCAST_WORK_GRANT", "")
    if "AGENTANYCAST_WORK_GRANT" in os.environ and not grant:
        raise WorkError("Empty grant reference. Verify host configuration.")
    continuity = None
    if "AGENTANYCAST_WORK_AUTHORITY" in os.environ:
        from agentanycast.continuity import Continuity

        service = os.getenv("AGENTANYCAST_A2A_SERVICE", "")
        subject = os.getenv("AGENTANYCAST_A2A_SUBJECT", "")
        tenant = os.getenv("AGENTANYCAST_A2A_TENANT", "")
        probe = Work(
            Path(os.getenv("AGENTANYCAST_WORK_FILE", "")),
            None,
            service=service,
            subject=subject,
            tenant=tenant,
            endpoint=endpoint,
            trust=trust,
            identity_mode=mode,
            grant=grant,
        )
        try:
            tools = set(os.getenv("AGENTANYCAST_WORK_TOOLS", "").split(","))
            if "AGENTANYCAST_HOST_TOOLS" in os.environ:
                tools.intersection_update(os.environ["AGENTANYCAST_HOST_TOOLS"].split(","))
            continuity = Continuity(
                Path(os.environ["AGENTANYCAST_WORK_AUTHORITY"]),
                dict(subject=subject, service=service, tenant=tenant, scope=probe.scope),
                tools,
            )
        except ValueError as exc:
            raise WorkError("Check host assignment and current identity.") from exc
    if action in {"local", "reference"}:
        record = Work(
            Path(os.getenv("AGENTANYCAST_WORK_FILE", "")),
            None,
            service=os.getenv("AGENTANYCAST_A2A_SERVICE", ""),
            subject=os.getenv("AGENTANYCAST_A2A_SUBJECT", ""),
            tenant=os.getenv("AGENTANYCAST_A2A_TENANT", ""),
            endpoint=endpoint,
            trust=trust,
            identity_mode=mode,
            grant=grant,
            continuity=continuity,
            local_summary=local_summary,
        )
        return record.local() if action == "local" else record.reference()
    token = _token("AGENTANYCAST_A2A_TOKEN")
    # The SDK can wrap transport failures. Retain only the latest HTTP status,
    # never a response body, credential or an upstream exception string.
    status: int | None = None

    async def begin(_: httpx.Request) -> None:
        nonlocal status
        status = None

    async def received(response: httpx.Response) -> None:
        nonlocal status
        status = response.status_code

    async with httpx.AsyncClient(
        verify=verify,
        event_hooks={"request": [begin], "response": [received]},
        headers={"Authorization": f"Bearer {token}"},
        timeout=25,
        trust_env=False,
        follow_redirects=False,
    ) as http:
        card = pb.AgentCard(
            supported_interfaces=[
                pb.AgentInterface(url=endpoint, protocol_binding="JSONRPC", protocol_version="1.0")
            ],
            capabilities=pb.AgentCapabilities(),
        )
        client = ClientFactory(ClientConfig(httpx_client=http, streaming=False)).create(card)
        previous = os.getenv("AGENTANYCAST_WORK_PREVIOUS")
        current = Work(
            Path(os.getenv("AGENTANYCAST_WORK_FILE", "")),
            client,
            local_summary=local_summary,
            previous=Path(previous) if previous and action == "start" else None,
            service=os.getenv("AGENTANYCAST_A2A_SERVICE", ""),
            subject=os.getenv("AGENTANYCAST_A2A_SUBJECT", ""),
            tenant=os.getenv("AGENTANYCAST_A2A_TENANT", ""),
            endpoint=endpoint,
            trust=trust,
            identity_mode=mode,
            grant=grant,
            continuity=continuity,
            coordinated=os.getenv("AGENTANYCAST_WORK_WRITER") == "coordinated",
        )
        try:
            return await current.run(action, text=text, revision=revision)
        except TaskNotFoundError:
            return {
                "kind": "task-unavailable",
                "error": "Check task access and retention with the owner. Do not resubmit.",
            }
        except (A2AClientError, A2AError, httpx.HTTPError):
            kind, hint = {
                None: ("transport", "Check the original listener or tunnel and read work status."),
                401: ("authentication", "Sign in again as the same account and read work status."),
                403: ("permission", "Ask the owner to check the current grant."),
                404: ("route", "Check the original endpoint and task availability."),
            }.get(status, ("service", "Check the original service and work status."))
            if status is None and trust:
                hint = "Check the original listener, TLS certificate and dedicated service CA."
            return {"kind": kind, "error": hint + " Do not resubmit."}
