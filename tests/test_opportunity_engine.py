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
        self.paths = getattr(self, "paths", []) + [path]
        route, _, query = path.partition("?")
        payload = self.routes.get(route)
        if isinstance(payload, list):  # serve list endpoints a page at a time
            page = int(dict(kv.split("=") for kv in query.split("&") if "=" in kv).get("page", 1))
            return payload[(page - 1) * 100:page * 100]
        return payload

    def remaining(self):
        return max(0, self.budget - self.used)


def healthy_repo(stars=900, pushed=1):
    return {"archived": False, "stargazers_count": stars, "pushed_at": iso(pushed), "fork": False}


def routes(owner, repo, n, comments=(), timeline=(), repo_payload=None, issue=None):
    base = "/repos/%s/%s" % (owner, repo)
    return {base + "/issues/%d" % n: issue if issue is not None else {"state": "open", "assignees": [],
                                                                      "comments": len(comments)},
            base + "/issues/%d/comments" % n: list(comments),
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
        reader = FakeReader(all_routes, budget=6)
        result = self.run_engine(rows, reader)
        self.assertEqual(reader.used, 4, "second listing needs 3 calls for stage 2; only 2 remain, so none are spent")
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


class ReviewFindingTests(unittest.TestCase):
    """Regressions for the PR #22 review findings."""

    def run_engine(self, rows, reader, memory=None, **kw):
        return e.run({"scanned_at": iso(0), "top": rows}, reader, memory or e.Memory(None), set(), now=NOW, **kw)

    def test_backslash_cannot_forge_markdown_link(self):
        evil = "x\\](https://evil.example)[y"
        r = row(50, "[Bounty $300] " + evil, body="Acceptance criteria", reward=300)
        md = e.markdown(self.run_engine([r], FakeReader(routes("acme", "lib", 50))))
        self.assertNotIn("](https://evil.example)", md)
        self.assertIn("\\\\\\]\\(https://evil", md)
        cell = e._cell("a" * 119 + "\\]")
        self.assertFalse(cell.endswith("\\") and not cell.endswith("\\\\"), cell)

    def test_untrusted_url_is_not_linked(self):
        r = row(51, "[Bounty $300] Fix", reward=300)
        result = self.run_engine([r], None)
        result["decisions"][0]["url"] = "javascript:alert(1)"
        self.assertNotIn("(javascript:", e.markdown(result))

    def test_assigned_signal_kept_without_comments(self):
        r = row(52, "[Bounty $300] Fix", reward=300)
        r["signals"]["assignees"] = 1
        d = self.run_engine([r], None)["decisions"][0]
        self.assertIn("already_assigned", d["reasons"])

    def test_issue_refresh_vetoes_newly_assigned_or_closed(self):
        a = row(53, "[Bounty $300] Fix a", body="Acceptance criteria", reward=300)
        c = row(54, "[Bounty $300] Fix c", body="Acceptance criteria", reward=300)
        reader = FakeReader({**routes("acme", "lib", 53, issue={"state": "open", "assignees": [{"login": "z"}]}),
                             **routes("acme", "lib", 54, issue={"state": "closed", "assignees": []})})
        ds = {d["id"]: d for d in self.run_engine([a, c], reader)["decisions"]}
        self.assertIn("already_assigned", ds[a["id"]]["reasons"])
        self.assertIn("issue_closed", ds[c["id"]]["reasons"])
        self.assertTrue(all(d["stage_reached"] == 2 for d in ds.values()))
        self.assertFalse(any("/comments" in p for p in reader.paths), "veto on refresh must stop progression")

    def test_comments_are_paginated(self):
        noise = [{"body": "+1", "author_association": "NONE"} for _ in range(100)]
        r = row(55, "[Bounty $300] Fix", body="Acceptance criteria", reward=300)
        reader = FakeReader(routes("acme", "lib", 55, comments=noise + [claim(i) for i in range(5)]))
        d = self.run_engine([r], reader)["decisions"][0]
        self.assertIn("crowded(5_claims)", d["reasons"])

    def test_budget_stop_keeps_already_fetched_comments(self):
        page1 = [claim(i) for i in range(5)] + [{"body": "+1"} for _ in range(95)]
        r = row(56, "[Bounty $300] Fix", body="Acceptance criteria", reward=300)
        more = [{"body": "+1"} for _ in range(101)]  # pages 2-3; budget runs out before page 3
        reader = FakeReader(routes("acme", "lib", 56, comments=page1 + more), budget=3)
        d = self.run_engine([r], reader)["decisions"][0]
        self.assertEqual(reader.used, 3)
        self.assertIn("crowded(5_claims)", d["reasons"])
        self.assertFalse(d["modalities"]["activity"]["observed"], "a partial comment list is not full coverage")

    def test_first_report_has_first_seen(self):
        d = self.run_engine([row(57, "[Bounty $300] Fix", reward=300)], None)["decisions"][0]
        self.assertEqual(d["first_seen"], NOW.isoformat(timespec="seconds"))

    def test_memory_creates_parent_and_rolls_back_failed_run(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "new" / "dir" / "mem.sqlite3")
            m = e.Memory(path)
            r = row(58, "[Bounty $300] Fix", reward=300)
            m.remember(e.evaluate(r, None, NOW, set()), None, NOW.isoformat(), r)
            m.close()  # no commit: the run failed
            self.assertIsNone(e.Memory(path).recall(r["id"]))

    def test_watch_items_are_rechecked_after_leaving_discovery(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "mem.sqlite3")
            r = row(59, "[Bounty $300] Fix", body="Acceptance criteria", reward=300)
            m1 = e.Memory(path)
            first = self.run_engine([r], None, m1)
            m1.close()
            self.assertNotEqual(first["decisions"][0]["decision"], e.SKIP)
            m2 = e.Memory(path)
            reader = FakeReader(routes("acme", "lib", 59, issue={"state": "closed", "assignees": []}))
            second = self.run_engine([], reader, m2)
            m2.close()
            self.assertEqual(second["self_audit"]["rechecked_from_memory"], 1)
            self.assertIn("issue_closed", second["decisions"][0]["reasons"])

    def test_enrichment_deadline(self):
        rows = [row(60 + i, "[Bounty $300] Fix %d" % i, body="Acceptance criteria", reward=300) for i in range(3)]
        reader = FakeReader({})
        result = self.run_engine(rows, reader, enrich_seconds=0)
        self.assertEqual(reader.used, 0)
        self.assertTrue(result["self_audit"]["enrichment_stopped_by_deadline"])

    def test_transient_read_errors_are_contained(self):
        import http.client
        reader = e.GitHubReader(None, budget=2)
        for exc in (http.client.IncompleteRead(b""), ConnectionResetError()):
            def boom(*a, _exc=exc, **k):
                raise _exc
            orig = e.urllib.request.urlopen
            e.urllib.request.urlopen = boom
            try:
                self.assertIsNone(reader.get("/x"))
            finally:
                e.urllib.request.urlopen = orig
        self.assertEqual(len(reader.errors), 2)

    def test_algora_action_uses_algora_syntax(self):
        r = row(61, "[Bounty $300] Fix", body="Acceptance criteria /attempt algora", reward=300)
        d = self.run_engine([r], FakeReader(routes("acme", "lib", 61)))["decisions"][0]
        self.assertTrue(any("`/attempt #<issue number>`" in a and "`/claim #<issue number>`" in a for a in d["actions"]))


class CodeRabbitReviewTests(unittest.TestCase):
    def run_engine(self, rows, reader, memory=None, **kw):
        return e.run({"scanned_at": iso(0), "top": rows}, reader, memory or e.Memory(None), set(), now=NOW, **kw)

    def test_task_word_is_not_a_non_cash_reward(self):
        r = row(80, "Fix NFT metadata parser", body="Bounty: $300", reward=300)
        self.assertNotIn("non_cash_reward", self.run_engine([r], None)["decisions"][0]["reasons"])
        token = row(81, "[BOUNTY: 5 RTC] Post RustChain")
        self.assertIn("non_cash_reward", self.run_engine([token], None)["decisions"][0]["reasons"])

    def test_task_word_with_cash_only_in_comment_reaches_stage_two(self):
        r = row(85, "Fix NFT metadata parser", labels=("bounty",))
        bot = {"body": "💎 $300 bounty via algora.io", "author_association": "NONE"}
        d = self.run_engine([r], FakeReader(routes("acme", "lib", 85, comments=[bot])))["decisions"][0]
        self.assertNotIn("non_cash_reward", d["reasons"])
        self.assertGreaterEqual(d["stage_reached"], 2)

    def test_numbered_task_words_need_reward_context(self):
        for title in ("Fix 5 NFT metadata errors", "Add 3 points to the chart axis"):
            r = row(88, title, labels=("bounty",))
            self.assertNotIn("non_cash_reward", self.run_engine([r], None)["decisions"][0]["reasons"], title)
        for title in ("[BOUNTY: 5 RTC] Post RustChain", "Write docs (reward: 100 points)", "Fix parser (50 XP)"):
            r = row(89, title)
            self.assertIn("non_cash_reward", self.run_engine([r], None)["decisions"][0]["reasons"], title)

    def test_bounty_prefix_task_with_cash_only_in_comment_reaches_stage_two(self):
        r = row(90, "Bounty: Fix 5 NFT metadata errors", labels=("bounty",))
        pre = self.run_engine([r], None)["decisions"][0]
        self.assertNotIn("non_cash_reward", pre["reasons"])
        bot = {"body": "💎 $300 bounty via algora.io", "author_association": "NONE"}
        d = self.run_engine([r], FakeReader(routes("acme", "lib", 90, comments=[bot])))["decisions"][0]
        self.assertNotIn("non_cash_reward", d["reasons"])
        self.assertGreaterEqual(d["stage_reached"], 2)
        for title in ("Bounty: 5 RTC - post RustChain", "Bounty - up to 200 RTC"):
            self.assertIn("non_cash_reward", self.run_engine([row(91, title)], None)["decisions"][0]["reasons"], title)

    def test_low_score_comment_discovered_listing_is_enriched(self):
        r = row(86, "Crash when exporting large files", labels=(), created=20, comments=2, assoc="NONE")
        r["signals"]["discovered_by"] = ["algora_comments"]
        pre = self.run_engine([r], None)["decisions"][0]
        self.assertEqual(pre["decision"], e.SKIP)
        self.assertTrue(pre["reasons"][0].startswith("score "), pre["reasons"])
        reader = FakeReader(routes("acme", "lib", 86, comments=[{"body": "💎 $250 bounty algora.io", "author_association": "NONE"}]))
        d = self.run_engine([r], reader)["decisions"][0]
        self.assertGreaterEqual(d["stage_reached"], 2)
        self.assertEqual(d["rail"], "algora")

    def test_full_page_is_followed_even_with_stale_count(self):
        r = row(87, "[Bounty $300] Fix", body="Acceptance criteria", reward=300)
        noise = [{"body": "+1"} for _ in range(100)]
        rt = routes("acme", "lib", 87, comments=noise + [claim(i) for i in range(5)],
                    issue={"state": "open", "assignees": []})  # refresh gives no comment count
        r["signals"]["comments"] = 100  # stale search-time count
        d = self.run_engine([r], FakeReader(rt))["decisions"][0]
        self.assertIn("crowded(5_claims)", d["reasons"])

    def test_unverified_gate_blocks_pursue_now(self):
        r = row(82, "[Bounty $300] Fix crash", body="Acceptance criteria", reward=300)
        rt = routes("acme", "lib", 82)
        rt["/repos/acme/lib/issues/82/timeline"] = None  # timeline request failed
        d = self.run_engine([r], FakeReader(rt))["decisions"][0]
        self.assertEqual(d["decision"], e.NEEDS_HUMAN, d["reasons"])
        self.assertTrue(any("unverified gates: linked_prs" in x for x in d["reasons"]))

    def test_comment_discovered_bounty_reaches_enrichment(self):
        r = row(83, "Crash when exporting large files", labels=(), reward=None)
        r["signals"]["discovered_by"] = ["algora_comments"]
        offline = self.run_engine([r], None)["decisions"][0]
        self.assertNotIn("no_stated_cash_reward", offline["reasons"])
        bot = {"body": "## 💎 $250 bounty • algora.io\nComment /attempt #83", "author_association": "NONE"}
        d = self.run_engine([r], FakeReader(routes("acme", "lib", 83, comments=[bot])))["decisions"][0]
        self.assertNotIn("no_stated_cash_reward", d["reasons"])
        self.assertEqual(d["rail"], "algora")
        silent = self.run_engine([r], FakeReader(routes("acme", "lib", 83, comments=[{"body": "+1"}])))["decisions"][0]
        self.assertIn("no_stated_cash_reward", silent["reasons"], "veto applies once comments show no amount")

    def test_run_can_defer_commit_until_reports_exist(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "mem.sqlite3")
            m = e.Memory(path)
            self.run_engine([row(84, "[Bounty $300] Fix", reward=300)], None, m, commit=False)
            m.close()
            self.assertIsNone(e.Memory(path).recall("github:acme/lib/issues/84"))

    def test_merge_records_discovery_query(self):
        item = {"html_url": "https://github.com/a/b/issues/1", "title": "x", "labels": []}
        rows = b.merge_github([{"_query": 0, "items": [item]}, {"_query": 2, "items": [item]}])
        self.assertEqual(rows[0]["signals"]["discovered_by"], ["algora_comments", "bounty_title"])


class ScannerReviewTests(unittest.TestCase):
    def test_retry_after_is_honoured_in_full_or_given_up(self):
        self.assertEqual(b.retry_wait("100", 0), 100)
        self.assertIsNone(b.retry_wait(str(b.MAX_RETRY_AFTER_SECONDS + 1), 0))
        self.assertEqual(b.retry_wait(None, 1), 60)

    def test_all_queries_filter_assigned_and_busy_issues(self):
        qs = b.github_queries(datetime(2026, 12, 15).date())
        self.assertTrue(all("no:assignee" in q and "comments:<" in q for q in qs))


class SpamRuleTests(unittest.TestCase):
    """Regression cases taken from the live scan of 2026-12-15."""

    def decide_all(self, rows):
        return {d["id"]: d for d in e.run({"top": rows}, None, e.Memory(None), set(), now=NOW)["decisions"]}

    def test_aggregator_repo_and_mirrored_titles(self):
        a = row(4428, "[Bounty $3000] Fix ttnn.linear fused-bias reads", reward=3000, owner="z", repo="bounty-plaza")
        b2 = row(132, "[Web3] [Bounty $3000] Fix ttnn.linear fused-bias reads", reward=3000, owner="q", repo="relay",
                 created=1)  # posted after a: the copy
        ds = self.decide_all([a, b2])
        self.assertIn("bounty_aggregator_repo", ds[a["id"]]["reasons"])
        self.assertIn("mirrored_listing", ds[b2["id"]]["reasons"])
        self.assertNotIn("mirrored_listing", ds[a["id"]]["reasons"], "the earliest listing is the original")

    def test_mirror_with_borrowed_rails_is_vetoed(self):
        # Live scan 2026-12-15, bounty-plaza #4409: copies another repo's issue and names three rails.
        body = ("### 原始链接 / Source URL\nhttps://github.com/IES-BoilerRoom/axi4-crossbar-qos-arbiter/issues/2\n\n"
                "- **Settlement Rail**: https://algora.io / https://polar.sh / https://opire.dev\n- **Allocation**: $150 USDC")
        r = row(4409, "[Bounty] ($150) perf/fix: Verify write-response ordering", body=body, reward=150,
                owner="zhangjiayang6835-cyber", repo="bounty-plaza")
        reasons = list(self.decide_all([r]).values())[0]["reasons"]
        self.assertIn("mirror_of_external_issue", reasons)
        self.assertIn("conflicting_payout_rails(3)", reasons)

    def test_bot_trap_repository_is_vetoed(self):
        r = row(128, "[Bounty $50] Fix", reward=50, owner="p", repo="oss-bot-trap-benchmark")
        self.assertIn("bot_trap_repository", list(self.decide_all([r]).values())[0]["reasons"])

    def test_own_issue_link_is_not_a_mirror(self):
        r = row(70, "[Bounty $100] Fix", body="Source URL https://github.com/acme/lib/issues/70 via algora", reward=100)
        self.assertNotIn("mirror_of_external_issue", list(self.decide_all([r]).values())[0]["reasons"])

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
