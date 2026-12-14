"""Host-owned, versioned intent for one delegation.

Only the host writes ticket and approval records. The assistant is given a projection.
A remote status cannot override a changed goal. A local approval never overrides
owner permissions. Each approval is for exactly one identified operation.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

from agentanycast.partnership import Partnership, Provider, Record, digest, private_db


def issue_view(issue: Record, mapping: Record) -> Record:
    """Read-only projection from an Issues API response and trusted project fields.

    Never infer approvals, policies or identity from Markdown or a comment.
    The host must refresh the issue and its mapped fields together.
    """
    if (
        issue.get("node_id") != mapping.get("id")
        or not issue.get("node_id")
        or not issue.get("updated_at")
        or issue["updated_at"] != mapping.get("revision")
        or issue.get("state") not in {"open", "closed"}
    ):
        raise ValueError("Refresh issue mapping")
    return dict(mapping, closed=issue["state"] == "closed")


def write_record(path: Path, kind: str, record: Record, *, previous: str = "") -> None:
    """Host-side CAS adapter for the local fixture. Not exposed as a model tool."""
    if kind not in {"ticket", "permit", "assignment"}:
        raise ValueError("Unknown source")
    with closing(private_db(path, create=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS facts(
            kind TEXT PRIMARY KEY, revision TEXT, body TEXT)""")
        db.execute("""CREATE TABLE IF NOT EXISTS versions(
            kind TEXT, revision TEXT, PRIMARY KEY(kind,revision))""")
        db.execute("""CREATE TABLE IF NOT EXISTS claims(
            permit TEXT PRIMARY KEY, operation TEXT UNIQUE, action TEXT, checked INTEGER,
            cost INTEGER, unit TEXT)""")
        old = db.execute("SELECT revision FROM facts WHERE kind=?", (kind,)).fetchone()
        revision = record.get("revision")
        if (
            not isinstance(revision, str)
            or not revision
            or (kind == "assignment" and old)
            or (old[0] if old else "") != previous
        ):
            raise ValueError("Refresh host record")
        db.execute("INSERT INTO versions VALUES (?,?)", (kind, revision))
        db.execute(
            "INSERT OR REPLACE INTO facts VALUES (?,?,?)", (kind, revision, json.dumps(record))
        )


def freeze_restore(path: Path) -> None:
    """Called before reopening restored state. Never clears claims or pending operations."""
    with closing(private_db(path, create=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS restoring(reason TEXT)")
        db.execute("INSERT INTO restoring VALUES('restore')")


def finish_restore(path: Path, operations: list[str], *, revision: str) -> None:
    """Trusted operator confirms ordered original business records. Retire stale permission."""
    with closing(private_db(path, create=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        expected = [r[0] for r in db.execute("SELECT operation FROM claims ORDER BY rowid")]
        if (
            not operations
            or operations != expected
            or read(db, "ticket").get("revision") != revision
            or not db.execute("SELECT 1 FROM restoring").fetchone()
        ):
            raise ValueError("Use original records to reconcile all operations")
        db.execute("DELETE FROM facts WHERE kind='permit'")
        db.execute("DELETE FROM restoring")


def read(db: sqlite3.Connection, kind: str) -> Record:
    row = db.execute("SELECT body FROM facts WHERE kind=?", (kind,)).fetchone()
    return json.loads(row[0]) if row else {}


class Continuity:
    """A private local authority per assignment, never a caller-supplied path."""

    def __init__(self, path: Path, principal: Record, tools: set[str]):
        self.path = path
        self.principal = principal.copy()
        self.tools = frozenset(tools)
        with closing(private_db(path)) as db:
            assignment = read(db, "assignment")
        if (
            assignment.get("principal") != principal
            or not principal.get("subject")
            or not principal.get("service")
        ):
            raise ValueError("Check host identity")
        if not all(
            isinstance(assignment.get(k), str) and assignment[k].strip()
            for k in ("id", "delegation", "submitted", "purpose", "revision")
        ):
            raise ValueError("Check assignment")
        budget = assignment.get("budget", {})
        if not isinstance(budget, dict) or any(
            type(v) is not int or v < 0 for v in budget.values()
        ):
            raise ValueError("Invalid assignment budget")
        self.binding = digest(assignment)
        self.assignment = assignment

    def plan(
        self,
        status: Record,
        *,
        action: str = "answer",
        text: str | None = None,
        db: sqlite3.Connection | None = None,
    ) -> Record:
        if db is None:
            with closing(private_db(self.path)) as source:
                source.execute("BEGIN")
                return self.plan(status, action=action, text=text, db=source)
        if read(db, "assignment") != self.assignment:
            return {"plan": "denied", "reason": "assignment"}
        now = int(time.time())
        ticket = read(db, "ticket")
        permit = read(db, "permit")
        task = status.get("task", {})
        state = task.get("status", {}).get("state", "unconfirmed")
        context: dict[str, Any] = dict(
            checked=now, service=self.principal["service"], remote=state, source="workspace"
        )

        def result(plan: str, reason: str, who: str = "host") -> Record:
            return dict(context, plan=plan, reason=reason, by=who)

        if (
            db.execute("SELECT 1 FROM sqlite_master WHERE name='restoring'").fetchone()
            and db.execute("SELECT 1 FROM restoring").fetchone()
        ):
            return result("unknown", "reconcile-restore", "operator")
        if ticket.get("id") != self.assignment["id"] or ticket.get("current") is not True:
            return result("unknown", "current-work")
        if not all(
            isinstance(ticket.get(k), str) and ticket[k].strip()
            for k in ("purpose", "target", "decision", "approver", "revision", "acceptance")
        ):
            return result("unknown", "incomplete-work")
        context.update(
            {k: ticket[k] for k in ("purpose", "target", "decision", "revision", "acceptance")}
        )
        context["original"] = self.assignment["submitted"]
        context["work"] = self.assignment["id"]
        context["delegation"] = self.assignment["delegation"]
        context["approvalOwner"] = ticket["approver"]
        context["changed"] = ticket["target"] != context["original"]
        context["deadline"] = ticket.get("deadline")
        owner = ticket["approver"]
        if "deadline" in ticket and (
            type(ticket["deadline"]) is not int or now >= ticket["deadline"]
        ):
            return result("stop", "work-expired", owner)
        if ticket.get("closed") is True:
            return result("stop", "work-closed", owner)
        if (
            ticket["target"] != context["original"]
            or ticket["purpose"] != self.assignment["purpose"]
        ):
            return result("superseded", "subject-changed", owner)
        if ticket.get("endOnQuestion") is True:
            if state == "TASK_STATE_INPUT_REQUIRED":
                return result("finish", "question-observed", owner)
            if action != "start":
                return result("unknown", "awaiting-question", "provider")
        if permit.get("binding") != self.binding:
            return result("approval", "current-approval", owner)
        context["permissionRevision"] = permit["revision"]
        if permit.get("withdrawn") is not False:
            return result("stop", "withdrawal", owner)
        if state == "TASK_STATE_COMPLETED":
            return result("review", "verify-evidence", owner)
        if state in {"TASK_STATE_CANCELED", "TASK_STATE_REJECTED", "TASK_STATE_FAILED"}:
            return result("stop", "terminal-task", owner)
        if (
            permit.get("ticket") != digest(ticket)
            or permit.get("approved") is not True
            or permit.get("action") != action
            or type(permit.get("expires")) is not int
            or permit["expires"] <= now
        ):
            return result("approval", "current-approval", owner)
        if "partner" in self.assignment:
            relation = self.assignment["partner"]
            try:
                ids = relation["identity"]
                if any(ids[k] != self.principal[k] for k in ("service", "subject", "tenant")):
                    return result("denied", "partner-identity")
                live = Provider(Path(relation["source"]))
                check = Partnership(Path(relation["journal"]), ids, live.current).check(
                    relation["ref"]
                )
                if (
                    check["state"] != "linked"
                    or check["binding"] != relation["binding"]
                    or digest(check["terms"]) != relation["terms"]
                ):
                    return result("approval", "partner-changed", owner)
                if (
                    permit.get("unit") != check["terms"]["unit"]
                    or type(permit.get("cost")) is not int
                    or permit["cost"] > check["terms"]["limit"]
                ):
                    return result("blocked", "partner-limit", "provider")
            except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
                return result("unknown", "current-partner")
        if action == "start" and db.execute("SELECT 1 FROM claims").fetchone():
            return result("unknown", "reconcile", "provider")
        if action not in self.tools or action not in status.get("actions", []):
            return result("read", "current-actions", "operator")
        if action != "start" and (
            not status.get("revision") or permit.get("remote") != status["revision"]
        ):
            return result("refresh", "remote-change", owner)
        if action not in {"answer", "cancel", "start"}:
            return result("blocked", "unsupported")
        cost, limit = permit.get("cost"), permit.get("remaining")
        if type(cost) is not int or type(limit) is not int or cost < 0 or limit < cost:
            return result("blocked", "local-budget", owner)
        unit = permit.get("unit", "checks")
        if (
            not isinstance(unit, str)
            or not unit
            or ("budget" in self.assignment and unit not in self.assignment["budget"])
        ):
            return result("blocked", "budget-unit", owner)
        spent = db.execute(
            "SELECT coalesce(sum(cost),0) FROM claims WHERE unit=?", (unit,)
        ).fetchone()[0]
        ceiling = self.assignment.get("budget", {}).get(unit)
        if "partner" in self.assignment:
            ceiling = (
                check["terms"]["limit"]
                if ceiling is None
                else min(ceiling, check["terms"]["limit"])
            )
        if ceiling is not None and (type(ceiling) is not int or spent + cost > ceiling):
            return result("blocked", "cumulative-budget", owner)
        context.update(unit=unit, reserved=spent)
        remaining = status.get("evidence", {}).get("remaining")
        if remaining is not None and (type(remaining) is not int or cost > remaining):
            return result("blocked", "service-budget", "provider")
        if not isinstance(permit.get("input"), str) or (
            text is not None and digest({"text": text}) != permit["input"]
        ):
            return result("blocked", "disclosure", owner)
        if db.execute("SELECT 1 FROM claims WHERE permit=?", (permit["revision"],)).fetchone():
            return result("unknown", "reconcile", "provider")
        context.update(cost=cost, remaining=limit, expires=permit["expires"])
        return result(action, "current-approval", "caller")

    def project(self, status: Record) -> Record:
        """Preserve the remote revision for the host. Never advertise an unapproved tool."""
        status = dict(status)
        with closing(private_db(self.path)) as source:
            source.execute("BEGIN")
            action = "cancel" if read(source, "permit").get("action") == "cancel" else "answer"
            decision = self.plan(status, action=action, db=source)
        status["continuation"] = decision
        status["next"] = {
            "answer": "Confirm the approved reply to the current question.",
            "cancel": "Confirm the separate cancellation request.",
            "superseded": "Keep the original result. Request approval for the new target.",
            "approval": "Request current approval from the named decision owner.",
            "refresh": "Review the changed question before answering.",
            "stop": "Stop local action. Check the original service for any work in flight.",
            "finish": "End this local check. Do not infer that the remote task stopped.",
            "review": "Verify the evidence against the current decision before adopting.",
            "read": "Read only. Check current service and host permissions.",
            "denied": "Verify the authorized identity before continuing.",
            "blocked": "Resolve the scope or budget constraint before acting.",
        }.get(decision["plan"], "Reconcile the original work and current records. Do not resend.")
        status["actions"] = ["status"] + ([action] if decision["plan"] == action else [])
        return status

    def commit(self, status: Record, action: str, text: str, reserve: Callable[[], str]) -> str:
        # Host edits serialize with the last decision. A crash before the second commit
        # leaves the Work journal pending, so no second send is permitted.
        with closing(private_db(self.path, create=True)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            decision = self.plan(status, action=action, text=text, db=db)
            if decision["plan"] != action:
                raise ValueError("Refresh the current assignment and approval")
            mid = reserve()
            db.execute(
                "INSERT INTO claims VALUES (?,?,?,?,?,?)",
                (
                    decision["permissionRevision"],
                    mid,
                    action,
                    decision["checked"],
                    decision["cost"],
                    decision["unit"],
                ),
            )
            return mid
