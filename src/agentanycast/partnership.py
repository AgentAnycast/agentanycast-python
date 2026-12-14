"""Bilateral partnership using existing trusted channels.

The host authenticates both sides. Only the provider controls its live offer.
The consumer stores its own acceptance. Neither record authorizes a task.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any
from uuid import uuid4

Record = dict[str, Any]
IDENTITY = {"service", "trust", "subject", "tenant", "capability"}
TERMS = {"purpose", "input", "output", "limit", "unit", "receipt", "contact", "version"}


def digest(value: Record) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def identifiers(data: Record, keys: set[str]) -> bool:
    return all(
        isinstance(data.get(k), str) and re.fullmatch(r"[a-zA-Z0-9_.@+-]{1,128}", data[k])
        for k in keys
    )


def valid_terms(data: Record) -> bool:
    return (
        isinstance(data, dict)
        and set(data) == TERMS
        and identifiers(data, TERMS - {"limit", "receipt"})
        and type(data["limit"]) is int
        and 0 < data["limit"] <= 1_000_000
        and type(data["receipt"]) is bool
    )


def private_db(path: Path, *, create: bool = False) -> sqlite3.Connection:
    """Use a dedicated path inside a host-controlled private directory."""
    if not path.is_absolute() or path.parent.stat().st_mode & 0o077:
        raise ValueError("Private absolute workspace required")
    if create:
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            pass
    stat = path.lstat()
    if (
        path.is_symlink()
        or not path.is_file()
        or stat.st_mode & 0o077
        or stat.st_uid != os.getuid()
        or stat.st_nlink != 1
    ):
        raise ValueError("Private host-owned record required")
    db = sqlite3.connect(path.as_uri() + ("?mode=rw" if create else "?mode=ro"), uri=True)
    db.row_factory = sqlite3.Row
    return db


class Provider:
    """Reference adapter for an owner-managed offer. One file per relationship slot."""

    def __init__(self, path: Path):
        self.path = path

    def publish(
        self,
        identity: Record,
        terms: Record,
        expires: int,
        *,
        previous: str = "",
        manual: bool = False,
    ) -> str:
        if (
            set(identity) != IDENTITY
            or not identifiers(identity, IDENTITY)
            or not valid_terms(terms)
            or type(expires) is not int
            or expires <= time.time()
        ):
            raise ValueError("Invalid offer")
        ref = uuid4().hex
        offer = dict(
            identity=identity,
            terms=terms,
            expires=expires,
            ref=ref,
            state="pending" if manual else "active",
        )
        with closing(private_db(self.path, create=True)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS proposal(id INTEGER PRIMARY KEY, body TEXT)")
            old = db.execute("SELECT body FROM proposal WHERE id=1").fetchone()
            if (json.loads(old[0])["ref"] if old else "") != previous:
                raise ValueError("Refresh current proposal")
            db.execute("INSERT OR REPLACE INTO proposal VALUES(1,?)", (json.dumps(offer),))
        return ref

    def decide(self, ref: str, action: str) -> None:
        with closing(private_db(self.path, create=True)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT body FROM proposal WHERE id=1").fetchone()
            if not row:
                raise ValueError("No proposal")
            offer = json.loads(row[0])
            if (
                ref != offer["ref"]
                or offer["state"] == "withdrawn"
                or action not in {"approve", "withdraw"}
                or (action == "approve" and offer["state"] != "pending")
            ):
                raise ValueError("Stale proposal")
            offer["state"] = "active" if action == "approve" else "withdrawn"
            db.execute("UPDATE proposal SET body=? WHERE id=1", (json.dumps(offer),))

    def current(self) -> Record:
        with closing(private_db(self.path)) as db:
            row = db.execute("SELECT body FROM proposal WHERE id=1").fetchone()
            if not row:
                raise ValueError("No proposal")
            return dict(json.loads(row[0]))


class Partnership:
    """Caller-side journal. Resolve the trusted source on every check, never from an invite."""

    def __init__(self, path: Path, identity: Record, current: Callable[[], Record]):
        self.path = path
        self.identity = identity.copy()
        self.current = current

    def check(
        self,
        ref: str,
        *,
        action: str = "inspect",
        expected: str = "",
        requested: Record | None = None,
    ) -> Record:
        if action not in {"inspect", "accept", "decline", "pause", "end"}:
            raise ValueError("Unknown decision")
        if not re.fullmatch("[a-f0-9]{32}", ref):
            return {"state": "verify"}
        if set(self.identity) != IDENTITY or not identifiers(self.identity, IDENTITY):
            return {"state": "verify"}
        if requested is not None and not valid_terms(requested):
            raise ValueError("Invalid requested terms")
        with closing(private_db(self.path, create=True)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS links(
                ref TEXT PRIMARY KEY, principal TEXT, revision TEXT,
                state TEXT, generation TEXT, request TEXT)""")
            row = db.execute("SELECT * FROM links WHERE ref=?", (ref,)).fetchone()
            principal = digest(self.identity)
            if row and (row["principal"] != principal or row["state"] == "ended"):
                return {"state": "denied"}
            # Local exit must work even if the other end is unavailable.
            if action in {"end", "pause"}:
                if not row:
                    return {"state": "denied"}
                state = "paused" if action == "pause" else "ended"
                db.execute(
                    "UPDATE links SET state=?, generation=? WHERE ref=?", (state, uuid4().hex, ref)
                )
                return {"state": state, "remote": "unconfirmed", "pending": "reconcile"}
            try:
                offer = self.current()
            except (OSError, ValueError, sqlite3.Error, TimeoutError):
                return {"state": "unknown"}
            if not isinstance(offer, dict) or set(offer) != {
                "identity",
                "terms",
                "state",
                "ref",
                "expires",
            }:
                return {"state": "verify"}
            ids = offer["identity"]
            if not isinstance(ids, dict) or set(ids) != IDENTITY or not identifiers(ids, IDENTITY):
                return {"state": "verify"}
            if any(ids[k] != self.identity[k] for k in ("subject", "tenant")):
                return {"state": "denied"}
            if ids != self.identity or not valid_terms(offer["terms"]):
                return {"state": "verify"}
            if (
                offer["ref"] != ref
                or type(offer["expires"]) is not int
                or offer["expires"] <= time.time()
                or offer["state"] not in ("pending", "active")
            ):
                return {"state": "denied"}
            terms = offer["terms"]
            revision = digest(offer)
            epoch = row["generation"] if row else ""
            review = digest(dict(revision=revision, epoch=epoch, requested=requested))
            view = dict(
                terms=terms, expires=offer["expires"], review=review, work="approval", identity=ids
            )
            if offer["state"] == "pending":
                return dict(view, state="approval", by="provider")
            if requested and requested != terms:
                differences = {
                    k: [requested[k], terms[k]] for k in TERMS if requested[k] != terms[k]
                }
                view["changes"] = differences
            linked = bool(row and row["revision"] == revision and row["state"] == "active")
            if action in {"accept", "decline"}:
                if expected != review:
                    if not (
                        linked
                        and action == "accept"
                        and row
                        and row["generation"] == expected
                        and row["request"] == digest({"terms": requested})
                    ):
                        return {"state": "refresh"}
                elif not linked or action == "decline":
                    state = "active" if action == "accept" else "ended"
                    db.execute(
                        "INSERT OR REPLACE INTO links VALUES(?,?,?,?,?,?)",
                        (ref, principal, revision, state, review, digest({"terms": requested})),
                    )
                    if state == "ended":
                        return {"state": "ended"}
                    linked = True
                    epoch = review
            if not linked:
                return dict(
                    view, state="negotiate" if "changes" in view else "approval", by="caller"
                )
            if "changes" in view and action != "accept":
                return dict(view, state="negotiate", by="caller")
            return dict(view, state="linked" if terms["receipt"] else "limited", binding=epoch)


def candidates(
    directory: list[Record], *, tenant: str, subject: str, capability: str, output: str
) -> list[Record]:
    """Filter only a host-provided allowlist. Never contact, rank or auto-select a peer."""
    matches = []
    for entry in directory:
        if not isinstance(entry, dict) or entry.get("verified") is not True:
            continue
        ids = entry.get("identity")
        terms = entry.get("terms")
        if not isinstance(ids, dict) or set(ids) != IDENTITY or not identifiers(ids, IDENTITY):
            continue
        if not isinstance(terms, dict) or not valid_terms(terms) or terms["output"] != output:
            continue
        if (ids["tenant"], ids["subject"], ids["capability"]) != (tenant, subject, capability):
            continue
        matches.append(
            dict(
                service=ids["service"],
                purpose=terms["purpose"],
                input=terms["input"],
                output=terms["output"],
                contact=terms["contact"],
                next="verify",
            )
        )
    return matches
