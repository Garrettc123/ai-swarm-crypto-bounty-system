"""Episodic memory of the engine's own runs: one record per run, so metacognition can judge a run
against the runs before it (drift) instead of on its own."""
from __future__ import annotations

import json
from statistics import median

KEEP = 400  # about a year of daily runs plus reruns


class Episodes:
    def __init__(self, con):
        self.con = con
        cols = [r[1] for r in con.execute("PRAGMA table_info(episodes)")]
        if cols and "run" not in cols:
            # Older layout keyed by time: two runs in the same second overwrote each other.
            con.execute("ALTER TABLE episodes RENAME TO episodes_old")
        con.execute("CREATE TABLE IF NOT EXISTS episodes (run INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, summary TEXT)")
        if cols and "run" not in cols:
            con.execute("INSERT INTO episodes (at, summary) SELECT at, summary FROM episodes_old ORDER BY at")
            con.execute("DROP TABLE episodes_old")

    def record(self, at: str, summary: dict):
        self.con.execute("INSERT INTO episodes (at, summary) VALUES (?,?)", (at, json.dumps(summary, sort_keys=True)))

    def recent(self, before: str, n: int = 7) -> list:
        """The last n runs recorded up to `before` (this run is recorded after it reads them)."""
        out = []
        for (raw,) in self.con.execute("SELECT summary FROM episodes WHERE at<=? ORDER BY at DESC, run DESC LIMIT ?",
                                       (before, n)):
            try:
                s = json.loads(raw)
            except ValueError:
                continue
            if isinstance(s, dict):
                out.append(s)
        return out

    def drift(self, current: dict, previous: list) -> list:
        """Reflections when this run departs from the recent median (needs 3+ earlier runs)."""
        if len(previous) < 3:
            return []
        notes = []

        def med(key):
            vals = [p[key] for p in previous if isinstance(p.get(key), (int, float))]
            return median(vals) if len(vals) >= 3 else None

        noise = med("noise_ratio")
        if noise is not None and abs(current.get("noise_ratio", 0) - noise) >= 0.15:
            notes.append("Noise ratio %.0f%% against a recent median of %.0f%%: discovery or the market changed."
                         % (current.get("noise_ratio", 0) * 100, noise * 100))
        listings = med("listings_in")
        if listings and current.get("listings_in", 0) < 0.5 * listings:
            notes.append("Discovery returned %d listings against a recent median of %d: a source may be failing."
                         % (current.get("listings_in", 0), listings))
        actionable = med("actionable")
        if actionable and actionable >= 2 and current.get("actionable", 0) == 0:
            notes.append("No listing needs a person this run, against a recent median of %d." % actionable)
        return notes

    def forget(self) -> int:
        return self.con.execute(
            "DELETE FROM episodes WHERE run NOT IN (SELECT run FROM episodes ORDER BY at DESC, run DESC LIMIT ?)",
            (KEEP,)).rowcount

    def count(self) -> int:
        return int(self.con.execute("SELECT COUNT(*) FROM episodes").fetchone()[0])
