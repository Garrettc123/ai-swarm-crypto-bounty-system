import importlib.util
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


e = load("opportunity_engine", "crypto/opportunity_engine.py")
b = load("bounty_hunter_for_engine", "crypto/bounty_hunter.py")

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)


def iso(days_ago):
    return (NOW - timedelta(days=days_ago)).isoformat().replace("+00:00", "Z")


def row(n, title, body="", labels=("bounty",), reward=None, created=2, comments=0, assoc="OWNER", owner="acme", repo="lib"):
    return {"id": "github:%s/%s/issues/%d" % (owner, repo, n), "platform": "github", "title": title,
            "url": "https://github.com/%s/%s/issues/%d" % (owner, repo, n), "reward_max_usd": reward,
            "signals": {"labels": list(labels), "comments": comments, "assignees": 0, "author_association": assoc,
                        "created_at": iso(created), "body_excerpt": body}}


class FakeReader:
    """Stands in for GitHubReader; serves canned API payloads and counts calls."""

    def __init__(self, routes, budget=100):
        self.routes, self.budget, self.used, self.errors = routes, budget, 0, []

    def get(self, path):
        if self.used >= self.budget:
            raise e.BudgetExhausted(path)
        self.used += 1
        for prefix, payload in self.routes.items():
            if path.startswith(prefix):
                return payload
        return None


def healthy_repo(stars=900, pushed=1):
    return {"archived": False, "stargazers_count": stars, "pushed_at": iso(pushed), "fork": False}


def routes(owner, repo, n, comments=(), timeline=(), repo_payload=None):
    base = "/repos/%s/%s" % (owner, repo)
    return {base + "/issues/%d/comments" % n: list(comments),
            base + "/issues/%d/timeline" % n: list(timeline),
            base: repo_payload if repo_payload is not None else healthy_repo()}


def claim(i):
    return {"body": "/opire try", "author_association": "NONE", "created_at": iso(1)}


def open_pr(i):
    return {"event": "cross-referenced",
            "source": {"issue": {"number": 100 + i, "state": "open", "pull_request": {},
                                 "html_url": "https://github.com/x/y/pull/%d" % i}}}


class OpportunityEngineTests(unittest.TestCase):
    def run_engine(self, rows, reader, memory=None, own=()):
        mem = memory or e.Memory(None)
        return e.run({"scanned_at": iso(0), "top": rows}, reader, mem, set(own), now=NOW)

    def by_id(self, result):
        return {d["id"]: d for d in result["decisions"]}

    def test_clean_fresh_bounty_is_pursued_with_actions(self):
        r = row(1, "[Bounty $300] Fix crash when parsing empty config",
                body="Acceptance criteria:\n- [ ] no crash\nPowered by Algora /attempt", reward=300)
        reader = FakeReader(routes("acme", "lib", 1))
        d = self.by_id(self.run_engine([r], reader))[r["id"]]
        self.assertEqual(d["decision"], e.PURSUE_NOW, d["reasons"])
        self.assertEqual(d["rail"], "algora")
        self.assertEqual(d["stage_reached"], 3)
        self.assertTrue(any("/attempt" in a for a in d["actions"]))
        self.assertTrue(d["fresh"])

    def test_unknown_reward_never_pursued(self):
        # Modelled on SPLURT-Station "[BOUNTY] Suggestion #1369": healthy repo, no stated amount.
        r = row(1466, "[BOUNTY] Suggestion #1369", body="Acceptance criteria", assoc="COLLABORATOR")
        d = self.by_id(self.run_engine([r], FakeReader(routes("acme", "lib", 1466))))[r["id"]]
        self.assertEqual(d["decision"], e.NEEDS_HUMAN, d["reasons"])
        self.assertTrue(any("Confirm the cash amount" in a for a in d["actions"]))

    def test_crowded_bounty_is_skipped(self):
        # Modelled on claude-builders-bounty #3: many "/opire try" claims.
        r = row(3, "[BOUNTY $100] HOOK: block destructive bash commands", reward=100, created=260)
        reader = FakeReader(routes("acme", "lib", 3, comments=[claim(i) for i in range(6)]))
        d = self.by_id(self.run_engine([r], reader))[r["id"]]
        self.assertEqual(d["decision"], e.SKIP)
        self.assertTrue(any(x.startswith("crowded") for x in d["reasons"]))
        self.assertEqual(d["stage_reached"], 2, "repo call must be skipped after an activity veto")

    def test_open_pr_vetoes(self):
        # Modelled on Sottara #64: an open PR already carries the fix.
        r = row(64, "[Bounty: $65] Use a CSPRNG for audit ids", reward=65)
        reader = FakeReader(routes("acme", "lib", 64, timeline=[open_pr(1)]))
        d = self.by_id(self.run_engine([r], reader))[r["id"]]
        self.assertEqual(d["decision"], e.SKIP)
        self.assertIn("open_pr_exists(1)", d["reasons"])

    def test_noise_and_non_cash_stop_at_stage_one_without_api_calls(self):
        rows = [row(5, "📰 Weekly Digest — 2026-W51"),
                row(6, "[BOUNTY: 5 RTC] Post RustChain to Hacker News"),
                row(7, "Central message board 2 — coordination", labels=()),
                row(8, "Wallet airdrop helper", body="Send your seed phrase to verify", reward=50)]
        reader = FakeReader({})
        result = self.run_engine(rows, reader)
        self.assertEqual(reader.used, 0)
        ds = self.by_id(result)
        self.assertTrue(all(d["decision"] == e.SKIP and d["stage_reached"] == 1 for d in ds.values()))
        self.assertIn("non_cash_reward", ds[rows[1]["id"]]["reasons"])
        self.assertIn("solicits_wallet_or_fees", ds[rows[3]["id"]]["reasons"])

    def test_dormant_repo_and_implausible_reward(self):
        r1 = row(9, "[Bounty $200] Add export", reward=200, owner="old", repo="proj")
        r2 = row(10, "[ Bounty $8k ] SDK hardening", reward=8000, owner="tiny", repo="sdk")
        reader = FakeReader({**routes("old", "proj", 9, repo_payload=healthy_repo(pushed=300)),
                             **routes("tiny", "sdk", 10, repo_payload=healthy_repo(stars=3))})
        ds = self.by_id(self.run_engine([r1, r2], reader))
        self.assertTrue(any(x.startswith("dormant_repository") for x in ds[r1["id"]]["reasons"]))
        self.assertIn("implausible_reward_for_repo_size", ds[r2["id"]]["reasons"])

    def test_offline_caps_confidence_to_needs_human(self):
        r = row(11, "[Bounty $500] Fix race in scheduler", body="Acceptance criteria: ...", reward=500)
        result = self.run_engine([r], None)
        d = result["decisions"][0]
        self.assertEqual(d["decision"], e.NEEDS_HUMAN)
        self.assertTrue(any("activity" in a for a in d["actions"]))
        self.assertTrue(any("No API reader" in n for n in result["self_audit"]["reflection"]))

    def test_own_repository_excluded(self):
        r = row(12, "[Bounty $500] Something", reward=500, owner="Garrettc123", repo="x")
        d = self.run_engine([r], None, own={"garrettc123"})["decisions"][0]
        self.assertIn("own_repository", d["reasons"])

    def test_memory_detects_rising_competition_and_freshness(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "mem.sqlite3")
            r = row(13, "[Bounty $300] Fix crash", body="Acceptance criteria", reward=300)
            m1 = e.Memory(path)
            first = self.run_engine([r], FakeReader(routes("acme", "lib", 13, comments=[claim(0)])), m1)
            m1.close()
            self.assertEqual(first["fresh_actionable"], [r["id"]])
            m2 = e.Memory(path)
            second = self.run_engine([r], FakeReader(routes("acme", "lib", 13, comments=[claim(0), claim(1)])), m2)
            m2.close()
            d = second["decisions"][0]
            self.assertFalse(d["fresh"])
            self.assertTrue(any("competition rising" in x for x in d["reasons"]))
            self.assertNotEqual(d["decision"], e.PURSUE_NOW)

    def test_budget_exhaustion_degrades_gracefully(self):
        rows = [row(20 + i, "[Bounty $300] Fix bug %d" % i, body="Acceptance criteria", reward=300) for i in range(5)]
        all_routes = {}
        for i in range(5):
            all_routes.update(routes("acme", "lib", 20 + i))
        reader = FakeReader(all_routes, budget=4)
        result = self.run_engine(rows, reader)
        self.assertEqual(reader.used, 4)
        self.assertEqual(len(result["decisions"]), 5)
        self.assertTrue(any("budget exhausted" in n for n in result["self_audit"]["reflection"]))

    def test_markdown_and_outputs(self):
        r = row(30, "[Bounty $300] Fix | pipe [x]", body="Acceptance criteria", reward=300)
        result = self.run_engine([r], FakeReader(routes("acme", "lib", 30)))
        md = e.markdown(result)
        self.assertIn("Pursue now", md)
        self.assertIn("\\|", md)
        self.assertIn("Self-audit", md)
        self.assertEqual(result["verified_earnings_usd"], 0.0)


class SpamRuleTests(unittest.TestCase):
    """Regression cases taken from the live scan of 2026-12-15."""

    def decide_all(self, rows):
        return {d["id"]: d for d in e.run({"top": rows}, None, e.Memory(None), set(), now=NOW)["decisions"]}

    def test_aggregator_repo_and_mirrored_titles(self):
        a = row(4428, "[Bounty $3000] Fix ttnn.linear fused-bias reads", reward=3000, owner="z", repo="bounty-plaza")
        b2 = row(132, "[Web3] [Bounty $3000] Fix ttnn.linear fused-bias reads", reward=3000, owner="q", repo="relay")
        ds = self.decide_all([a, b2])
        self.assertIn("bounty_aggregator_repo", ds[a["id"]]["reasons"])
        self.assertIn("mirrored_listing", ds[b2["id"]]["reasons"])

    def test_bulk_listing_repo(self):
        rows = [row(i, "[loaders] Task number %d with details" % i, reward=50, owner="d", repo="tmplpath") for i in range(1, 9)]
        ds = self.decide_all(rows)
        self.assertTrue(all(any(r.startswith("bulk_listing_repo") for r in d["reasons"]) for d in ds.values()))

    def test_token_denominated_title_is_non_cash(self):
        d = self.decide_all([row(16, "[50 JNZ] Telegram bot example", owner="j", repo="sdk")])
        self.assertIn("non_cash_reward", list(d.values())[0]["reasons"])
        ok = self.decide_all([row(17, "[150 USDC] Fix parser", reward=150, owner="j", repo="sdk")])
        self.assertNotIn("non_cash_reward", list(ok.values())[0]["reasons"])

    def test_known_rail_overrides_bulk_rule(self):
        rows = [row(i, "Algora task %d" % i, body="💎 Bounty via algora /attempt", reward=100, owner="t", repo="circuit")
                for i in range(1, 9)]
        ds = self.decide_all(rows)
        self.assertFalse(any(any(r.startswith("bulk_listing_repo") for r in d["reasons"]) for d in ds.values()))

    def test_security_programs_not_scored_as_coding_tasks(self):
        imm = {"id": "immunefi:x", "platform": "immunefi", "title": "X", "url": "https://immunefi.com/bug-bounty/x/information/",
               "reward_max_usd": 100000}
        result = e.run({"top": [imm]}, None, e.Memory(None), set(), now=NOW)
        self.assertEqual(result["decisions"], [])
        self.assertEqual(result["self_audit"]["security_programs_not_scored"], 1)

    def test_low_trust_repo_vetoed_after_repo_stage(self):
        r = row(40, "[Bounty $200] Fix thing", body="Acceptance criteria", reward=200, owner="n", repo="new")
        reader = FakeReader(routes("n", "new", 40, repo_payload=healthy_repo(stars=2)))
        d = e.run({"top": [r]}, reader, e.Memory(None), set(), now=NOW)["decisions"][0]
        self.assertIn("low_trust_repo(2_stars)", d["reasons"])


class SharpenedDiscoveryTests(unittest.TestCase):
    def test_queries_are_date_bounded_and_unassigned(self):
        qs = b.github_queries(datetime(2026, 12, 15).date())
        self.assertEqual(len(qs), 4)
        self.assertTrue(all("created:>=" in q for q in qs))
        self.assertTrue(any('"algora.io" in:comments' in q for q in qs))
        self.assertTrue(sum("no:assignee" in q for q in qs) >= 3)

    def test_merge_dedupes_and_carries_signals(self):
        item = {"html_url": "https://github.com/a/b/issues/1", "title": "Bounty: $150", "body": "x" * 3000,
                "labels": [{"name": "bounty"}], "comments": 2, "assignees": [], "author_association": "OWNER",
                "created_at": "2026-12-10T00:00:00Z"}
        rows = b.merge_github([{"items": [item]}, {"items": [item]}])
        self.assertEqual(len(rows), 1)
        sig = rows[0]["signals"]
        self.assertEqual(sig["labels"], ["bounty"])
        self.assertEqual(sig["comments"], 2)
        self.assertEqual(sig["assignees"], 0)
        self.assertEqual(len(sig["body_excerpt"]), 1500)


if __name__ == "__main__":
    unittest.main()
