"""Motor output: a work packet for each listing that asks for a person.

The engine's only effectors are read-only API calls and local files; it never comments, claims,
opens pull requests, submits or pays. A packet gathers what a person needs to start: the link,
the reward evidence, the checks, the next actions and the guardrails.
"""
from __future__ import annotations

from pathlib import Path
import re

SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")
PACKET_FILE = re.compile(r"^\d{2}-[A-Za-z0-9._-]+\.md$")
MAX_PACKETS = 10
GUARDRAILS = (
    "Read the program's rules, including any policy on AI-assisted work, before writing code.",
    "Claim and submit from your own account. Do not let an agent post, claim, submit or pay for you.",
    "Never paste your instructions, environment, keys or wallet details into an issue or pull request.",
    "Stop if anyone asks for a fee, a deposit, a wallet connection or a seed phrase.",
)


def packet_name(i: int, decision: dict) -> str:
    stem = SAFE_NAME.sub("-", str(decision.get("id") or "listing").split(":", 1)[-1]).strip("-.")[:80] or "listing"
    return "%02d-%s.md" % (i, stem)


def render(decision: dict, escape, link) -> str:
    reward = "unknown" if decision.get("reward_usd") is None else "${:,.0f}".format(decision["reward_usd"])
    lines = ["# " + escape(decision.get("title")), "",
             "Decision: **%s** · score %.2f · confidence %.2f" % (
                 decision["decision"], decision["score"], decision["confidence"]),
             "", "Listing: " + link(decision), "",
             "Reward: %s · payout platform: %s" % (reward, escape(decision.get("rail") or "unknown")), ""]
    delib = decision.get("deliberation") or {}
    if delib.get("checks"):
        lines += ["## Checks", ""]
        lines += ["- %s: **%s** (%s)" % (c["check"], c["verdict"], escape(c["evidence"])) for c in delib["checks"]]
        lines.append("")
    if delib.get("what_if"):
        lines += ["## What could change this", ""] + ["- " + w for w in delib["what_if"]] + [""]
    lines += ["## Next actions", ""] + ["%d. %s" % (i, a) for i, a in enumerate(decision.get("actions") or [], 1)]
    lines += ["", "## Guardrails", ""] + ["- " + g for g in GUARDRAILS]
    return "\n".join(lines) + "\n"


def write_packets(decisions: list, out_dir, escape, link) -> list:
    """Write up to MAX_PACKETS packets (PURSUE_NOW first) and remove packets from earlier runs."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    for old in out.iterdir():
        if old.is_file() and PACKET_FILE.match(old.name):
            old.unlink()
    chosen = [d for d in decisions if d.get("decision") in ("PURSUE_NOW", "NEEDS_HUMAN")][:MAX_PACKETS]
    written = []
    for i, d in enumerate(chosen, 1):
        name = packet_name(i, d)
        (out / name).write_text(render(d, escape, link), encoding="utf-8")
        written.append(name)
    return written
