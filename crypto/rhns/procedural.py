"""Procedural memory: statistics for the engine's production rules and evidence steps.

Each symbolic rule counts its firings. A person's feedback confirms a rule (the vetoed listing
really was not worth it) or contradicts it (it was a real, paid offer), and the learned layer can
disagree with it. Rules never switch themselves off: a rule whose feedback says it is often wrong
is listed in the self-audit for a person to review. Evidence steps (issue, comments, timeline,
repository) record their API cost and how often they ended a listing's progression, which is what
the recursive search trades off.
"""
from __future__ import annotations


class ProceduralMemory:
    def __init__(self, con):
        self.con = con
        con.execute("CREATE TABLE IF NOT EXISTS rule_stats (rule TEXT PRIMARY KEY, fires INTEGER DEFAULT 0, "
                    "confirmed INTEGER DEFAULT 0, contradicted INTEGER DEFAULT 0, disagreements INTEGER DEFAULT 0, "
                    "last_fired TEXT)")
        con.execute("CREATE TABLE IF NOT EXISTS step_stats (step TEXT PRIMARY KEY, expansions INTEGER DEFAULT 0, "
                    "calls INTEGER DEFAULT 0, vetoes INTEGER DEFAULT 0)")

    def _bump(self, rule: str, column: str, at: str | None = None):
        self.con.execute("INSERT INTO rule_stats (rule) VALUES (?) ON CONFLICT(rule) DO NOTHING", (rule,))
        self.con.execute("UPDATE rule_stats SET %s=%s+1%s WHERE rule=?" % (
            column, column, ", last_fired=?" if at else ""), ((at, rule) if at else (rule,)))

    def fired(self, rules, at: str):
        for r in set(rules):
            self._bump(r, "fires", at)

    def feedback(self, rules, confirmed: bool):
        for r in set(rules):
            self._bump(r, "confirmed" if confirmed else "contradicted")

    def disagreement(self, rule: str):
        self._bump(rule, "disagreements")

    def step(self, step: str, calls: int, vetoed: bool):
        self.con.execute("INSERT INTO step_stats (step) VALUES (?) ON CONFLICT(step) DO NOTHING", (step,))
        self.con.execute("UPDATE step_stats SET expansions=expansions+1, calls=calls+?, vetoes=vetoes+? WHERE step=?",
                         (int(calls), int(bool(vetoed)), step))

    def report(self) -> dict:
        rules = {}
        for rule, fires, conf, contra, dis in self.con.execute(
                "SELECT rule,fires,confirmed,contradicted,disagreements FROM rule_stats"):
            rules[rule] = {"fires": fires, "confirmed": conf, "contradicted": contra, "disagreements": dis,
                           "precision": round((conf + 1) / (conf + contra + 2), 2)}
        # Review a rule once feedback contradicts it at least twice and more often than it confirms it.
        review = sorted((r for r, s in rules.items() if s["contradicted"] >= 2 and s["contradicted"] > s["confirmed"]),
                        key=lambda r: (rules[r]["confirmed"] - rules[r]["contradicted"], r))
        steps = {step: {"expansions": n, "calls": calls, "vetoes": v,
                        "veto_rate": round(v / n, 2) if n else 0.0, "calls_per_expansion": round(calls / n, 2) if n else 0.0}
                 for step, n, calls, v in self.con.execute("SELECT step,expansions,calls,vetoes FROM step_stats")}
        busiest = sorted(rules, key=lambda r: -rules[r]["fires"])[:8]
        return {"rules_to_review": review, "busiest_rules": {r: rules[r]["fires"] for r in busiest}, "steps": steps}
