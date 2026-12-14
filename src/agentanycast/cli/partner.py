"""Partner operator CLI. Trusted host config, never an address in the invitation."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import click

from agentanycast.partnership import Partnership, Provider, candidates


@click.command("partner")
@click.argument(
    "action",
    type=click.Choice(
        ["find", "publish", "approve", "withdraw", "inspect", "accept", "decline", "pause", "end"]
    ),
)
@click.option("--ref", default="", help="Opaque invitation reference only.")
@click.option("--review", default="", help="Digest from the current terms preview.")
def partner(action: str, ref: str, review: str) -> None:
    """Manage cooperation using AGENTANYCAST_PARTNER_CONFIG."""
    try:
        path = Path(os.environ["AGENTANYCAST_PARTNER_CONFIG"])
        if not path.is_absolute() or path.is_symlink() or path.stat().st_mode & 0o077:
            raise ValueError
        cfg = json.loads(path.read_text())
        if action == "find" and cfg["role"] == "caller":
            matches = candidates(cfg["directory"], **cfg["need"])
            click.echo(
                json.dumps({"matches": matches, "next": "select" if matches else "introduce"})
            )
            return
        provider = Provider(Path(cfg["source"]))
        if cfg["role"] == "provider":
            if action == "publish":
                result = {
                    "ref": provider.publish(
                        cfg["identity"],
                        cfg["terms"],
                        cfg["expires"],
                        previous=ref,
                        manual=cfg.get("manual", False),
                    )
                }
            elif action in {"approve", "withdraw"}:
                provider.decide(ref, action)
                result = {"decision": action}
            else:
                raise ValueError
        elif cfg["role"] == "caller":
            caller = Partnership(Path(cfg["journal"]), cfg["identity"], provider.current)
            result = caller.check(
                ref, action=action, expected=review, requested=cfg.get("requested")
            )
        else:
            raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError, OSError, sqlite3.Error):
        raise click.ClickException("Check host configuration and current proposal.") from None
    click.echo(json.dumps(result, sort_keys=True))
