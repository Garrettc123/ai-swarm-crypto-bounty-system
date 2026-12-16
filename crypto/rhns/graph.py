"""Declarative memory: a knowledge graph of owners, repositories, listings and payout rails.

Nodes and edges record what the engine has seen. Facts are typed, sourced observations with an
expiry: an agent trap seen in a repository, an award paid there, a person's own feedback. Before
the symbolic rules run, the facts about a listing's repository and owner are retrieved into
working memory, so what earlier runs (or sibling listings) learned can veto, warn or add trust.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import json

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS kg_nodes (id TEXT PRIMARY KEY, kind TEXT, first_seen TEXT, last_seen TEXT)",
    "CREATE TABLE IF NOT EXISTS kg_edges (src TEXT, rel TEXT, dst TEXT, first_seen TEXT, last_seen TEXT, "
    "PRIMARY KEY (src, rel, dst))",
    "CREATE TABLE IF NOT EXISTS kg_facts (entity TEXT, kind TEXT, source TEXT, value REAL, at TEXT, expires TEXT, "
    "PRIMARY KEY (entity, kind, source))",
    "CREATE INDEX IF NOT EXISTS kg_facts_by_entity ON kg_facts (entity, kind, expires)",
    # Repository health snapshots (the four fields the engine reads), so sibling listings and same-day
    # reruns do not fetch the same repository again.
    "CREATE TABLE IF NOT EXISTS kg_repo_snapshots (repo TEXT PRIMARY KEY, data TEXT, at TEXT)",
)
SNAPSHOT_FIELDS = ("archived", "stargazers_count", "pushed_at", "fork")


def _ts(t: datetime) -> str:
    return t.isoformat(timespec="seconds")


def owner_node(owner: str) -> str:
    return "owner:" + owner.lower()


def repo_node(repo: str) -> str:
    return "repo:" + repo.lower()


def listing_node(listing_id: str) -> str:
    # GitHub owner and repository names ignore case, so feedback typed as acme/lib reaches the
    # listing the scanner saw as Acme/Lib, even before the scanner has seen it.
    return "listing:" + listing_id.lower()


def rail_node(rail: str) -> str:
    return "rail:" + rail


class KnowledgeGraph:
    """Stored in the engine's SQLite memory; writes join the caller's transaction."""

    def __init__(self, con):
        self.con = con
        for stmt in SCHEMA:
            con.execute(stmt)
        self._lowercase_listing_nodes()

    def _lowercase_listing_nodes(self):
        """Listing nodes used to keep the listing id's case. Rename them once; where both spellings
        exist, the lowercase row is kept."""
        like = "listing:%"
        for table, cols in (("kg_nodes", ("id",)), ("kg_edges", ("src", "dst")), ("kg_facts", ("entity",))):
            for col in cols:
                self.con.execute("UPDATE OR IGNORE %s SET %s=lower(%s) WHERE %s LIKE ? AND %s<>lower(%s)"
                                 % (table, col, col, col, col, col), (like,))
                self.con.execute("DELETE FROM %s WHERE %s LIKE ? AND %s<>lower(%s)" % (table, col, col, col), (like,))

    # ---- writing -----------------------------------------------------------------
    def node(self, id_: str, kind: str, at: datetime):
        self.con.execute(
            "INSERT INTO kg_nodes (id,kind,first_seen,last_seen) VALUES (?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET last_seen=excluded.last_seen", (id_, kind, _ts(at), _ts(at)))

    def edge(self, src: str, rel: str, dst: str, at: datetime):
        self.con.execute(
            "INSERT INTO kg_edges (src,rel,dst,first_seen,last_seen) VALUES (?,?,?,?,?) "
            "ON CONFLICT(src,rel,dst) DO UPDATE SET last_seen=excluded.last_seen", (src, rel, dst, _ts(at), _ts(at)))

    def fact(self, entity: str, kind: str, source: str, at: datetime, value: float = 1.0, ttl_days: int = 90):
        """Re-observing a fact refreshes it; its expiry never moves earlier."""
        self.con.execute(
            "INSERT INTO kg_facts (entity,kind,source,value,at,expires) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(entity,kind,source) DO UPDATE SET value=excluded.value, at=excluded.at, "
            "expires=MAX(kg_facts.expires, excluded.expires)",
            (entity, kind, source, float(value), _ts(at), _ts(at + timedelta(days=ttl_days))))

    def store_snapshot(self, repo: str, data: dict, at: datetime):
        keep = {k: data.get(k) for k in SNAPSHOT_FIELDS}
        self.con.execute(
            "INSERT INTO kg_repo_snapshots (repo,data,at) VALUES (?,?,?) "
            "ON CONFLICT(repo) DO UPDATE SET data=excluded.data, at=excluded.at",
            (repo.lower(), json.dumps(keep), _ts(at)))

    # ---- reading -----------------------------------------------------------------
    def count(self, entity: str, kind: str, now: datetime, exclude_source: str | None = None) -> int:
        """Distinct sources that support an unexpired fact."""
        q = "SELECT COUNT(DISTINCT source) FROM kg_facts WHERE entity=? AND kind=? AND expires>?"
        args = [entity, kind, _ts(now)]
        if exclude_source is not None:
            q += " AND source<>?"
            args.append(exclude_source)
        return int(self.con.execute(q, args).fetchone()[0])

    def facts(self, entity: str, now: datetime) -> dict:
        """kind -> {"count", "value", "latest"} over unexpired facts."""
        return {kind: {"count": n, "value": round(v or 0.0, 2), "latest": latest} for kind, n, v, latest in
                self.con.execute("SELECT kind, COUNT(DISTINCT source), SUM(value), MAX(at) FROM kg_facts "
                                 "WHERE entity=? AND expires>? GROUP BY kind", (entity, _ts(now)))}

    def sources(self, entity: str, kind: str, now: datetime) -> list:
        return [r[0] for r in self.con.execute(
            "SELECT source FROM kg_facts WHERE entity=? AND kind=? AND expires>? ORDER BY at DESC",
            (entity, kind, _ts(now)))]

    def neighbors(self, id_: str, rel: str | None = None) -> list:
        q, args = "SELECT rel, dst FROM kg_edges WHERE src=?", [id_]
        if rel is not None:
            q += " AND rel=?"
            args.append(rel)
        return [(r, d) for r, d in self.con.execute(q + " ORDER BY rel, dst", args)]

    def snapshot(self, repo: str, now: datetime, max_age_hours: float = 24.0):
        row = self.con.execute("SELECT data, at FROM kg_repo_snapshots WHERE repo=?", (repo.lower(),)).fetchone()
        if row is None:
            return None
        try:
            at = datetime.fromisoformat(row[1])
            data = json.loads(row[0])
        except (TypeError, ValueError):
            return None
        if not isinstance(data, dict) or now - at > timedelta(hours=max_age_hours):
            return None
        return data

    def size(self) -> dict:
        return {name: int(self.con.execute("SELECT COUNT(*) FROM " + table).fetchone()[0])
                for name, table in (("nodes", "kg_nodes"), ("edges", "kg_edges"), ("facts", "kg_facts"))}

    # ---- forgetting ----------------------------------------------------------------
    def forget(self, now: datetime, idle_days: int = 180) -> dict:
        """Expired facts go at once; nodes and edges unseen for `idle_days` go unless a live fact
        still refers to them; repository snapshots older than two days go."""
        cutoff = _ts(now - timedelta(days=idle_days))
        out = {"facts": self.con.execute("DELETE FROM kg_facts WHERE expires<=?", (_ts(now),)).rowcount}
        out["edges"] = self.con.execute("DELETE FROM kg_edges WHERE last_seen<?", (cutoff,)).rowcount
        out["nodes"] = self.con.execute(
            "DELETE FROM kg_nodes WHERE last_seen<? AND id NOT IN (SELECT entity FROM kg_facts)", (cutoff,)).rowcount
        out["repo_snapshots"] = self.con.execute(
            "DELETE FROM kg_repo_snapshots WHERE at<?", (_ts(now - timedelta(days=2)),)).rowcount
        return out
