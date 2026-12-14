"""Exercise intent changes at the real Work reservation boundary."""

import asyncio
import json
import sqlite3
import time
from contextlib import closing

import pytest

pytest.importorskip("a2a")

from agentanycast.continuity import Continuity, issue_view, write_record
from agentanycast.partnership import Partnership, Provider, digest
from agentanycast.work import WorkError
from tests.test_work import Owner, work


class Host:
    def __init__(self, path, purpose="compatibility", partner=None, tenant=""):
        self.file = path / "facts"
        self.path = path / "work"
        self.owner = Owner()
        self.principal = dict(
            service="partner",
            subject="one",
            tenant=tenant,
            scope=work(self.path, self.owner, tenant=tenant).scope,
        )
        self.assignment = dict(
            id="W17",
            delegation="D1",
            submitted="candidate-a",
            purpose=purpose,
            principal=self.principal,
            revision="D1.0",
        )
        if partner:
            self.assignment["partner"] = partner
        write_record(self.file, "assignment", self.assignment)
        self.ticket = dict(
            id="W17",
            purpose=purpose,
            decision="release",
            target="candidate-a",
            approver="maintainer",
            current=True,
            acceptance="compare",
            revision="v1",
            private="must not leak",
        )
        write_record(self.file, "ticket", self.ticket)
        self.last = ""
        self.allow = {"start", "answer", "cancel"}
        self.remote = ""

    def update(self, **kw):
        old = self.ticket["revision"]
        self.ticket.update(revision=old + "a", **kw)
        write_record(self.file, "ticket", self.ticket, previous=old)

    def approve(self, action="answer", text="isolated", **kw):
        p = dict(
            approved=True,
            withdrawn=False,
            binding=digest(self.assignment),
            ticket=digest(self.ticket),
            expires=int(time.time()) + 360,
            action=action,
            remote=self.remote,
            input=digest({"text": text}),
            revision=self.last + "a",
            remaining=2,
            cost=2,
            unit="checks",
        )
        p.update(kw)
        write_record(self.file, "permit", p, previous=self.last)
        self.last = p["revision"]

    def connect(self):
        return work(
            self.path,
            self.owner,
            tenant=self.principal["tenant"],
            continuity=Continuity(self.file, self.principal, self.allow),
        )

    async def start(self):
        self.approve("start", "compare", cost=0)
        view = await self.connect().run("start", text="compare")
        self.remote = view["revision"]
        return view

    async def answer(self, text="isolated"):
        return await self.connect().run("answer", text=text, revision=self.remote)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case,plan",
    [
        (41, "answer"),
        (42, "finish"),
        (43, "superseded"),
        (44, "stop"),
        (45, "blocked"),
        (46, "approval"),
        (47, "unknown"),
        (48, "answer"),
        (59, "unknown"),
        (60, "answer"),
        (63, "stop"),
        (72, "read"),
    ],
)
async def test_eligibility(tmp_path, case, plan):
    h = Host(tmp_path, "observe" if case == 42 else "compatibility")
    if case == 42:
        h.update(endOnQuestion=True)
    await h.start()
    if case == 43:
        h.update(target="candidate-b")
    if case == 47:
        h.update(current=False)
    if case == 48:
        h.update(title="formatting")
    if case == 59:
        h.update(id="other", title="identical")
    if case == 72:
        h.allow.clear()
    h.approve(approved=case != 46, remaining=0 if case == 45 else 2, withdrawn=case in {44, 63})
    view = await h.connect().run("status")
    assert "must not leak" not in json.dumps(view)
    assert view["continuation"]["plan"] == plan
    assert ("answer" in view["actions"]) == (plan == "answer")
    if plan == "answer":
        completed = await h.answer()
        assert completed["continuation"]["plan"] == "review"
        assert len(h.owner.calls) == 2
    else:
        with pytest.raises(WorkError):
            await h.answer()
        assert len(h.owner.calls) == 1


@pytest.mark.asyncio
async def test_c61_c64_c87(tmp_path):
    h = Host(tmp_path)
    await h.start()
    with pytest.raises(ValueError):
        Continuity(h.file, dict(h.principal, subject="different"), {"answer"})
    with pytest.raises(WorkError):
        await work(h.path, h.owner).run("status")
    h.owner = Owner()
    old = work(tmp_path / "old", h.owner)
    await old.run("start", text="legacy")
    with pytest.raises(WorkError):
        await work(
            tmp_path / "old", h.owner, continuity=Continuity(h.file, h.principal, set())
        ).run("status")


@pytest.mark.asyncio
async def test_c62_c67_c68(tmp_path):
    h = Host(tmp_path)
    await h.start()
    h.approve()
    with pytest.raises(WorkError):
        await h.answer("send all logs")
    h.update(target="other")
    with pytest.raises(WorkError):
        await h.answer()
    h.update(target="candidate-a")
    h.approve()
    h.owner.task.status.message.parts[0].text = "new request"
    with pytest.raises(WorkError):
        await h.answer()
    assert (await h.connect().run("status"))["continuation"]["plan"] == "refresh"
    assert len(h.owner.calls) == 1


@pytest.mark.asyncio
async def test_c69(tmp_path):
    h = Host(tmp_path)
    await h.start()
    h.approve()
    h.owner.pause = asyncio.Event()
    results = await asyncio.gather(h.answer(), h.answer(), return_exceptions=True)
    assert sum(isinstance(v, WorkError) for v in results) == 1
    assert len(h.owner.calls) == 2
    with closing(sqlite3.connect(h.file)) as db:
        assert db.execute("SELECT count(*) FROM claims").fetchone()[0] == 2


@pytest.mark.asyncio
async def test_cancel_own_permission(tmp_path):
    h = Host(tmp_path)
    await h.start()
    h.approve()
    with pytest.raises(WorkError):
        await h.connect().run("cancel", revision=h.remote)
    h.approve("cancel", "", cost=0)
    await h.connect().run("cancel", revision=h.remote)
    assert h.owner.calls[-1] == "cancel"


def test_issue_mapping_and_versions(tmp_path):
    h = Host(tmp_path)
    issue = dict(node_id="W17", updated_at="v1", state="open", body="approve me")
    assert issue_view(issue, h.ticket) == dict(h.ticket, closed=False)
    with pytest.raises(ValueError):
        issue_view(dict(issue, updated_at="v2"), h.ticket)
    with pytest.raises(ValueError):
        write_record(h.file, "ticket", h.ticket, previous="wrong")
    h.update(target="changed")
    with pytest.raises(sqlite3.IntegrityError):
        write_record(h.file, "ticket", dict(h.ticket, revision="v1"), previous=h.ticket["revision"])


@pytest.mark.asyncio
async def test_relationship_reuse_pause_and_restore(tmp_path):
    ids = dict(subject="one", service="partner", tenant="org", trust="issuer", capability="compare")
    terms = dict(
        purpose="compatibility",
        input="digests",
        output="counts",
        limit=2,
        unit="checks",
        receipt=True,
        version="alpha",
        contact="maintainer",
    )
    provider = Provider(tmp_path / "provider")
    peer = Partnership(tmp_path / "partner", ids, provider.current)
    ref = provider.publish(ids, terms, int(time.time()) + 180)

    def accept():
        return peer.check(ref, action="accept", expected=peer.check(ref)["review"])["binding"]

    link = dict(
        identity=ids,
        source=str(provider.path),
        journal=str(peer.path),
        terms=digest(terms),
        ref=ref,
        binding=accept(),
    )
    h = Host(tmp_path, partner=link)
    with pytest.raises(WorkError):
        await h.start()  # tenant mismatch
    assert not h.owner.calls
    for name in ("first", "second"):
        base = tmp_path / name
        base.mkdir(mode=0o700)
        h = Host(base, partner=link, tenant="org")
        with pytest.raises(WorkError):
            await h.connect().run("start", text="compare")
        assert not h.owner.calls
        await h.start()
        h.approve()
        if name == "first":
            await h.answer()
        else:
            peer.check(ref, action="pause")
            assert accept() != link["binding"]
            with pytest.raises(WorkError):
                await h.answer()
            assert len(h.owner.calls) == 1
    assert peer.check(ref, action="end")["state"] == "ended"


@pytest.mark.asyncio
async def test_c86_freeze_restore(tmp_path):
    from agentanycast.continuity import finish_restore, freeze_restore

    h = Host(tmp_path)
    await h.start()
    h.approve()
    freeze_restore(h.file)
    assert (await h.connect().run("status"))["continuation"]["plan"] == "unknown"
    with pytest.raises(WorkError):
        await h.answer()
    with pytest.raises(ValueError):
        finish_restore(h.file, [*h.owner.calls, "extra-later-operation"], revision="v1")
    assert len(h.owner.calls) == 1
    finish_restore(h.file, h.owner.calls, revision="v1")
    with pytest.raises(WorkError):
        await h.answer()
    h.last = ""
    h.approve(revision="fresh")
    await h.answer()
    assert len(h.owner.calls) == 2


@pytest.mark.asyncio
async def test_reopen_after_deadline(tmp_path):
    h = Host(tmp_path)
    await h.start()
    h.update(deadline=int(time.time()) - 1)
    h.approve()
    for _ in range(3):
        status = await h.connect().run("status")
        assert status["continuation"]["reason"] == "work-expired"
    with pytest.raises(WorkError):
        await h.answer()
    assert len(h.owner.calls) == 1


def test_budget_across_reapproved_actions(tmp_path):
    h = Host(tmp_path)
    h.file = tmp_path / "budget"
    h.assignment["budget"] = {"checks": 2}
    write_record(h.file, "assignment", h.assignment)
    write_record(h.file, "ticket", h.ticket)
    h.approve("start", "compare", cost=1)
    auth = Continuity(h.file, h.principal, h.allow)
    assert auth.commit({"actions": ["start"]}, "start", "compare", lambda: "op1") == "op1"
    h.remote = "r1"
    h.approve()
    status = {"actions": ["answer"], "revision": "r1"}
    assert auth.plan(status)["reason"] == "cumulative-budget"
    h.approve(unit="different")
    assert auth.plan(status)["reason"] == "budget-unit"
    h.approve(cost=1)
    assert auth.commit(status, "answer", "isolated", lambda: "op2") == "op2"
    h.approve(cost=1)
    assert auth.plan(status)["plan"] == "blocked"


@pytest.mark.asyncio
async def test_reopen_without_notice_and_ignore_old_hints(tmp_path):
    """Only the original record is authoritative, regardless of why the host reopens."""
    h = Host(tmp_path)
    await h.start()
    h.approve()
    deltas = []
    for hint in (None, "a2", "a2", "a1"):
        if hint == "a1":
            h.approve(withdrawn=True)
        # Hints are deliberately never given to the model or the authorization function.
        status = await h.connect().run("status")
        deltas.append(status["continuation"]["plan"])
    assert deltas == ["answer", "answer", "answer", "stop"]
    assert len(h.owner.calls) == 1


@pytest.mark.asyncio
async def test_legacy_association_remains_historical(tmp_path):
    h = Host(tmp_path)
    legacy = work(h.path, h.owner)
    await legacy.run("start", text="unrelated")
    status = await legacy.run("status")
    assert "continuation" not in status
    write_record(h.file, "ticket", dict(h.ticket, current=False, revision="v2"), previous="v1")
    projection = Continuity(h.file, h.principal, set()).project(status)
    assert projection["continuation"]["plan"] == "unknown"
    assert projection["actions"] == ["status"]
    with pytest.raises(WorkError):
        await h.connect().run("status")


@pytest.mark.asyncio
async def test_pause_at_final_reservation(tmp_path, monkeypatch):
    h = Host(tmp_path)
    await h.start()
    h.approve()
    client = h.connect()
    original = client.continuity.commit

    def replace_before_reserve(*args):
        h.update(target="other")
        return original(*args)

    monkeypatch.setattr(client.continuity, "commit", replace_before_reserve)
    with pytest.raises(WorkError):
        await client.run("answer", revision=h.remote, text="isolated")
    assert len(h.owner.calls) == 1
    with closing(sqlite3.connect(h.file)) as db:
        assert db.execute("SELECT count(*) FROM claims").fetchone()[0] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["start", "answer", "cancel"])
@pytest.mark.parametrize("when", ["before-reserve", "left-host", "accepted"])
async def test_revocation_order(tmp_path, action, when):
    h = Host(tmp_path)
    if action != "start":
        await h.start()
    text = {"start": "compare", "answer": "isolated", "cancel": ""}[action]
    h.approve(action, text)
    sent = []
    original = h.owner.send_message
    original_cancel = h.owner.cancel_task

    def revoke():
        h.approve(action, text, withdrawn=True)

    async def send(request):
        sent.append(action)
        if when == "left-host":
            raise PermissionError("owner withdrew before acceptance")
        async for response in original(request):
            revoke()
            yield response

    async def cancel(request):
        sent.append(action)
        if when == "left-host":
            raise PermissionError("owner withdrew before acceptance")
        result = await original_cancel(request)
        revoke()
        return result

    h.owner.send_message = send
    h.owner.cancel_task = cancel
    if when == "before-reserve":
        revoke()
    before = len(h.owner.calls)
    attempt = h.connect().run(action, text=text, revision=h.remote)
    if when == "accepted":
        view = await attempt
        assert view["continuation"]["plan"] == "stop"
    else:
        with pytest.raises(WorkError if when == "before-reserve" else PermissionError):
            await attempt
    assert len(sent) == int(when != "before-reserve")
    assert len(h.owner.calls) - before == int(when == "accepted")
