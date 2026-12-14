"""CLI file retrieval from an existing authenticated task."""

import hashlib
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from click.testing import CliRunner

from agentanycast.cli import tasks

ENDPOINT = "http://127.0.0.1:8100/artifact"


@pytest.fixture
def completed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    for name, value in {
        "A2A_URL": "http://127.0.0.1:8100/a2a",
        "A2A_SERVICE": "owner/a2a",
        "A2A_SUBJECT": "alice",
        "A2A_JOURNAL": str(tmp_path / "calls"),
        "A2A_TOKEN": "rpc-only",
        "ARTIFACT_TOKEN": "file-only",
        "ARTIFACT_URL": ENDPOINT,
    }.items():
        monkeypatch.setenv("AGENTANYCAST_" + name, value)
    record: dict[str, Any] = {
        "id": "original",
        "status": {"state": "TASK_STATE_COMPLETED"},
        "artifacts": [
            {
                "artifactId": "receipt",
                "parts": [{"url": ENDPOINT}],
                "metadata": {"size": 4.0, "sha256": hashlib.sha256(b"data").hexdigest()},
            }
        ],
    }
    monkeypatch.setattr(
        tasks, "_execute", AsyncMock(return_value={"messageId": "m", "task": record})
    )
    return record


@pytest.mark.parametrize(
    "case",
    [
        "different-path",
        "different-origin",
        "duplicate",
        "missing",
        "multiple-parts",
        "too-large",
        "fractional",
        "boolean",
        "unfinished",
        "bad-hash",
        "existing",
        "missing-token",
        "not-loopback",
    ],
)
def test_fetch_rejects_before_network(
    completed: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    target = tmp_path / "file"
    item = completed["artifacts"][0]
    if case == "different-path":
        item["parts"][0]["url"] = ENDPOINT + "/elsewhere"
    elif case == "different-origin":
        item["parts"][0]["url"] = "http://127.0.0.1:8101/artifact"
    elif case == "duplicate":
        completed["artifacts"].append(item)
    elif case == "missing":
        item["artifactId"] = "another"
    elif case == "multiple-parts":
        item["parts"].append({"text": "ambiguous"})
    elif case == "too-large":
        item["metadata"]["size"] = 5
    elif case == "fractional":
        item["metadata"]["size"] = 3.5
    elif case == "boolean":
        item["metadata"]["size"] = True
    elif case == "unfinished":
        completed["status"]["state"] = "TASK_STATE_WORKING"
    elif case == "bad-hash":
        item["metadata"]["sha256"] = "wrong"
    elif case == "existing":
        target.write_bytes(b"original")
    elif case == "missing-token":
        monkeypatch.delenv("AGENTANYCAST_ARTIFACT_TOKEN")
    elif case == "not-loopback":
        item["parts"][0]["url"] = "http://example.invalid:8100/artifact"
        monkeypatch.setenv("AGENTANYCAST_ARTIFACT_URL", item["parts"][0]["url"])
    send = AsyncMock(side_effect=AssertionError("unexpected network request"))
    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    result = CliRunner().invoke(
        tasks.task,
        ["fetch", "m", "--artifact-id", "receipt", "--output", str(target), "--max-bytes", "4"],
    )
    assert result.exit_code == (2 if case in ("missing-token", "not-loopback") else 1)
    if result.exit_code == 1:
        assert json.loads(result.output)["error"]
    assert "rpc-only" not in result.output and "file-only" not in result.output
    send.assert_not_awaited()
    if case == "existing":
        assert target.read_bytes() == b"original"
    else:
        assert not target.exists()
