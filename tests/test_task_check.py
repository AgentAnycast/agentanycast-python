"""The read-only preflight must not create state or disclose task bodies."""

import json
from pathlib import Path

import httpx
import pytest
from click.testing import CliRunner

from agentanycast.cli import tasks


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("ok", None),
        ("offline", "unreachable"),
        ("401", "authentication"),
        ("403", "permission"),
        ("404", "route"),
        ("307", "http"),
        ("wrong-id", "protocol"),
        ("bad-body", "protocol"),
        ("-32009", "version"),
        ("-32601", "unsupported"),
        ("-32004", "unsupported"),
    ],
)
def test_check(
    case: str, expected: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "http://127.0.0.1:8080/a2a"
    journal = tmp_path / "absent" / "calls.db"
    seen = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.url == url and request.headers["a2a-version"] == "1.0"
        assert request.headers["authorization"] == "Bearer only-for-test"
        body = json.loads(request.content)
        assert body["method"] == "ListTasks" and body["params"]["tenant"] == "demo"
        assert body["params"]["pageSize"] == 1 and body["params"]["contextId"]
        if case == "offline":
            raise httpx.ConnectError("only-for-test")
        if case.isdigit():
            return httpx.Response(int(case), text="only-for-test", headers={"Location": "/other"})
        if case == "bad-body":
            return httpx.Response(200, text="only-for-test")
        payload = (
            {"error": {"code": int(case), "message": "only-for-test"}}
            if case.startswith("-")
            else {"result": {"tasks": [{"id": "only-for-test"}]}}
        )
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": "wrong" if case == "wrong-id" else body["id"], **payload},
        )

    original = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(handle), **kw)
    )
    result = CliRunner().invoke(
        tasks.task,
        [
            "check",
            "--service",
            "svc",
            "--subject",
            "user",
            "--tenant",
            "demo",
            "--endpoint",
            url,
            "--journal",
            str(journal),
        ],
        env={"AGENTANYCAST_A2A_TOKEN": "only-for-test"},
    )
    assert len(seen) == 1 and not journal.parent.exists()
    assert result.exit_code == int(expected is not None), result.output
    assert "only-for-test" not in result.output
    data = json.loads(result.output)
    assert data.get("kind") == expected
    if not expected:
        assert data["tested"] == ["ListTasks"]
