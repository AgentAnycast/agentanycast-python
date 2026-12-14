"""Optional, owner-authoritative projection of an A2A text delegation.

Both sides must opt in at provisioning. The digest detects disagreement with
a local journal. It is neither an authorization token nor a signature.
"""

from __future__ import annotations

import re
from hashlib import sha256
from typing import Any

KEY = "urn:agentanycast:delegation:1"


def fingerprint(*fields: str) -> str:
    if any("\0" in f for f in fields):
        raise ValueError("NUL in delegation field")
    return sha256("\0".join(fields).encode("utf-8")).hexdigest()


def valid_grant(grant: str) -> bool:
    return bool(re.fullmatch(r"[a-zA-Z0-9._-]{1,96}", grant))


def receipt(
    data: Any, grant: str, task: str, context: str, operations: list[Any]
) -> dict[str, Any]:
    """Require all accepted user operations in order, including the answered question."""
    head = fingerprint(KEY, grant, task, context)
    for op in operations:
        head = fingerprint(head, op["mid"], op["intent"], op["question"] or "")
    if (
        not isinstance(data, dict)
        or data.get("grant") != grant
        or data.get("head") != head
        or type(data.get("answer")) is not bool
        or type(data.get("validUntil")) not in (int, float)
        or not 0 < data["validUntil"] < 2**53
        or int(data["validUntil"]) != data["validUntil"]
        or type(data.get("remaining")) not in (int, float)
        or not 0 <= data["remaining"] < 2**53
        or int(data["remaining"]) != data["remaining"]
        or data.get("effect") not in ("none", "unknown", "recorded")
    ):
        raise ValueError("Invalid owner receipt")
    return {
        "validUntil": int(data["validUntil"]),
        "answer": data["answer"],
        "remaining": int(data["remaining"]),
        "ownerEffect": data["effect"],
    }
