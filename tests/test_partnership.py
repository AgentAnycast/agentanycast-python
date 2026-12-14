"""S7 tests. No network or business task API needed."""

import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest
from click.testing import CliRunner

from agentanycast.cli.main import cli
from agentanycast.partnership import Partnership, Provider

IDS = dict(service="downstream", trust="ca1", subject="release", tenant="org", capability="check")
TERMS = dict(
    purpose="compat",
    input="digests",
    output="counts",
    limit=2,
    unit="checks",
    receipt=True,
    contact="owner",
    version="v1",
)


@pytest.fixture()
def peers(tmp_path):
    tmp_path.chmod(0o700)
    p = Provider(tmp_path / "source")
    c = Partnership(tmp_path / "journal", IDS, p.current)
    return p, c


def issue(p, **options):
    return p.publish(IDS, TERMS, int(time.time()) + 120, **options)


def accept(c, ref):
    review = c.check(ref)["review"]
    return c.check(ref, action="accept", expected=review)


def test_c49_c58(peers):
    p, c = peers
    ref = issue(p, manual=True)
    assert c.check(ref)["by"] == "provider"
    p.decide(ref, "approve")
    assert accept(c, ref)["state"] == "linked"
    second = Partnership(c.path, IDS, p.current).check(ref)
    assert second["state"] == "linked" and second["work"] == "approval"


def test_c50(peers):
    p, c = peers
    ref = issue(p)
    assert c.check("https://invalid.example/") == {"state": "verify"}
    assert Partnership(c.path, {}, p.current).check(ref) == {"state": "verify"}


@pytest.mark.parametrize("field", ["subject", "tenant", "trust", "service"])
def test_c51_c57(peers, field):
    p, c = peers
    ref = issue(p)
    other = Partnership(c.path, dict(IDS, **{field: "someone"}), p.current)
    assert other.check(ref) == {"state": "denied" if field in ("tenant", "subject") else "verify"}


def test_c52(peers, monkeypatch):
    p, c = peers
    ref = issue(p)
    accept(c, ref)
    with monkeypatch.context() as m:
        now = time.time()
        m.setattr(time, "time", lambda: now + 200)
        assert c.check(ref) == {"state": "denied"}
    p.decide(ref, "withdraw")
    assert c.check(ref) == {"state": "denied"}
    with pytest.raises(ValueError):
        p.decide(ref, "approve")


def test_c53(peers):
    p, c = peers
    ref = issue(p)
    review = c.check(ref)["review"]
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: c.check(ref, action="accept", expected=review), range(8)))
    assert all(r["state"] == "linked" and r["terms"]["limit"] == 2 for r in results)
    assert {r["binding"] for r in results} == {c.check(ref)["binding"]}
    with closing(sqlite3.connect(c.path)) as db:
        assert db.execute("SELECT count(*) FROM links").fetchone()[0] == 1


def test_c54(peers):
    p, c = peers
    ref = p.publish(IDS, dict(TERMS, limit=1), int(time.time()) + 60)
    view = c.check(ref, requested=TERMS)
    assert view["state"] == "negotiate" and view["changes"] == {"limit": [2, 1]}
    assert c.check(ref, action="accept", expected="stale", requested=TERMS)["state"] == "refresh"
    assert (
        c.check(ref, action="decline", expected=view["review"], requested=TERMS)["state"] == "ended"
    )
    assert c.check(ref, action="accept", expected=view["review"]) == {"state": "denied"}


def test_c55(peers):
    p, c = peers
    ref = p.publish(IDS, dict(TERMS, receipt=False), int(time.time()) + 60)
    assert accept(c, ref)["state"] == "limited"


def test_c56(peers):
    p, c = peers
    ref = issue(p)
    original = accept(c, ref)["binding"]
    assert c.check(ref, action="pause")["state"] == "paused"
    assert c.check(ref, action="accept", expected=original)["state"] == "refresh"
    assert c.check(ref)["state"] == "approval"
    assert accept(c, ref)["binding"] != original
    new = issue(p, previous=ref)
    assert c.check(ref) == {"state": "denied"}
    assert c.check(new)["state"] == "approval"
    accept(c, new)
    p.path.unlink()
    assert c.check(new)["state"] == "unknown"
    assert c.check(new, action="end")["state"] == "ended"
    assert c.check(new) == {"state": "denied"}


def test_cli(peers, tmp_path):
    p, c = peers

    def run(cfg, *args):
        path = tmp_path / "config"
        path.write_text(json.dumps(dict(source=str(p.path), identity=IDS, **cfg)))
        path.chmod(0o600)
        result = CliRunner().invoke(
            cli, ["partner", *args], env={"AGENTANYCAST_PARTNER_CONFIG": str(path)}
        )
        assert result.exit_code == 0, result.output
        return json.loads(result.output)

    owner = dict(role="provider", terms=TERMS, expires=int(time.time()) + 60)
    caller = dict(role="caller", journal=str(c.path))
    ref = run(owner, "publish")["ref"]
    review = run(caller, "inspect", "--ref", ref)["review"]
    assert run(caller, "accept", "--ref", ref, "--review", review)["state"] == "linked"
    run(owner, "withdraw", "--ref", ref)
    assert run(caller, "inspect", "--ref", ref) == {"state": "denied"}


def test_directory_only_reports_approved_candidates():
    from agentanycast.partnership import candidates

    need = dict(subject="release", tenant="org", capability="check", output="counts")
    entry = dict(identity=IDS, terms=TERMS, verified=True)
    assert not candidates([], **need)
    assert not candidates(
        [
            dict(entry, verified=False),
            dict(entry, terms=dict(TERMS, output="logs")),
            dict(entry, identity=dict(IDS, tenant="elsewhere")),
        ],
        **need,
    )
    found = candidates([entry, dict(entry, identity=dict(IDS, service="second"))], **need)
    assert [item["service"] for item in found] == ["downstream", "second"]
    assert all(item["next"] == "verify" for item in found)
