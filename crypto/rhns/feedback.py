"""Outcomes reported by a person, one JSON object per line:

    {"id": "github:owner/repo/issues/12", "outcome": "paid", "usd": 300, "note": "merged and paid"}

outcome is one of paid (completed and paid), real (a genuine paid offer), not_real (no money on
offer: a contest, an unfunded idea, a fake) or scam (malicious, or a trap for AI agents). "id" may
also be the issue's URL. Blank lines and lines starting with # are ignored.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re

OUTCOMES = ("paid", "real", "not_real", "scam")
LISTING_ID = re.compile(r"github:([A-Za-z0-9-]{1,39})/([A-Za-z0-9._-]{1,100})/issues/(\d{1,9})")
ISSUE_URL = re.compile(r"https://github\.com/([A-Za-z0-9-]{1,39})/([A-Za-z0-9._-]{1,100})/issues/(\d{1,9})/?")


def normalize_id(value) -> str | None:
    value = str(value or "").strip()
    m = LISTING_ID.fullmatch(value) or ISSUE_URL.fullmatch(value)
    return "github:%s/%s/issues/%s" % (m[1].lower(), m[2].lower(), m[3]) if m else None


def validate(raw) -> tuple:
    """(entry, error): entry is the normalised record, or None with the reason."""
    if not isinstance(raw, dict):
        return None, "not a JSON object"
    id_ = normalize_id(raw.get("id"))
    if id_ is None:
        return None, "id must be github:owner/repo/issues/N or the issue URL"
    outcome = str(raw.get("outcome") or "").strip().lower()
    if outcome not in OUTCOMES:
        return None, "outcome must be one of " + ", ".join(OUTCOMES)
    entry = {"id": id_, "outcome": outcome}
    usd = raw.get("usd")
    if usd is not None:
        if isinstance(usd, bool) or not isinstance(usd, (int, float)) or not 0 <= usd <= 1_000_000:
            return None, "usd must be a number between 0 and 1000000"
        entry["usd"] = float(usd)
    for key in ("at", "note"):
        if isinstance(raw.get(key), str) and raw[key].strip():
            entry[key] = raw[key].strip()[:300]
    return entry, None


def parse_lines(lines) -> tuple:
    entries, errors = [], []
    for n, line in enumerate(lines, 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            raw = json.loads(line)
        except ValueError:
            errors.append("line %d: not valid JSON" % n)
            continue
        entry, err = validate(raw)
        if err:
            errors.append("line %d: %s" % (n, err))
        else:
            entries.append(entry)
    return entries, errors


def load(path) -> tuple:
    p = Path(path)
    if not p.is_file():
        return [], []
    # Records end at the file's newlines only: str.splitlines() would also split inside a note that
    # holds U+2028 or another Unicode line separator, which JSON leaves unescaped.
    with p.open(encoding="utf-8") as lines:
        return parse_lines(lines)


def entry_key(entry: dict) -> str:
    """Identity of an observation: one listing (GitHub names ignore case) and one outcome. Recording
    the same outcome again, say with the amount added, corrects it instead of counting twice."""
    return hashlib.sha256(json.dumps({"id": str(entry.get("id") or "").lower(), "outcome": entry.get("outcome")},
                                     sort_keys=True).encode("utf-8")).hexdigest()


def append(path, listing, outcome: str, usd=None, note: str | None = None, at: str | None = None) -> dict:
    raw = {"id": listing, "outcome": outcome, "usd": usd, "note": note,
           "at": at or datetime.now(timezone.utc).date().isoformat()}
    entry, err = validate({k: v for k, v in raw.items() if v is not None})
    if err:
        raise ValueError(err)
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    lead = "\n" if p.is_file() and p.stat().st_size and not p.read_bytes().endswith(b"\n") else ""
    with p.open("a", encoding="utf-8") as f:
        f.write(lead + json.dumps(entry, ensure_ascii=False) + "\n")
    return entry
