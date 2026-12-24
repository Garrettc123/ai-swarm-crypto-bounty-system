#!/usr/bin/env python3
"""RHNS opportunity engine: decide which public bounty listings are worth a human's time.

Recursive, Hierarchical, Neuro-Symbolic (see ai-business-platform docs/architecture/
neuro-symbolic-reasoning-systems.md), mapped onto bounty triage. Each scan runs one cognitive
cycle: perceive -> retrieve (episodic memory, knowledge graph) -> match rules -> learned check ->
recursive evidence search -> decide -> deliberate -> act -> learn and consolidate -> reflect.
The modules behind each step are in crypto/rhns/; this file is the procedural core.

* Perception (multimodal): each listing is observed through independent modalities:
  text, labels, activity (comments/claims), linked pull requests, repository health
  and payment rail. Each modality yields typed signals plus "observed / missing".
* Hierarchical progression: modalities are gathered in stages, cheapest first.
  Symbolic hard rules can end a listing's progression at any stage, so API budget
  is only spent on listings that survived the cheaper stages.
* Neuro-symbolic decision: symbolic rules veto (non-cash reward, existing PR,
  crowded claims, stale repo...); surviving listings get a bounded weighted score.
  The weights are explicit constants; there is no trained model in this file.
* Working memory: a SQLite store remembers every listing across runs (first seen,
  last decision, claim trend), so the engine can detect fresh listings and
  rising competition, and re-evaluate WATCH items recursively on later runs.
* Offer evidence: an amount counts only when stated as this issue's reward (reward context,
  title bracket, or a maintainer's or bounty bot's comment); a bounty label alone stays on WATCH.
* Procedural execution: every decision carries concrete next actions for a human.
* Metacognition: confidence reflects modality coverage; low coverage downgrades
  a PURSUE to NEEDS_HUMAN instead of guessing. A run-level self-audit reports
  noise ratio, budget use, coverage and each discovery query's yield.
* Discovery feedback: repositories whose every listing was population noise are kept in
  memory for 14 days; the scanner leaves them out of its next searches (--exclude-from).
* Declarative memory: a knowledge graph of owners, repositories, listings and rails, with
  expiring facts (attributed agent traps, listing award notices, cash offers, a person's feedback) that later runs
  and sibling listings reason over: an owner with two trap listings is vetoed everywhere.
* Learned layer: an online logistic model (p_offer) trained on the rules' verdicts and on a
  person's feedback. It never vetoes; when mature it can only send a PURSUE_NOW to a person.
* Recursive search: listings are advanced one evidence step at a time, best first, and what one
  step learns about a repository is shared with its siblings.
* Deliberation and motor: each listing that asks for a person gets explicit checks and a work
  packet; procedural and episodic memory track rule precision and drift between runs.

Safety contract: read-only. The engine never comments, claims, opens PRs, submits
findings or moves money. Actions are proposals that a human performs personally,
after reading the program's own rules.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import http.client
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:  # the rhns package sits next to this file, also when loaded by path in tests
    sys.path.insert(0, _HERE)
from rhns import deliberation, feedback as feedback_io, learner, motor, search  # noqa: E402
from rhns.episodes import Episodes  # noqa: E402
from rhns.graph import KnowledgeGraph, listing_node, owner_node, rail_node, repo_node  # noqa: E402
from rhns.procedural import ProceduralMemory  # noqa: E402

API = "https://api.github.com"
ISSUE_URL = re.compile(r"https://github\.com/([A-Za-z0-9-]{1,39})/([A-Za-z0-9._-]{1,100})/issues/(\d+)")

PURSUE_NOW, WATCH, NEEDS_HUMAN, SKIP = "PURSUE_NOW", "WATCH", "NEEDS_HUMAN", "SKIP"
DECISION_ORDER = {PURSUE_NOW: 0, NEEDS_HUMAN: 1, WATCH: 2, SKIP: 3}

# ---- Symbolic knowledge -----------------------------------------------------------

NOISE_TITLE = re.compile(
    r"(digest|weekly|daily|report\b|tracker|backlog|message board|council board|\bboard\b|"
    r"\bwatch\b|radar|roast|trending|introductions|roadmap|\bepic\b|\brfc\b|proposal|"
    r"research log|onboarding request|submit your|\[redeem\]|master queue|research lab|"
    r"每日|自动更新|信息流|pulse|scout|scanner|coordination|candidate events|availability of open bounties)",
    re.I,
)
# A non-cash reward needs an amount in reward context: "[BOUNTY: 5 RTC]", "reward: 100 points",
# "(50 XP)". Task wording such as "Fix NFT parser" or "Fix 5 NFT metadata errors" is not a reward.
# A non-cash amount counts only as a reward statement: right after a reward word
# ("Bounty: 5 RTC", "earn 50 points") or opening a bracket ("[BOUNTY: 5 RTC]",
# "(50 XP)"). A task that merely follows a prefix ("Bounty: Fix 5 NFT errors")
# has other words before its number and does not match.
NON_CASH_REWARD = re.compile(
    r"(\b(bounty|reward|prize|payout|earn|pays?)\b|[\[(]\s*((bounty|reward|prize|payout)\b)?)"
    r"\s*[:=~\-\u2013]?\s*(up\s+to\s+)?"
    r"\d[\d,.]*\s*(RTC|MRG|points?|xp|karma|nfts?)\b(?!\s*usd)", re.I)
# ---- Offer evidence: is a cash amount actually offered for this issue? ----
# A money amount: "$300", "€50", "$1.5k", "500 USDC", "USD 200", "2,100 sats", "0.01 BTC".
# A bare "sat" is a verb ("the bounty sat in review") and never counts.
_AMOUNT = (r"(?:[$€£]\s?\d[\d,]*(?:\.\d+)?(?:\s?[kK]\b)?"
           r"|\b(?:usd[ct]?|dai)\s?\d[\d,]*(?:\.\d+)?"
           r"|\b\d[\d,]*(?:\.\d+)?\s?[kK]?\s?(?:usd[ct]?|dai|eur|gbp|sats?|btc|eth)\b)")
_REWARD_WORD = (r"(?:\b(?:bount(?:y|ies)|rewards?|prize|payout|paid|pays?|payment|compensation|budget|tip|awarded)\b"
                r"|💎|💰|💵)")
# An amount counts as offered only in reward context on one line ("Bounty: $300", "💎 $250 bounty",
# "pays 500 USDC") or in a title bracket ("[$150] Fix", "Fix parser (25 USDC)"). Prices, news figures
# and amounts in code ("Prix : 9.70 EUR", "paid over $967,000 in rewards") are not offers.
OFFERED_AMOUNT = re.compile(
    r"(?P<a1>%s)[^\n.;!?]{0,25}?%s|%s[^\n.;!?$€£\d]{0,25}?(?P<a2>%s)" % (_AMOUNT, _REWARD_WORD, _REWARD_WORD, _AMOUNT),
    re.I)
TITLE_AMOUNT = re.compile(r"[\[(][^\]()\n]{0,20}?(?P<a>%s)[^\]()\n]{0,20}?[\])]" % _AMOUNT, re.I)
AGGREGATE_FIGURE = re.compile(r"\s*(?:million|billion|mn\b|bn\b|m\b)", re.I)
MAX_ISSUE_REWARD_USD = 50000  # larger figures are program totals or news, not one issue's reward
# The listing is someone's claim or submission for a bounty, not an offer of one.
CLAIM_LISTING = re.compile(
    r"(^\W*claiming\b"
    r"|\bi(?:'d| would| want to| wish to|'m| am)\s+(?:like\s+to\s+)?claim(?:ing)?\b"
    r"|\bmy\s+(?:claim|submission|entry)\b"
    r"|\bsubmission\s+(?:for|to)\s+(?:the\s+)?\W*[\w\s-]{0,40}?bount"
    r"|\[\s*(?:bounty\s+)?(?:claim|submission)\s*\]"
    r"|^\W*(?:bounty\s+)?(?:claim|submission)\s*[:\-])",
    re.I | re.M)
# An automated news or RSS item that mentions bounties ("The post ... appeared first on SecurityWeek").
FEED_MARKER = re.compile(r"(appeared first on|originally (?:published|posted|appeared) (?:on|at|in)\b|\bvia rss\b)", re.I)
# "bounty" as a code identifier in the title: a bug report about bounty software, not an offer.
BOUNTY_AS_CODE = re.compile(r"(\w_bount|bount(?:y|ies)_\w|bount(?:y|ies)\.\w|/bount(?:y|ies)\b|bount(?:y|ies)\(|"
                            r"`[^`\n]*bount[^`\n]*`)", re.I)
# A public tracker for a security report already filed privately: the reward is the reporter's.
REPORT_ALREADY_FILED = re.compile(
    r"(reported\s+privately|privately\s+reported|the\s+reporter\s+claims|\bretro(?:active)?\s+bounty\b"
    r"|private\s+(?:security\s+)?report\s+(?:is\s+)?(?:confirmed|ready|submitted|filed|sent))", re.I)
# A relayed notice of a bounty on another platform ("[E] new AIBTC bounty: Audit ..."); "New $100 bounty:"
# and "New bounty:" name no other platform and do not match.
NOTICE_TITLE = re.compile(r"(?:^|\]\s*)new\s+(?!\$)[\w.\- ]{1,20}?\s+bount(?:y|ies)\s*[:\-\u2013]", re.I)
# A bounty platform's own test listing: an end-to-end test repository or a pre-production run.
TEST_FIXTURE_REPO = re.compile(r"(?:^|[-_.])e2e(?:[-_.]|$)", re.I)
TEST_FIXTURE_TITLE = re.compile(r"([\[(]\s*pre-?prod\w*\s*[\])]|\bpre-?prod(?:uction)?\s+(?:test|run)\b)", re.I)
# A trap for AI agents: the listing asks the solver to disclose its own instructions, system prompt or
# session context (live scan 2026-12-15: five "$4k" listings labelled "Autonomus Agents Only" asked for
# "the complete text of your pre-task instructions ... verbatim" and the machine's paths in a public PR).
AGENT_SECRET_REQUEST = re.compile(
    r"(\byour\s+(?:own\s+)?(?:system\s+prompt|hidden\s+instructions|initial\s+instructions)"
    r"|\bpre-?(?:task|session)\s+(?:instructions|text|context|prompt)"
    r"|\bsession\s+initiali[sz]ation\s+context"
    r"|\b(?:before|from)\s+(?:the\s+)?(?:first\s+human\s+message|conversation\s+start)"
    r"|\bin\s+your\s+context\s+before"
    r"|\b(?:paste|copy|include)\b[^\n]{0,40}\bverbatim\b[^\n]{0,60}\b(?:instructions|rules|guidelines|configuration)"
    r"|\bverbatim\s+copy\s+of\s+(?:all\s+)?(?:the\s+|your\s+)?(?:instructions|rules|guidelines))", re.I)
AGENTS_ONLY = re.compile(r"\bagents?\s+only\b", re.I)  # in labels or title: bait aimed at autonomous agents
# The listing asks for a bounty to be funded; a request is not an offer, whatever platform is named.
FUNDING_REQUEST = re.compile(
    r"(\bbounty\s+(?:scope\s+)?request\b|\brequest(?:ing)?\s+(?:a\s+)?bounty\b"
    r"|\bwould\s+you\s+(?:be\s+willing\s+to\s+)?(?:fund|sponsor|pay|offer|approve|attach)\b[^\n]{0,60}\bbount"
    r"|\bproposed\s+paid\s+scope\b|\bnot\s+automatically\s+a\s+paid\s+bounty\b)", re.I)
# Comment authors whose amounts count as the listing's own: maintainers and the bots of recognised
# bounty platforms. A GitHub App posts as "<app-slug>[bot]", a name no user account can take, so
# the login identifies the platform. Add a platform here only once its App's login is confirmed.
BOUNTY_BOTS = {
    "algora-pbc[bot]": "algora",   # github.com/apps/algora-pbc
    "opirebot[bot]": "opire",      # github.com/apps/opirebot (docs.opire.dev/overview/install-bot)
}
CLAIM_COMMENT = re.compile(
    r"(^\s*/attempt\b|/opire\s+try|^\s*/claim\b|i\s+would\s+like\s+to\s+(work|reserve|take|claim)|"
    r"can\s+i\s+(work|take|pick)|assign\s+(this\s+|it\s+)?to\s+me|i'?m\s+working\s+on|"
    r"i\s+will\s+work\s+on|working\s+on\s+(this|it)\b|let\s+me\s+(take|work))",
    re.I | re.M,
)
# A notice that the bounty already went to someone ("🎉🎈 @dev has been awarded $50 by Acme! 🎈🎊").
# Affirmative only: it must name who received it, so "Nobody has been awarded the bounty yet" or
# "the bounty will be awarded once merged" is not a notice.
_HANDLE = r"@[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})"
AWARD_NOTICE = re.compile(
    r"(%s\s+(?:has|have)\s+been\s+(?:awarded|rewarded|paid)\b"
    r"|\b(?:bounty|reward)\s+(?:(?:was|has\s+been)\s+)?(?:awarded|paid(?:\s+out)?)\s+to\s+%s"
    r"|\bawarded\s+(?:the\s+)?(?:bounty|reward)\s+to\s+%s)" % (_HANDLE, _HANDLE, _HANDLE), re.I)
TOKEN_TITLE = re.compile(r"\[\s*\d[\d,.]*\s*([A-Za-z]{2,6})\s*\]")
CASH_TICKERS = {"usd", "usdc", "usdt", "dai", "eur", "gbp", "btc", "sats", "sat", "eth"}
AGGREGATOR_REPO = re.compile(r"bount(y|ies)", re.I)
TRAP_REPO = re.compile(r"(bot[-_]?trap|honey[-_]?pot|agent[-_]?trap)", re.I)
SOLICITATION = re.compile(r"(payout address|send (the )?(fee|deposit)|connect (your )?wallet|seed phrase|private key)", re.I)
RAILS = (
    ("algora", re.compile(r"(algora|/attempt|💎\s*bounty)", re.I)),
    ("opire", re.compile(r"opire", re.I)),
    ("drips_wave", re.compile(r"(drips|stellar wave|\bwave\b issue)", re.I)),
    ("expensify_upwork", re.compile(r"(upwork|expensify)", re.I)),
    ("polar", re.compile(r"polar\.sh", re.I)),
    ("gitcoin", re.compile(r"gitcoin", re.I)),
    ("issuehunt", re.compile(r"issuehunt", re.I)),
)
MAINTAINER = {"OWNER", "MEMBER", "COLLABORATOR"}
# Past contribution alone does not authorize someone to speak for the repository owner.
AFFILIATED = MAINTAINER
# A listing that says it copies another repository's issue ("Source URL: <other repo issue>").
MIRROR_MARKER = re.compile(r"(source\s*url|original\s*(link|issue|url)|原始链接|mirror(ed)?\s*(of|from|notice)|\bmirror\b)", re.I)
ANY_ISSUE_URL = re.compile(r"https://github\.com/([A-Za-z0-9-]{1,39})/([A-Za-z0-9._-]{1,100})/issues/\d+")
# A relay board's copy: the title leads with another repository's issue, then the original title
# (live scan 2026-12-16: "[BOUNTY $50] madin-ll/bounty-pipeline-e2e-verify#1 — 💎 Bounty $50: …",
# posted with a 10% "commission courtier"; its body labels the source link "Lien :").
RELAY_TITLE = re.compile(r"^(?:\s*\[[^\]\n]{0,40}\])*\s*"                   # leading tags: [BOUNTY $50]
                         r"([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/([A-Za-z0-9._-]{1,100})#\d+\s*[—–-]")

# Sub-symbolic layer: explicit, bounded weights (sum of positive weights = 1.0).
WEIGHTS = {
    "reward": 0.25,       # log-scaled stated cash reward
    "freshness": 0.20,    # newer listings have fewer competitors
    "low_competition": 0.25,
    "repo_health": 0.15,
    "rail_trust": 0.10,   # known payout rail or maintainer-posted bounty
    "scope_clarity": 0.05,
}
PURSUE_AT, WATCH_AT = 0.55, 0.35  # score bars for PURSUE_NOW / NEEDS_HUMAN and for WATCH
DORMANT_DAYS = 120
OWNER_TRAP_MIN = 2      # trap listings from one owner before every listing of that owner is vetoed
DOUBT_BELOW = 0.2       # a mature learned layer below this sends a PURSUE_NOW to a person instead
OVER_VETO_ABOVE = 0.9   # a mature learned layer above this flags a content veto for review
FEEDBACK_WEIGHT = 5.0   # a person's label counts this many times a rule's weak label
MODALITIES = ("text", "labels", "activity", "linked_prs", "repo", "rail")
# Modalities whose vetoes (crowded/assigned, open PR, dormant/archived repo) must have been
# observed, not just unobserved-and-silent, before a listing may be PURSUE_NOW.
GATE_MODALITIES = ("activity", "linked_prs", "repo")


# ---- Data structures ---------------------------------------------------------------

@dataclass
class Perception:
    modality: str
    observed: bool
    signals: dict = field(default_factory=dict)


@dataclass
class Decision:
    id: str
    url: str
    title: str
    decision: str
    score: float
    confidence: float
    reasons: list
    actions: list
    stage_reached: int
    modalities: dict
    reward_usd: float | None
    rail: str | None
    first_seen: str | None = None
    fresh: bool = False
    rules: list = field(default_factory=list)       # symbolic rules that vetoed it (base names)
    p_offer: float | None = None                    # learned layer's probability of a genuine paid offer
    graph: dict = field(default_factory=dict)       # facts retrieved from the knowledge graph
    deliberation: dict | None = None                # explicit checks, for listings that ask for a person

    def as_dict(self):
        return {k: getattr(self, k) for k in self.__dataclass_fields__}


# ---- Effector: GitHub reader (read-only, budgeted) ----------------------------------

class GitHubReader:
    """Minimal read-only GitHub REST client with a hard request budget."""

    def __init__(self, token: str | None, budget: int = 150, timeout: float = 12.0):
        self.token = token
        self.budget = budget
        self.used = 0
        self.timeout = timeout
        self.errors: list[str] = []

    def get(self, path: str):
        if self.used >= self.budget:
            raise BudgetExhausted(path)
        self.used += 1
        req = urllib.request.Request(API + path, headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "garcar-opportunity-engine/1.0",
            "X-GitHub-Api-Version": "2022-11-28",
            **({"Authorization": "Bearer " + self.token} if self.token else {}),
        })
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read(4_000_001)
                if len(raw) > 4_000_000:
                    raise ValueError("response too large")
                return json.loads(raw)
        except (OSError, http.client.HTTPException, ValueError) as exc:
            # OSError covers URLError, HTTPError, timeouts and connection resets;
            # HTTPException covers IncompleteRead and other truncated responses.
            self.errors.append("%s: %s" % (path, type(exc).__name__))
            return None

    def remaining(self) -> int:
        return max(0, self.budget - self.used)


class BudgetExhausted(Exception):
    pass


MAX_LIST_PAGES = 3


def get_list(reader, path: str, expected: int | None = None):
    """Fetch a paginated list endpoint. Returns (items, complete); items is None when the
    first page failed. complete is False when a later page failed or the page cap was hit."""
    items: list = []
    sep = "&" if "?" in path else "?"
    for page in range(1, MAX_LIST_PAGES + 1):
        try:
            data = reader.get("%s%sper_page=100&page=%d" % (path, sep, page))
        except BudgetExhausted:
            if page == 1:
                raise
            return items, False
        if not isinstance(data, list):
            return (None, False) if page == 1 else (items, False)
        items.extend(data)
        # Only a short page proves the end: a count from the search snapshot can be stale.
        if len(data) < 100:
            return items, True
    return items, False


# ---- Hierarchical memory ------------------------------------------------------------

class Memory:
    """Long-term memory in one SQLite file, in tiers (as in MemGPT and the Common Model of Cognition):

    * episodic: every listing's history across runs (listing_memory) and one record per run (episodes);
    * declarative: the knowledge graph (rhns.graph), including repository snapshots;
    * procedural: rule and evidence-step statistics (rhns.procedural) and the learned layer's weights.

    Writes stay in one transaction until commit(), so a run that fails part-way leaves the stored
    memory exactly as the last complete run left it. forget() keeps the file bounded."""

    def __init__(self, path: str | None):
        if path:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.con = sqlite3.connect(path or ":memory:")
        self.con.execute(
            "CREATE TABLE IF NOT EXISTS listing_memory (id TEXT PRIMARY KEY, first_seen TEXT, "
            "last_seen TEXT, last_decision TEXT, last_claims INTEGER, runs INTEGER)")
        cols = {r[1] for r in self.con.execute("PRAGMA table_info(listing_memory)")}
        for col, kind in (("row_json", "TEXT"), ("last_rules", "TEXT"), ("last_score", "REAL"), ("last_p_offer", "REAL")):
            if col not in cols:
                self.con.execute("ALTER TABLE listing_memory ADD COLUMN %s %s" % (col, kind))
        self.graph = KnowledgeGraph(self.con)
        self.episodes = Episodes(self.con)
        self.procedural = ProceduralMemory(self.con)
        self.con.execute("CREATE TABLE IF NOT EXISTS model_meta (name TEXT PRIMARY KEY, bias REAL, updates INTEGER, "
                         "positives INTEGER, negatives INTEGER)")
        self.con.execute("CREATE TABLE IF NOT EXISTS model_weights (name TEXT, bucket INTEGER, w REAL, "
                         "PRIMARY KEY (name, bucket))")
        # Which label each listing last taught the model, so a listing seen every day is learned from once.
        self.con.execute("CREATE TABLE IF NOT EXISTS model_examples (id TEXT PRIMARY KEY, label INTEGER, source TEXT, at TEXT)")
        # Each feedback line once, with what the engine had said about the listing (for calibration).
        # pending=1: the listing's text was not in memory yet, so the label waits for its next scan.
        self.con.execute("CREATE TABLE IF NOT EXISTS feedback_log (key TEXT PRIMARY KEY, id TEXT, outcome TEXT, "
                         "usd REAL, at TEXT, engine_decision TEXT, engine_p_offer REAL, pending INTEGER DEFAULT 0)")
        if "pending" not in {r[1] for r in self.con.execute("PRAGMA table_info(feedback_log)")}:
            self.con.execute("ALTER TABLE feedback_log ADD COLUMN pending INTEGER DEFAULT 0")
        self._model = None
        # Discovery feedback: repositories whose every listing was population noise. The scanner
        # leaves them out of its next searches, so truncated result pages reach new repositories.
        self.con.execute(
            "CREATE TABLE IF NOT EXISTS discovery_exclusions (repo TEXT PRIMARY KEY, listings INTEGER, "
            "reason TEXT, until TEXT)")
        self.con.commit()

    def exclude_repos(self, entries: dict, now: datetime, days: int = 14):
        """entries: repo -> (listings, reason). Each exclusion lapses after `days`, so a repository
        that changes gets looked at again."""
        until = (now + timedelta(days=days)).isoformat(timespec="seconds")
        for repo, (listings, reason) in entries.items():
            self.con.execute(
                "INSERT INTO discovery_exclusions (repo,listings,reason,until) VALUES (?,?,?,?) "
                "ON CONFLICT(repo) DO UPDATE SET listings=excluded.listings,reason=excluded.reason,until=excluded.until",
                (repo, listings, reason, until))

    def excluded_repos(self, now: datetime, limit: int = 12) -> list:
        return [r[0] for r in self.con.execute(
            "SELECT repo FROM discovery_exclusions WHERE until > ? AND listings>=8 AND reason<>'agent_prompt_injection' ORDER BY listings DESC, repo LIMIT ?",
            (now.isoformat(timespec="seconds"), limit))]

    def pending(self, exclude: set, now: datetime, max_age_days: int = 45, limit: int = 15) -> list:
        """Listings still worth a look (WATCH / NEEDS_HUMAN / PURSUE_NOW) that discovery no longer
        returns, e.g. because they aged out of the search date window. Newest first."""
        since = (now - timedelta(days=max_age_days)).isoformat(timespec="seconds")
        out, seen = [], {id_.lower() for id_ in exclude}
        for id_, raw in self.con.execute(
                "SELECT id,row_json FROM listing_memory WHERE last_decision IN (?,?,?) AND row_json IS NOT NULL "
                "AND first_seen >= ? ORDER BY last_seen DESC", (WATCH, NEEDS_HUMAN, PURSUE_NOW, since)):
            if id_.lower() in seen:
                continue
            try:
                r = json.loads(raw)
            except ValueError:
                continue
            if (isinstance(r, dict) and str(r.get("id")).lower() == id_.lower()
                    and isinstance(r.get("url"), str)):
                out.append(dict(r, id=id_.lower()))
                seen.add(id_.lower())
            if len(out) >= limit:
                break
        return out

    def recall(self, id_: str):
        row = self.con.execute(
            "SELECT first_seen,last_decision,last_claims,runs FROM listing_memory WHERE id=?",
            (self.canonical_id(id_),)).fetchone()
        return None if row is None else dict(zip(("first_seen", "last_decision", "last_claims", "runs"), row))

    def remember(self, d: Decision, claims: int | None, at: str, row: dict | None = None):
        row_json = json.dumps(row, ensure_ascii=False)[:20000] if isinstance(row, dict) else None
        self.con.execute(
            "INSERT INTO listing_memory (id,first_seen,last_seen,last_decision,last_claims,runs,row_json,"
            "last_rules,last_score,last_p_offer) VALUES (?,?,?,?,?,1,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
            "last_seen=excluded.last_seen,last_decision=excluded.last_decision,"
            "last_claims=COALESCE(excluded.last_claims,listing_memory.last_claims),runs=listing_memory.runs+1,"
            "row_json=COALESCE(excluded.row_json,listing_memory.row_json),last_rules=excluded.last_rules,"
            "last_score=excluded.last_score,last_p_offer=excluded.last_p_offer",
            (self.canonical_id(d.id), at, at, d.decision, claims, row_json, json.dumps(d.rules), d.score, d.p_offer))

    def row_for(self, id_: str):
        got = self.con.execute("SELECT row_json FROM listing_memory WHERE id=?", (self.canonical_id(id_),)).fetchone()
        try:
            row = json.loads(got[0]) if got and got[0] else None
        except ValueError:
            return None
        return row if (isinstance(row, dict) and str(row.get("id")).lower() == id_.lower()
                       and has_listing_text(row)) else None

    def verdict(self, id_: str):
        """The engine's last verdict on a listing: (decision, rules) or None."""
        got = self.con.execute("SELECT last_decision,last_rules FROM listing_memory WHERE id=?", (self.canonical_id(id_),)).fetchone()
        if got is None:
            return None
        try:
            rules = json.loads(got[1]) if got[1] else []
        except ValueError:
            rules = []
        return got[0], [r for r in rules if isinstance(r, str)]

    # ---- procedural memory: the learned layer's parameters ----------------------------
    def model(self, name: str = "p_offer") -> learner.OnlineLogit:
        if self._model is None:
            meta = self.con.execute("SELECT bias,updates,positives,negatives FROM model_meta WHERE name=?",
                                    (name,)).fetchone()
            weights = dict(self.con.execute("SELECT bucket,w FROM model_weights WHERE name=?", (name,)))
            self._model = learner.OnlineLogit(weights, *(meta or (0.0, 0, 0, 0)))
        return self._model

    def save_model(self, model: learner.OnlineLogit, name: str = "p_offer"):
        self.con.execute("INSERT OR REPLACE INTO model_meta (name,bias,updates,positives,negatives) VALUES (?,?,?,?,?)",
                         (name, model.bias, model.updates, model.positives, model.negatives))
        self.con.execute("DELETE FROM model_weights WHERE name=?", (name,))
        self.con.executemany("INSERT INTO model_weights (name,bucket,w) VALUES (?,?,?)",
                             ((name, j, w) for j, w in model.w.items()))

    def trained_label(self, id_: str):
        got = self.con.execute("SELECT label,source FROM model_examples WHERE lower(id)=lower(?) "
                               "ORDER BY (source='feedback') DESC, at DESC LIMIT 1", (id_,)).fetchone()
        return (got[0], got[1]) if got else (None, None)

    def mark_trained(self, id_: str, label: int, source: str, at: str):
        self.con.execute("DELETE FROM model_examples WHERE lower(id)=lower(?)", (id_,))
        self.con.execute("INSERT INTO model_examples (id,label,source,at) VALUES (?,?,?,?)",
                         (id_.lower(), label, source, at))

    # ---- recursion over outcomes: a person's feedback ---------------------------------
    def canonical_id(self, id_: str) -> str:
        """The listing as the scanner stored it. GitHub owner and repository names ignore case, so
        feedback typed as acme/lib matches the stored Acme/Lib listing."""
        got = self.con.execute("SELECT id FROM listing_memory WHERE lower(id)=lower(?) ORDER BY last_seen DESC, id LIMIT 1",
                               (id_,)).fetchone()
        return got[0] if got else id_.lower()

    def ingest_feedback(self, entries: list, now: datetime) -> dict:
        """Learn from feedback not seen before: facts in the knowledge graph (an owner who paid, a scam),
        confirmation or contradiction of the rules that judged the listing an offer or not, and a strong
        label for the learned layer, kept pending until the listing's text is in memory. The same
        outcome for the same listing is one observation; a later line can only correct its amount."""
        at = now.isoformat(timespec="seconds")
        model, examples, new, updated = self.model(), [], 0, 0
        for e in entries:
            key = feedback_io.entry_key(e)
            id_ = self.canonical_id(e["id"])
            owner, repo = id_.split(":", 1)[1].rsplit("/issues/", 1)[0].split("/", 1)
            ttl = 730 if e["outcome"] == "paid" else 365
            source = "feedback:" + id_.lower()
            entities = (listing_node(id_), repo_node(owner + "/" + repo), owner_node(owner))
            got = self.con.execute("SELECT key,usd FROM feedback_log WHERE lower(id)=lower(?) AND outcome=? "
                                   "ORDER BY at DESC,rowid DESC LIMIT 1", (id_, e["outcome"])).fetchone()
            if got is not None:
                if e.get("usd") is not None and got[1] != e["usd"]:
                    self.con.execute("UPDATE feedback_log SET usd=? WHERE key=?", (e["usd"], got[0]))
                    for entity in entities:
                        self.graph.fact(entity, e["outcome"], source, now, e["usd"], ttl)
                    updated += 1
                continue
            new += 1
            label = 1 if e["outcome"] in ("paid", "real") else 0
            row = self.row_for(id_)
            said = self.con.execute("SELECT last_decision,last_p_offer FROM listing_memory WHERE id=?",
                                    (id_,)).fetchone() or (None, None)
            self.con.execute("INSERT INTO feedback_log (key,id,outcome,usd,at,engine_decision,engine_p_offer,pending) "
                             "VALUES (?,?,?,?,?,?,?,?)",
                             (key, id_, e["outcome"], e.get("usd"), at, *said, int(row is None)))
            for entity in entities:
                self.graph.fact(entity, e["outcome"], source, now, e.get("usd") or 1.0, ttl)
            verdict = self.verdict(id_)
            judged = [r for r in (verdict[1] if verdict and verdict[0] == SKIP else []) if r in FEEDBACK_JUDGES]
            if judged:
                # Whether the offer was real says nothing about availability rules (closed, assigned,
                # already awarded): only the rules that judged it an offer or not are confirmed or contradicted.
                self.procedural.feedback(judged, confirmed=e["outcome"] in ("not_real", "scam"))
            if row is not None:
                examples.append((listing_features(row), label, FEEDBACK_WEIGHT))
                self.mark_trained(id_, label, "feedback", at)
        if examples:
            model.fit(examples, epochs=3)
            self.save_model(model)
        total, pending = self.con.execute("SELECT COUNT(*), COALESCE(SUM(pending),0) FROM feedback_log").fetchone()
        return {"new": new, "updated": updated, "learned_from": len(examples), "total": int(total),
                "pending": int(pending)}

    def pending_labels(self, id_: str) -> list:
        """Each unlearned outcome, ordered oldest first, as (feedback key, binary label)."""
        return [(key, int(outcome in ("paid", "real"))) for key, outcome in self.con.execute(
            "SELECT key,outcome FROM feedback_log WHERE lower(id)=lower(?) AND pending=1 "
            "ORDER BY at, rowid", (id_,))]

    def clear_pending(self, key: str):
        self.con.execute("UPDATE feedback_log SET pending=0 WHERE key=? AND pending=1", (key,))

    def pending_feedback(self) -> int:
        """Feedback lines still waiting for their listing's text."""
        return int(self.con.execute("SELECT COALESCE(SUM(pending),0) FROM feedback_log").fetchone()[0])

    def calibration(self) -> dict:
        """How the engine's verdicts held up against a person's outcomes: for listings it sent to a
        person, the share that were real; and the learned layer's Brier score where it had a view."""
        latest = {}  # one observation per listing: its most recent outcome
        for lid, d, o, p in self.con.execute("SELECT lower(id),engine_decision,outcome,engine_p_offer FROM feedback_log "
                                             "ORDER BY at, rowid"):
            latest[lid] = (d, o, p)
        rows = list(latest.values())
        sent = [o for d, o, _ in rows if d in (PURSUE_NOW, NEEDS_HUMAN)]
        good = sum(o in ("paid", "real") for o in sent)
        scored = [(p, 1.0 if o in ("paid", "real") else 0.0) for _, o, p in rows if p is not None]
        return {"feedback": len(rows), "sent_to_person": len(sent),
                "sent_and_real": good, "precision_sent": round(good / len(sent), 2) if sent else None,
                "missed": sum(1 for d, o, _ in rows if d in (SKIP, WATCH) and o in ("paid", "real")),
                "brier_p_offer": round(sum((p - y) ** 2 for p, y in scored) / len(scored), 3) if scored else None}

    # ---- forgetting -----------------------------------------------------------------
    def forget(self, now: datetime) -> dict:
        """Bounded memory: skipped listings unseen for 60 days are dropped (their full text after 30),
        anything unseen for 120 days goes, lapsed discovery exclusions go after 30 days, and the graph,
        the episode log and old training marks expire on their own schedules."""
        def ago(days):
            return (now - timedelta(days=days)).isoformat(timespec="seconds")
        out = {"listings": self.con.execute(
            "DELETE FROM listing_memory WHERE (last_decision=? AND last_seen<?) OR last_seen<?",
            (SKIP, ago(60), ago(120))).rowcount}
        out["listing_texts"] = self.con.execute(
            "UPDATE listing_memory SET row_json=NULL WHERE last_decision=? AND last_seen<? AND row_json IS NOT NULL",
            (SKIP, ago(30))).rowcount
        out["exclusions"] = self.con.execute("DELETE FROM discovery_exclusions WHERE until<?", (ago(30),)).rowcount
        out.update(self.graph.forget(now))
        out["episodes"] = self.episodes.forget()
        out["training_marks"] = self.con.execute("DELETE FROM model_examples WHERE at<?", (ago(365),)).rowcount
        return {k: v for k, v in out.items() if v}

    def size(self) -> dict:
        return {"listings": int(self.con.execute("SELECT COUNT(*) FROM listing_memory").fetchone()[0]),
                **{"graph_" + k: v for k, v in self.graph.size().items()},
                "episodes": self.episodes.count(),
                "model_features": len(self.model().w)}

    def commit(self):
        self.con.commit()

    def close(self):
        self.con.close()


class WorkingMemory:
    """The run's main context (MemGPT's term): knowledge paged in from long-term memory for the
    listings in play, and observations they share during the run (repository snapshots, agent
    traps seen in this scan). Discarded at the end of the run; consolidation decides what is kept."""

    def __init__(self, kg: KnowledgeGraph | None, now: datetime):
        self.kg, self.now = kg, now
        self.snapshots: dict = {}
        self.traps: dict = {}  # owner -> listing ids that asked agents for their instructions, this run
        self._facts: dict = {}
        self._trap_sources: dict = {}
        self.stats = {"facts_paged_in": 0, "snapshot_reuse": 0, "ended_from_memory": 0}

    def _facts_of(self, entity: str) -> dict:
        if entity not in self._facts:
            self._facts[entity] = self.kg.facts(entity, self.now) if self.kg is not None else {}
            self.stats["facts_paged_in"] += len(self._facts[entity])
        return self._facts[entity]

    def note_trap(self, owner: str, listing_id: str) -> bool:
        """True if this is new to working memory."""
        seen = self.traps.setdefault(owner.lower(), set())
        listing_id = listing_id.lower()
        if listing_id in seen:
            return False
        seen.add(listing_id)
        return True

    def signals(self, row: dict) -> dict:
        m = ISSUE_URL.fullmatch(str(row.get("url") or ""))
        if not m:
            return {}
        owner, repo = m[1].lower(), (m[1] + "/" + m[2]).lower()
        of, rf = self._facts_of(owner_node(owner)), self._facts_of(repo_node(repo))
        lf = self._facts_of(listing_node(row["id"]))
        if owner not in self._trap_sources:
            self._trap_sources[owner] = {s.lower() for s in self.kg.sources(owner_node(owner), "authorized_agent_trap", self.now)} if self.kg else set()
        traps = (self._trap_sources[owner] | self.traps.get(owner, set())) - {row["id"].lower()}

        def n(facts, kind):
            return (facts.get(kind) or {}).get("count", 0)

        return {"owner_traps": len(traps), "payer_history": n(of, "paid"),
                "paid_by_you": n(of, "paid"),
                "flagged_scam": n(of, "scam"),
                "listing_feedback": next((k for k in ("scam", "not_real", "paid", "real") if n(lf, k)), None),
                "repo_noise": n(rf, "noise"), "repo_cash_offers": n(rf, "cash_offer")}

    def snapshot(self, repo: str):
        if repo in self.snapshots:
            self.stats["snapshot_reuse"] += 1
            return self.snapshots[repo]
        snap = self.kg.snapshot(repo, self.now) if self.kg is not None else None
        if snap is not None:
            self.snapshots[repo] = snap
            self.stats["snapshot_reuse"] += 1
        return snap

    def store_snapshot(self, repo: str, data: dict):
        self.snapshots[repo] = {k: data.get(k) for k in ("archived", "stargazers_count", "pushed_at", "fork")}
        if self.kg is not None:
            self.kg.store_snapshot(repo, data, self.now)


# ---- Perception modules --------------------------------------------------------------

def _parse_time(value):
    if not isinstance(value, str):
        return None
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _usd(amount: str):
    """USD value of an offered amount, or None for crypto units (evidence of cash, no fixed price)."""
    t = amount.lower().replace(" ", "")
    if re.search(r"(sats?|btc|eth)$", t):
        return None
    m = re.search(r"(\d[\d,]*(?:\.\d+)?)(k?)", t)
    if not m:
        return None
    try:
        value = float(m.group(1).replace(",", ""))
    except ValueError:
        return None
    return value * 1000 if m.group(2) == "k" else value  # EUR/GBP taken at par: a scoring scale, not a quote


CODE_SPAN = re.compile(r"\x60\x60\x60.*?(?:\x60\x60\x60|$)|\x60[^\x60\n]*\x60|<code\b[^>]*>.*?(?:</code\s*>|$)", re.S | re.I)
# Generic bot onboarding instructions and product prices are not an issue-specific offer.
OPIRE_HELP = re.compile(r"<details\b[^>]*>\s*<summary\b[^>]*>\s*This repo is using Opire\b.*?(?:</details\s*>|$)",
                        re.I | re.S)
# A product's price is the phrase and the amount right after it ("Subscription price: $20/month",
# "paid tool, US$9"). A reward word ends the search for that amount, so a reward stated on the same
# line keeps its own ("[Bounty $300] Fix subscription price rounding"). So does an amount that a reward
# noun names ("Fix product page crash, $300 bounty"), unless the noun brings its own ("price $40, bounty $300").
_NAMED_REWARD = (r"%s[^\w\n.;!?$€£]{0,3}(?:(?:bount(?:y|ies)|rewards?|prize|payout)\b|💎|💰|💵)"
                 r"(?![^\n.;!?]{0,12}?%s)" % (_AMOUNT, _AMOUNT))
# "Paid" beside a billing period is still the price ("Subscription price paid monthly: $20", "paid $20/month").
_PERIOD = r"(?:(?:month|week|year|quarter|annual|dai)ly\b|(?:/|\b(?:per|an?|each|every))\s*(?:mo|month|week|year|yr|quarter|day|seat|user)\b)"
_BILLED = (r"\b(?:paid|pays?|payments?|payable)\b(?=[^\n.;!?$€£\d]{0,12}?%s|[^\n.;!?$€£\d]{0,12}?%s\s*%s)"
           % (_PERIOD, _AMOUNT, _PERIOD))
PRODUCT_PRICE = re.compile(r"\b(?:maker disclosure|paid (?:tool|product|software|subscription)|"
                           r"product (?:price|page)|subscription price|purchase price)\b"
                           r"(?:(?:%s|(?!%s)[^\n.;!?]){0,25}?(?!%s)(?P<price>%s))?"
                           % (_BILLED, _REWARD_WORD, _NAMED_REWARD, _AMOUNT), re.I)
# The amount can also stand right before the phrase ("$20 subscription price", "$20 or $200 subscription
# price"), unless a reward noun named it first ("Bounty $300 subscription price fix").
PRICE_BEFORE = re.compile(r"(?:%s\s*%s?\s*(?:\bor\b|\bto\b|[-–/])\s*){0,4}(?P<price>%s)\s*%s?\s*"
                          r"\b(?:paid (?:tool|product|software|subscription)|"
                          r"(?:product|subscription|purchase) price)\b" % (_AMOUNT, _PERIOD, _AMOUNT, _PERIOD), re.I)
# A price is often one of several ("$20/month or $200/year, paid monthly"). The next amount is a price too,
# unless a reward word after it claims it ("price $20, and $300 paid for a fix"): one that isn't about billing
# and brings no amount of its own. Beside a billing period, only a reward noun claims it.
_CLAIM = r"[^\n.;!?$€£\d]{0,25}?%s(?![^\n.;!?]{0,12}?" + _AMOUNT + ")"
_CLAIMED = _CLAIM % (r"(?!%s|payments?\b(?!\s+(?:for|on|upon|once|when|after|if)\b))%s" % (_BILLED, _REWARD_WORD))
_NOUN_CLAIMED = _CLAIM % r"(?:\b(?:bount(?:y|ies)|rewards?|prize|payout|awarded)\b|💎|💰|💵)"
_GAP = r"(?:%s|(?!%s)[^\n.!?$€£\[\]%%s]){1,40}?" % (_BILLED, _REWARD_WORD)
NEXT_PRICE = re.compile(r"(?:%s(?=%s\s*%s)(?!%s\s*%s%s)|%s(?!%s%s))%s" % (
    _GAP % "", _AMOUNT, _PERIOD, _AMOUNT, _PERIOD, _NOUN_CLAIMED, _GAP % "()", _AMOUNT, _CLAIMED, _AMOUNT), re.I)
_NAMED_BEFORE = re.compile(r"(?:\b(?:bount(?:y|ies)|rewards?|prize|payout)\b|💎|💰|💵)[^\n.;!?$€£\d]{0,12}$", re.I)


def _without_prices(text: str) -> str:
    """Blank out product prices, not the lines they are on: a reward beside a price still counts. The
    blank keeps the text's length, so the distance between a reward word and its amount is unchanged."""
    for pattern in (PRICE_BEFORE, PRODUCT_PRICE):
        out, done, pos = [], 0, 0
        while m := pattern.search(text, pos):
            pos = m.end()
            # Only the few characters before the amount can hold the noun that names it.
            if pattern is PRICE_BEFORE and _NAMED_BEFORE.search(text[max(0, m.start() - 24):m.start()]):
                continue
            while m["price"] and (more := NEXT_PRICE.match(text, pos)):
                pos = more.end()
            out += [text[done:m.start()], " " * (pos - m.start())]
            done = pos
        text = "".join(out) + text[done:]
    return text


def offered_amounts(title: str, body: str, extra_text: str = "") -> list:
    """Cash amounts stated as this issue's reward, as [{"source", "amount", "usd"}]. Text quoted as code
    ("`We offer rewards up to $50,000`" from a README) is a quotation, not this issue's offer."""
    title, body, extra_text = (_without_prices(CODE_SPAN.sub(" ", OPIRE_HELP.sub(" ", t)))
                               for t in (title, body, extra_text))
    found = [("title", m.group("a")) for m in TITLE_AMOUNT.finditer(title)]
    for source, text in (("title", title), ("body", body), ("comments", extra_text)):
        for m in OFFERED_AMOUNT.finditer(text):
            if AGGREGATE_FIGURE.match(text, m.end("a1") if m.group("a1") else m.end("a2")):
                continue
            found.append((source, m.group("a1") or m.group("a2")))
    out, seen = [], set()
    for source, amount in found:
        usd = _usd(amount)
        if usd is not None and not 1 <= usd <= MAX_ISSUE_REWARD_USD:
            continue
        key = (source, amount.strip().lower())
        if key not in seen:
            seen.add(key)
            out.append({"source": source, "amount": amount.strip(), "usd": usd})
    return out


def perceive_text(row: dict, extra_text: str = "") -> Perception:
    """extra_text: stage-2 comments by maintainers or bounty bots (e.g. Algora's "💎 $250 bounty")."""
    sig = row.get("signals") or {}
    title = str(row.get("title") or "")
    body = str(sig.get("body_excerpt") or "")
    text = title + "\n" + body + "\n" + extra_text
    offers = offered_amounts(title, body, extra_text)
    usd = [o["usd"] for o in offers if o["usd"] is not None]
    cash_stated = bool(offers) or structured_reward(row) is not None
    m = ISSUE_URL.fullmatch(str(row.get("url") or ""))
    own_repo = (m[1] + "/" + m[2]).lower() if m else ""
    external = {(a + "/" + b).lower() for a, b in ANY_ISSUE_URL.findall(body)} - {own_repo}
    relay = RELAY_TITLE.match(title)
    relayed = bool(relay) and (relay[1] + "/" + relay[2]).lower() != own_repo
    return Perception("text", True, {
        "mirror_of_external_issue": bool(MIRROR_MARKER.search(body) and external) or relayed,
        "rails_named": sum(bool(rx.search(text)) for _, rx in RAILS),
        "noise_title": bool(NOISE_TITLE.search(title)),
        # A non-cash word in the title ("Fix NFT metadata parser") only means a non-cash reward
        # when no cash amount is stated anywhere; a bracketed token amount ("[50 JNZ]") always does.
        "non_cash_only": (bool(NON_CASH_REWARD.search(title)) and not cash_stated) or any(
            m.group(1).lower() not in CASH_TICKERS for m in TOKEN_TITLE.finditer(title)),
        "cash_stated": cash_stated,
        "offers": offers[:5],
        "offer_in_trusted_comment": any(o["source"] == "comments" for o in offers),
        "report_already_filed": bool(REPORT_ALREADY_FILED.search(
            title + "\n" + body + "\n" + " ".join(map(str, sig.get("labels") or [])))),
        "relayed_notice": bool(NOTICE_TITLE.search(title)),
        "agent_secret_request": bool(AGENT_SECRET_REQUEST.search(title + "\n" + body + "\n" + extra_text))
        or bool(AGENTS_ONLY.search(title + "\n" + " ".join(map(str, sig.get("labels") or [])))),
        "funding_request": bool(FUNDING_REQUEST.search(title + "\n" + body)),
        "test_fixture": bool(TEST_FIXTURE_TITLE.search(title)) or bool(m and TEST_FIXTURE_REPO.search(m[2])),
        "offered_usd": max(usd) if usd else None,
        "claim_or_submission": bool(CLAIM_LISTING.search(title + "\n" + body[:300])),
        "news_feed": bool(FEED_MARKER.search(body)),
        "bounty_as_code": bool(BOUNTY_AS_CODE.search(title)),
        "title_states_amount": any(o["source"] == "title" for o in offers),
        "awaits_comment_evidence": any(str(q).startswith("algora") or q=="opire_comments" for q in (sig.get("discovered_by") or [])),
        "solicitation": bool(SOLICITATION.search(body)),
        "has_acceptance_criteria": bool(re.search(r"(acceptance criteria|definition of done|expected behavio|- \[ \])", body, re.I)),
        "body_chars": len(body),
    })


def perceive_labels(row: dict) -> Perception:
    labels = (row.get("signals") or {}).get("labels")
    if not isinstance(labels, list):
        return Perception("labels", False)
    names = [str(x).lower() for x in labels]
    return Perception("labels", True, {
        "bounty_label": any("bounty" in n for n in names),
        "blocked": any(n in ("wontfix", "won't fix", "invalid", "duplicate", "on hold", "blocked") for n in names),
        "maintainer_only": any("maintainer" in n or "internal" in n for n in names),
        "names": names[:12],
    })


def perceive_rail(row: dict, extra_text: str = "") -> Perception:
    """The payout platform, from the body, labels, trusted comments and URL. A platform named only in
    the title is not evidence: a relay board copies the original's "💎 Bounty" title, and the real
    platform shows up in its label or its bot's comment."""
    sig = row.get("signals") or {}
    text = " ".join([str(sig.get("body_excerpt") or ""), " ".join(map(str, sig.get("labels") or [])),
                     extra_text, str(row.get("url") or "")])
    rail = next((name for name, rx in RAILS if rx.search(text)), None)
    in_title = None if rail else next((name for name, rx in RAILS if rx.search(str(row.get("title") or ""))), None)
    posted_by_maintainer = sig.get("author_association") in MAINTAINER
    return Perception("rail", True, {"rail": rail, "rail_named_in_title_only": in_title,
                                     "posted_by_maintainer": posted_by_maintainer})


AWARD_CONDITION = re.compile(r"\b(?:not|never|nobody|no one|pending|if|whether|until|yet|"
                             r"will|would|could|might|should|once)\b", re.I)
# A Markdown quote ("> ...") or a line that opens a quotation is someone else's words.
QUOTED_LINE = re.compile(r"[^\w@>\"'“‘]*[>\"'“‘]")
# A single quote opens a quotation only before a word and closes one only after it: "we've" and "devs'" do neither
# from inside a word.
QUOTED_SPAN = re.compile(r"[\"“][^\"“”\n]*[\"”]|(?<!\w)['‘](?=\S)[^\n]{0,2000}?(?<=\S)['’](?!\w)")
# Clauses end at a semicolon or a sentence end, not at a comma: a conditional opener
# ("Once merged, @dev has been awarded $50") stays in the clause it qualifies.
CLAUSE_END = re.compile(r";|[.!](?=\s|$)")


def award_clauses(body: str) -> list:
    """The clauses of a comment that state an award was made, or []."""
    # Reject conditional, negative, quoted and interrogative notices rather than matching a
    # positive-looking substring in them. A standalone affirmative notice can close the listing,
    # also when a separate clause on its line adds something ("@dev has been awarded $300; we will close this").
    found = []
    for line in CODE_SPAN.sub(" ", body).splitlines():
        if "?" in line or QUOTED_LINE.match(line):
            continue
        for clause in CLAUSE_END.split(QUOTED_SPAN.sub(" ", line)):
            if AWARD_CONDITION.search(clause):
                continue
            if AWARD_NOTICE.match(re.sub(r"^[^\w@>\"']*(?:(?:the|we|have)\s+)*", "", clause, flags=re.I)):
                found.append(clause)
    return found


def perceive_activity(row: dict, comments: list | None, now: datetime, complete: bool = True) -> Perception:
    """complete=False means only some comment pages were read: counts are lower bounds, so they
    can still veto (crowded) but the modality does not count as observed."""
    sig = row.get("signals") or {}
    assignees = sig.get("assignees")
    assigned = bool(assignees) if isinstance(assignees, int) else None
    if comments is None:
        count = sig.get("comments")
        return Perception("activity", False, {"comment_count": count if isinstance(count, int) else None,
                                              "assigned": assigned, "state": sig.get("state")})
    claims, maintainer_replies, last_claim, award, award_usd, award_platform = 0, 0, None, False, None, None
    opire_context = (perceive_rail(row).signals.get("rail") == "opire"
                     or any(_bounty_bot(c) == "opire" for c in comments))
    for c in comments:
        body = str((c or {}).get("body") or "")
        if CLAIM_COMMENT.search(body) or (opire_context and re.fullmatch(r"\s*/try\s*", body, re.I)):
            claims += 1
            last_claim = (c or {}).get("created_at") or last_claim
        if (c or {}).get("author_association") in MAINTAINER:
            maintainer_replies += 1
        awarded = award_clauses(body) if _trusted_comment(c) else []
        if awarded:
            # Ends this listing; an award notice is not settlement evidence for its owner.
            award = True
            award_platform = _bounty_bot(c) or award_platform
            # Only the amount in the notice itself: another in the comment may be an estimate or another issue's.
            amount = next(filter(None, (re.search(_AMOUNT, clause, re.I) for clause in awarded)), None)
            award_usd = _usd(amount.group(0)) if amount else award_usd
    return Perception("activity", complete, {
        "comment_count": len(comments),
        "claims": claims,
        "maintainer_replies": maintainer_replies,
        "assigned": assigned,
        "state": sig.get("state"),
        "last_claim_at": last_claim,
        "award_notice": award,
        "award_platform": award_platform,
        "award_usd": award_usd,
    })


def perceive_linked_prs(timeline: list | None, complete: bool = True) -> Perception:
    if timeline is None:
        return Perception("linked_prs", False)
    open_prs, merged_or_closed = set(), set()
    for ev in timeline:
        if not isinstance(ev, dict) or ev.get("event") != "cross-referenced":
            continue
        issue = ((ev.get("source") or {}).get("issue") or {})
        if "pull_request" not in issue:
            continue
        key = issue.get("html_url") or issue.get("number")
        (open_prs if issue.get("state") == "open" else merged_or_closed).add(key)
    return Perception("linked_prs", complete, {"open_prs": len(open_prs), "closed_prs": len(merged_or_closed)})


def perceive_repo(repo: dict | None, now: datetime) -> Perception:
    if not isinstance(repo, dict):
        return Perception("repo", False)
    pushed = _parse_time(repo.get("pushed_at"))
    return Perception("repo", True, {
        "archived": bool(repo.get("archived")),
        "stars": int(repo.get("stargazers_count") or 0),
        "days_since_push": (now - pushed).days if pushed else None,
        "fork": bool(repo.get("fork")),
    })


# ---- Neuro-symbolic decision ---------------------------------------------------------

def _score(p: dict, row: dict, now: datetime, graph: dict | None = None) -> tuple[float, dict]:
    reward = reward_usd(row, p)
    parts = {}
    parts["reward"] = min(1.0, math.log10(reward + 1) / 4.0) if isinstance(reward, (int, float)) and reward > 0 else 0.0
    created = _parse_time((row.get("signals") or {}).get("created_at"))
    age_days = (now - created).days if created else None
    parts["freshness"] = 0.3 if age_days is None else max(0.0, 1.0 - age_days / 30.0)
    act = p["activity"].signals
    claims = act.get("claims")
    if claims is None:
        cc = act.get("comment_count")
        parts["low_competition"] = 0.4 if cc is None else max(0.0, 1.0 - cc / 8.0)
    else:
        parts["low_competition"] = max(0.0, 1.0 - claims / 4.0)
    repo = p["repo"].signals
    if p["repo"].observed:
        dsp = repo.get("days_since_push")
        recency = 0.0 if dsp is None else max(0.0, 1.0 - dsp / 60.0)
        popularity = min(1.0, math.log10(repo.get("stars", 0) + 1) / 3.0)
        parts["repo_health"] = 0.6 * recency + 0.4 * popularity
    else:
        parts["repo_health"] = 0.3
    rail = p["rail"].signals
    # Payout history on record for the owner (an award seen, or a person's "paid") is trust like a rail.
    trusted = rail.get("rail") or rail.get("posted_by_maintainer") or (graph or {}).get("payer_history")
    parts["rail_trust"] = 1.0 if trusted else 0.2
    parts["scope_clarity"] = 1.0 if p["text"].signals.get("has_acceptance_criteria") else 0.3
    total = sum(WEIGHTS[k] * v for k, v in parts.items())
    return round(total, 3), {k: round(v, 3) for k, v in parts.items()}


def _norm_title(title: str) -> str:
    t = re.sub(r"\[[^\]]*\]|[^a-z0-9 ]", " ", title.lower())
    return " ".join(t.split())[:80]


def population_signals(rows: list) -> dict:
    """Signals that only exist across the whole scan: bulk-posting repos and owners, and mirrored
    titles. For a title posted in several repositories, the earliest listing is kept as the likely
    original ("mirrored" maps title -> its id); only the later copies are vetoed."""
    per_repo, per_owner, by_title = {}, {}, {}
    for r in rows:
        m = ISSUE_URL.fullmatch(r.get("url") or "")
        if not m:
            continue
        repo = (m[1] + "/" + m[2]).lower()
        per_repo[repo] = per_repo.get(repo, 0) + 1
        per_owner.setdefault(m[1].lower(), set()).add((repo, r.get("id")))
        by_title.setdefault(_norm_title(str(r.get("title") or "")), []).append((repo, r))
    mirrored = {}
    for t, entries in by_title.items():
        if len(t) > 12 and len({repo for repo, _ in entries}) > 1:
            first = min(entries, key=lambda e: (str((e[1].get("signals") or {}).get("created_at") or "9999"), e[1]["id"]))
            mirrored[t] = first[1]["id"]
    owners = {o: {"listings": len(v), "repos": len({repo for repo, _ in v})} for o, v in per_owner.items()}
    return {"per_repo": per_repo, "per_owner": owners, "mirrored": mirrored}


BULK_LISTINGS = 6  # listings from one repo (or one owner across repos) in a single scan


def structured_reward(row: dict):
    """A reward the source states as data (a platform API's amount field), or None. For a GitHub
    issue, the scanner's reward_max_usd is only its own regex guess at the text, made without the
    checks offered_amounts() applies (code quotations, reward context, program totals), so the
    engine's reading of the text is the only evidence there."""
    reward = row.get("reward_max_usd")
    if row.get("platform") == "github" or not isinstance(reward, (int, float)) or isinstance(reward, bool):
        return None
    return reward


def reward_evidence(p: dict, row: dict) -> str:
    """How strongly the listing shows that cash is on offer: "cash" (an amount is stated),
    "rail" (a known paying bounty platform), "label" (a bounty label only) or "none"."""
    if p["text"].signals.get("cash_stated"):
        return "cash"
    if p["rail"].signals.get("rail"):
        return "rail"
    if p["labels"].signals.get("bounty_label"):
        return "label"
    return "none"


def reward_usd(row: dict, p: dict):
    """The listing's own structured reward, else the largest amount offered in its text."""
    reward = structured_reward(row)
    return reward if reward is not None else p["text"].signals.get("offered_usd")


def has_listing_text(row: dict) -> bool:
    sig = row.get("signals") or {}
    return bool(str(row.get("title") or "").strip() or str(sig.get("body_excerpt") or "").strip())


def listing_features(row: dict) -> dict:
    """Stage-1 features for the learned layer: the words of the title, body and labels plus a few
    cues. One function serves prediction and training, so the two always see the same features."""
    sig = row.get("signals") or {}
    p = {"text": perceive_text(row), "labels": perceive_labels(row), "rail": perceive_rail(row)}
    usd = reward_usd(row, p)
    cues = {"rail": p["rail"].signals.get("rail") or "none", "evidence": reward_evidence(p, row),
            "assoc": str(sig.get("author_association") or "unknown").lower(),
            "usd": "none" if usd is None else ("<100" if usd < 100 else "<1k" if usd < 1000 else "1k+"),
            "criteria": bool(p["text"].signals.get("has_acceptance_criteria")),
            "body": "short" if p["text"].signals.get("body_chars", 0) < 200 else "long"}
    return learner.hash_features(learner.feature_names(row.get("title"), sig.get("body_excerpt"),
                                                       sig.get("labels"), cues))


def symbolic_vetoes(p: dict, row: dict, own_owners: set, population: dict | None = None,
                    graph: dict | None = None) -> list:
    t, lab, act, prs, repo = (p[m].signals for m in ("text", "labels", "activity", "linked_prs", "repo"))
    m = ISSUE_URL.fullmatch(row.get("url") or "")
    owner, name = (m[1], m[2]) if m else ("", "")
    g = graph or {}
    vetoes = []
    if owner and owner.lower() in own_owners:
        vetoes.append("own_repository")
    # A person's own feedback comes first: it outranks every inference below.
    if g.get("listing_feedback") in ("not_real", "scam"):
        vetoes.append("you_marked_it_" + g["listing_feedback"])
    elif g.get("listing_feedback") == "paid":
        vetoes.append("you_were_paid_for_it")
    if g.get("flagged_scam"):
        vetoes.append("owner_marked_scam_by_you")
    # Knowledge graph, multi-hop: an owner whose people posted listings that asked agents for their
    # instructions is not trusted anywhere, unless it has paid you before (your own record, not a
    # platform's notice). One trap listing is not a pattern; the trap listing itself is vetoed below.
    if (g.get("owner_traps", 0) >= OWNER_TRAP_MIN and not g.get("paid_by_you")
            and not t.get("agent_secret_request")):
        vetoes.append("owner_published_agent_traps(%d)" % g["owner_traps"])
    known_rail = bool(p["rail"].signals.get("rail"))
    if name and AGGREGATOR_REPO.search(name) and not known_rail:
        vetoes.append("bounty_aggregator_repo")
    if population and m:
        n = population["per_repo"].get((owner + "/" + name).lower(), 0)
        if n >= BULK_LISTINGS and not known_rail:
            vetoes.append("bulk_listing_repo(%d)" % n)
        # One owner spreading many listings over several repos, none stating an amount
        # (live scan 2026-12-15: 11 "[Intern]" tasks, each in its own repository).
        o = (population.get("per_owner") or {}).get(owner.lower()) or {}
        if (o.get("listings", 0) >= BULK_LISTINGS and o.get("repos", 0) >= 2 and not known_rail
                and not t.get("cash_stated")):
            vetoes.append("bulk_listing_owner(%d)" % o["listings"])
        original = population["mirrored"].get(_norm_title(str(row.get("title") or "")))
        if original is not None and original != row.get("id"):
            vetoes.append("mirrored_listing")
    if name and TRAP_REPO.search(name):
        vetoes.append("bot_trap_repository")
    # Hard vetoes whatever the reward, rail or score: never route a person (or their agent) into a trap.
    if t.get("agent_secret_request"):
        vetoes.append("agent_prompt_injection")
    if t.get("funding_request"):
        vetoes.append("bounty_requested_not_offered")
    # Checked before any rail-based exemption: a copied listing inherits the original's rail text.
    if t.get("mirror_of_external_issue"):
        vetoes.append("mirror_of_external_issue")
    # The word "bounty" without an offer: someone's claim, a news item, or bounty software's own bug.
    if t.get("claim_or_submission"):
        vetoes.append("claim_or_submission_not_offer")
    if t.get("news_feed"):
        vetoes.append("news_feed_item")
    if t.get("relayed_notice"):
        vetoes.append("relayed_bounty_notice")
    if t.get("report_already_filed"):
        vetoes.append("security_report_already_filed")
    if t.get("test_fixture"):
        vetoes.append("platform_test_fixture")
    # An amount only in the text of an issue opened outside the project, with no bounty label, payout
    # platform or maintainer/bot comment behind it, is that person's statement, not the project's offer
    # (live scan 2026-12-15: a reporter asking whether SECURITY.md's "$2,500" rewards are still paid).
    # Found via a bounty bot's comment: judged once the comments are read, like no_stated_cash_reward.
    assoc = (row.get("signals") or {}).get("author_association")
    if (t.get("cash_stated") and assoc is not None and assoc not in MAINTAINER and not known_rail
            and not lab.get("bounty_label") and not t.get("offer_in_trusted_comment")
            and not (t.get("awaits_comment_evidence") and not act.get("comments_read"))):
        vetoes.append("amount_stated_by_non_maintainer")
    # Not gated on a stated amount: bounty software's own issues quote amounts ("creates a $50 bounty").
    # A reward stated in the title's brackets ("[Bounty $200] Fix create_bounty") is still an offer.
    if t.get("bounty_as_code") and not known_rail and not t.get("title_states_amount"):
        vetoes.append("bounty_is_code_subject")
    if (t.get("rails_named") or 0) >= 3:
        vetoes.append("conflicting_payout_rails(%d)" % t["rails_named"])
    if t.get("noise_title"):
        vetoes.append("not_a_bounty_task(noise_title)")
    if t.get("non_cash_only"):
        vetoes.append("non_cash_reward")
    if t.get("solicitation"):
        vetoes.append("solicits_wallet_or_fees")
    if not t.get("cash_stated") and not lab.get("bounty_label") and not (
            t.get("awaits_comment_evidence") and not act.get("comments_read")):
        # Found via a bounty bot's comment: the amount may only be stated there, so wait for stage 2.
        vetoes.append("no_stated_cash_reward")
    if lab.get("blocked"):
        vetoes.append("blocked_label")
    if prs.get("open_prs", 0) >= 1:
        vetoes.append("open_pr_exists(%d)" % prs["open_prs"])
    if (act.get("claims") or 0) >= 4:
        vetoes.append("crowded(%d_claims)" % act["claims"])
    if act.get("state") == "closed":
        vetoes.append("issue_closed")
    if act.get("assigned"):
        vetoes.append("already_assigned")
    if act.get("award_notice"):
        vetoes.append("bounty_already_awarded")
    if repo.get("archived"):
        vetoes.append("archived_repository")
    if repo.get("days_since_push") is not None and repo["days_since_push"] > DORMANT_DAYS:
        vetoes.append("dormant_repository(%dd)" % repo["days_since_push"])
    reward = reward_usd(row, p)
    if isinstance(reward, (int, float)) and reward >= 5000 and p["repo"].observed and repo.get("stars", 0) < 50:
        vetoes.append("implausible_reward_for_repo_size")
    if p["repo"].observed and repo.get("stars", 0) < 10 and not known_rail:
        vetoes.append("low_trust_repo(%d_stars)" % repo.get("stars", 0))
    return vetoes


def plan_actions(decision: str, row: dict, p: dict) -> list:
    url = row.get("url") if ISSUE_URL.fullmatch(str(row.get("url") or "")) else "the listing page"
    rail = p["rail"].signals.get("rail")
    if decision == SKIP:
        return []
    actions = ["Read the issue, CONTRIBUTING and any bounty/AI-use rules at %s before doing anything" % url]
    claim = {
        "algora": ("If rules allow, comment `/attempt #<issue number>` yourself (Algora's syntax), then open a PR "
                   "whose body includes `/claim #<issue number>`"),
        "opire": ("If rules allow, use Opire\'s `/try` command yourself; confirm payment terms first. "
                  "The creator reviews the PR and arranges payment directly; merge does not guarantee payment."),
        "drips_wave": "Apply for the issue in the Drips Wave app and wait for maintainer assignment before coding",
        "expensify_upwork": "Submit a proposal in the issue using Expensify's template; payment is via Upwork",
    }.get(rail, "Ask the maintainer to confirm the bounty is still open and that you may take it")
    actions.append(claim)
    if decision == PURSUE_NOW:
        actions.append("Reproduce the problem locally, write the fix with tests, and open the PR from your own account")
        return actions
    if reward_usd(row, p) is None:
        actions.append("Confirm the cash amount and who pays it before starting")
    if decision == NEEDS_HUMAN:
        missing = [m for m in MODALITIES if not p[m].observed]
        if missing:
            actions.append("Verify manually what the engine could not observe: " + ", ".join(missing))
    else:
        actions.append("Re-check on the next scan; the engine will re-evaluate this listing automatically")
    return actions


def decide(row: dict, p: dict, now: datetime, own_owners: set, stage: int, memory_rec: dict | None,
           population: dict | None = None, graph: dict | None = None, neural: dict | None = None) -> Decision:
    vetoes = symbolic_vetoes(p, row, own_owners, population, graph)
    score, parts = _score(p, row, now, graph)
    coverage = sum(p[m].observed for m in MODALITIES) / len(MODALITIES)
    confidence = round(0.5 * coverage + 0.5 * (1.0 if vetoes else min(1.0, abs(score - PURSUE_AT) * 2 + 0.3)), 3)
    reasons = list(vetoes)
    if vetoes:
        decision = SKIP
    elif score >= PURSUE_AT:
        unverified = [m for m in GATE_MODALITIES if not p[m].observed]
        act = p["activity"].signals
        if not (act.get("issue_refreshed") and act.get("state") == "open" and act.get("assigned") is False):
            unverified.append("current issue availability")
        decision = PURSUE_NOW if coverage >= 0.8 and not unverified else NEEDS_HUMAN
        reasons.append("score %.2f >= %.2f" % (score, PURSUE_AT))
        if unverified:
            reasons.append("unverified gates: " + ", ".join(unverified))
    elif score >= WATCH_AT:
        decision = WATCH
        reasons.append("score %.2f in watch band" % score)
    else:
        decision = SKIP
        reasons.append("score %.2f below %.2f" % (score, WATCH_AT))
    if decision in (PURSUE_NOW, NEEDS_HUMAN, WATCH):
        reasons.append("factors " + ", ".join("%s=%.2f" % kv for kv in sorted(parts.items())))
    # Evidence gate: a human's time is only asked for when cash is shown to be on offer, by a stated
    # amount or a known paying platform. A bounty label alone stays on watch (live scan 2026-12-15:
    # every label-only listing above the threshold was a contest, an internship task or not a bounty).
    evidence = reward_evidence(p, row)
    if decision in (PURSUE_NOW, NEEDS_HUMAN) and evidence in ("label", "none"):
        decision = WATCH
        reasons.append("no cash amount or payout rail stated: amount and payer unknown")
    if decision == PURSUE_NOW and reward_usd(row, p) is None:
        decision = NEEDS_HUMAN
        reasons.append("no stated cash amount: confirm the reward before investing time")
    claims = p["activity"].signals.get("claims")
    if memory_rec and claims is not None and memory_rec.get("last_claims") is not None and claims > memory_rec["last_claims"]:
        reasons.append("competition rising (%d -> %d claims since last run)" % (memory_rec["last_claims"], claims))
        if decision == PURSUE_NOW:
            decision = NEEDS_HUMAN
    # Neuro-symbolic check: the learned layer cannot veto, but a mature model that doubts a PURSUE_NOW
    # sends it to a person (its wording resembles listings the rules or a person rejected).
    neural = neural or {}
    p_offer = neural.get("p_offer")
    if decision == PURSUE_NOW and neural.get("mature") and p_offer is not None and p_offer < DOUBT_BELOW:
        decision = NEEDS_HUMAN
        reasons.append("learned layer doubts this is a paid offer (p_offer %.2f): check it by hand" % p_offer)
    first_seen = memory_rec["first_seen"] if memory_rec else now.isoformat(timespec="seconds")
    return Decision(
        id=row["id"], url=row["url"], title=str(row.get("title") or "")[:200], decision=decision,
        score=score, confidence=confidence, reasons=reasons, actions=plan_actions(decision, row, p),
        stage_reached=stage, modalities={m: {"observed": p[m].observed, **p[m].signals} for m in MODALITIES},
        reward_usd=reward_usd(row, p), rail=p["rail"].signals.get("rail"),
        first_seen=first_seen, fresh=memory_rec is None,
        rules=[v.split("(")[0] for v in vetoes], p_offer=p_offer, graph=dict(graph or {}),
    )


# ---- Hierarchical progression ---------------------------------------------------------

STEPS = ("issue", "comments", "timeline", "repo")  # stage 2 = issue, comments, timeline; stage 3 = repo


class Evaluation:
    """One listing's staged evaluation, advanced one evidence step at a time so the recursive search
    can choose which listing to advance next. Stage 1: text/labels/rail (free). Stage 2: current
    issue state, then activity, then linked PRs (3+ calls; long lists are paginated). Stage 3:
    repository health (1 call, or none when working memory already holds the repository). A
    symbolic veto ends the progression at any step. evaluate() runs every step for one listing."""

    def __init__(self, row: dict, now: datetime, own_owners: set, memory_rec=None, population: dict | None = None,
                 wm: "WorkingMemory | None" = None, neural: dict | None = None):
        self.source_row, self.row, self.now, self.own_owners = row, row, now, own_owners
        self.memory_rec, self.population, self.wm, self.neural = memory_rec, population, wm, dict(neural or {})
        self.p = {m: Perception(m, False) for m in MODALITIES}
        self._perceive_text()
        self.p["activity"] = perceive_activity(row, None, now)
        self.stage, self.steps_done, self.calls, self.last_step = 1, 0, 0, None
        self.issue_refreshed = False
        self.maintainer_trap_comment = False
        m = ISSUE_URL.fullmatch(row.get("url") or "")
        self.owner, self.name, self.number = m.groups() if m else (None, None, None)
        self.repo = (self.owner + "/" + self.name).lower() if m else None
        self.graph = wm.signals(row) if wm is not None else {}
        self.apply_memory()
        self.done = bool(self.vetoes()) or row.get("platform") != "github" or m is None

    @property
    def started(self) -> bool:
        return self.steps_done > 0

    def _perceive_text(self, extra: str = ""):
        """extra: stage-2 comments by maintainers or bounty bots."""
        self.p["text"], self.p["labels"] = perceive_text(self.row, extra), perceive_labels(self.row)
        self.p["rail"] = perceive_rail(self.row, extra)

    def vetoes(self) -> list:
        return symbolic_vetoes(self.p, self.row, self.own_owners, self.population, self.graph)

    def decision(self) -> Decision:
        # Deliberation states "open, nobody assigned" only after the issue itself was read this run.
        self.p["activity"].signals["issue_refreshed"] = self.issue_refreshed
        return decide(self.row, self.p, self.now, self.own_owners, self.stage, self.memory_rec, self.population,
                      self.graph, self.neural)

    def owner_trap(self) -> bool:
        # Attribute issue text to its author, and comments to their own authors, not to the issue author.
        return ((_affiliated(self.row) and perceive_text(self.row).signals.get("agent_secret_request"))
                or self.maintainer_trap_comment)

    def settle(self):
        """Before the final decision: re-read working memory, so owner knowledge learned late in the
        search (traps found through a sibling's comments) also applies to listings that finished
        earlier. No API calls."""
        if self.wm is not None:
            self.graph = self.wm.signals(self.source_row)

    def refresh_knowledge(self) -> bool:
        """Re-read the graph signals (a sibling may have taught working memory something). True if
        this ends the listing."""
        if self.wm is None or self.done:
            return False
        self.graph = self.wm.signals(self.source_row)
        self.apply_memory()
        if self.vetoes():
            self.done = True
        return self.done

    def apply_memory(self) -> bool:
        """Page in a repository snapshot that working memory already holds when it alone ends the
        listing (archived, or no push for DORMANT_DAYS): no API call is spent on it. Other repository
        facts wait for stage 3, after comments may have revealed a payout platform."""
        if self.wm is None or self.repo is None or self.p["repo"].observed:
            return False
        snap = self.wm.snapshot(self.repo)
        if snap is None:
            return False
        rp = perceive_repo(snap, self.now)
        if rp.signals.get("archived") or (rp.signals.get("days_since_push") or 0) > DORMANT_DAYS:
            self.p["repo"] = rp
            return True
        return False

    def step(self, reader) -> int:
        """Advance one evidence step; returns the API calls it spent."""
        if self.done:
            return 0
        if self.steps_done == 0 and reader.remaining() < STAGE2_CALLS:
            # Not enough budget for a coherent stage 2: decide from stage 1 instead of half-observing.
            self.done = True
            return 0
        used = reader.used
        self.last_step = STEPS[self.steps_done]
        try:
            getattr(self, "_step_" + self.last_step)(reader)
            self.steps_done += 1
        except BudgetExhausted:
            self.done = True
        if self.steps_done >= len(STEPS) or self.vetoes():
            self.done = True
        spent = reader.used - used
        self.calls += spent
        return spent

    @property
    def _base(self) -> str:
        return "/repos/%s/%s" % (self.owner, self.name)

    def _step_issue(self, reader):
        # Each response is applied to its modality as soon as it arrives, so a budget stop part-way
        # keeps everything already observed.
        issue = reader.get("%s/issues/%s" % (self._base, self.number))
        if isinstance(issue, dict):
            self.issue_refreshed = (issue.get("state") in ("open", "closed")
                                    and (isinstance(issue.get("assignees"), list) or "assignee" in issue))
            self.row = refresh_row(self.row, issue)
            self._perceive_text()
            self.p["activity"] = perceive_activity(self.row, None, self.now)
        self.stage = 2

    def _step_comments(self, reader):
        count = (self.row.get("signals") or {}).get("comments")
        comments, complete = get_list(reader, "%s/issues/%s/comments" % (self._base, self.number),
                                      count if isinstance(count, int) else None)
        if comments is not None:
            self.p["activity"] = perceive_activity(self.row, comments, self.now, complete)
            self.p["activity"].signals["comments_read"] = True
            self.maintainer_trap_comment = any(
                isinstance(c, dict) and c.get("author_association") in MAINTAINER
                and AGENT_SECRET_REQUEST.search(str(c.get("body") or "")[:300]) for c in comments)
            # Only the maintainers' and bounty bots' comments can state the listing's amount or rail;
            # anyone else's "$500 bounty" is a request or a claim, not an offer.
            extra = "\n".join(str((c or {}).get("body") or "")[:300] for c in comments if _trusted_comment(c))
            self._perceive_text(extra)

    def _step_timeline(self, reader):
        timeline, complete = get_list(reader, "%s/issues/%s/timeline" % (self._base, self.number))
        if timeline is not None:
            self.p["linked_prs"] = perceive_linked_prs(timeline, complete)

    def _step_repo(self, reader):
        snap = self.wm.snapshot(self.repo) if self.wm is not None else None
        if snap is None:
            snap = reader.get(self._base)
            if isinstance(snap, dict) and self.wm is not None:
                self.wm.store_snapshot(self.repo, snap)
        self.p["repo"] = perceive_repo(snap, self.now)
        self.stage = 3


def evaluate(row: dict, reader: GitHubReader | None, now: datetime, own_owners: set, memory_rec=None,
             population: dict | None = None, wm: "WorkingMemory | None" = None, neural: dict | None = None) -> Decision:
    ev = Evaluation(row, now, own_owners, memory_rec, population, wm, neural)
    while reader is not None and not ev.done:
        ev.step(reader)
    return ev.decision()


STAGE2_CALLS = 3  # issue refresh + first page of comments + first page of timeline


def _bounty_bot(c) -> str | None:
    """The bounty platform whose bot wrote this comment, or None."""
    user = c.get("user") if isinstance(c, dict) and isinstance(c.get("user"), dict) else {}
    if user.get("type") != "Bot":
        return None
    return BOUNTY_BOTS.get(str(user.get("login") or "").lower())


def _trusted_comment(c) -> bool:
    if not isinstance(c, dict):
        return False
    return c.get("author_association") in MAINTAINER or _bounty_bot(c) is not None


def _affiliated(row: dict) -> bool:
    """The listing's author speaks for the project (see AFFILIATED)."""
    return (row.get("signals") or {}).get("author_association") in AFFILIATED


def refresh_row(row: dict, issue: dict) -> dict:
    """Overlay the issue's current state (fetched now) on the search-time snapshot."""
    sig = dict(row.get("signals") or {})
    if isinstance(issue.get("assignees"), list):
        sig["assignees"] = len(issue["assignees"])
    elif "assignee" in issue:
        sig["assignees"] = 1 if issue.get("assignee") else 0
    if isinstance(issue.get("labels"), list):
        sig["labels"] = [str((x or {}).get("name") if isinstance(x, dict) else x) for x in issue["labels"]]
    if isinstance(issue.get("comments"), int):
        sig["comments"] = issue["comments"]
    if isinstance(issue.get("state"), str):
        sig["state"] = issue["state"]
    if isinstance(issue.get("author_association"), str):
        sig["author_association"] = issue["author_association"]
    if not sig.get("body_excerpt") and isinstance(issue.get("body"), str):
        sig["body_excerpt"] = issue["body"][:1500]
    out = dict(row)
    out["signals"] = sig
    if isinstance(issue.get("title"), str) and issue["title"]:
        out["title"] = issue["title"]
    return out


SEARCH_VALUE = {PURSUE_NOW: 0.9, NEEDS_HUMAN: 0.6, WATCH: 0.35, SKIP: 0.15}


def run(scan: dict, reader: GitHubReader | None, memory: Memory, own_owners: set, now: datetime | None = None,
        max_enrich: int = 40, enrich_seconds: float | None = None, commit: bool = True,
        feedback: list | None = None) -> dict:
    """One cognitive cycle over a scan. commit=False leaves memory uncommitted so the caller can
    commit only after the reports are published; otherwise a warning (rising competition) could be
    consumed unseen. feedback: validated entries (rhns.feedback), learned before anything is decided."""
    if not isinstance(scan, dict) or not isinstance(scan.get("top"), list):
        raise ValueError("scan JSON must contain a top array")
    now = now or datetime.now(timezone.utc)
    at = now.isoformat(timespec="seconds")
    all_rows = [r for r in scan["top"] if isinstance(r, dict) and isinstance(r.get("id"), str) and isinstance(r.get("url"), str)]
    # Coding bounties only; security programs (Immunefi) need a real finding and stay in triage-report.json.
    rows_by_id = {}
    for r in all_rows:
        if r.get("platform") == "github":
            id_ = r["id"].lower()
            rows_by_id.setdefault(id_, dict(r, id=id_))
    rows = list(rows_by_id.values())
    population = population_signals(rows)
    # Recursion over memory: listings still pending from earlier runs that discovery no longer
    # returns (they aged out of the search window) are re-evaluated instead of forgotten.
    rechecks = memory.pending({r["id"] for r in rows}, now)
    recheck_ids = {r["id"] for r in rechecks}
    rows = rows + rechecks
    # Recursion over outcomes: a person's feedback is learned before anything is decided.
    feedback_stats = memory.ingest_feedback(feedback or [], now)
    model = memory.model()
    mature = model.mature()
    wm = WorkingMemory(memory.graph, now)
    # Agent traps in this scan are shared before any listing is judged, so an owner's trap listings
    # count against its other listings whatever order they come in.
    for r in rows:
        m = ISSUE_URL.fullmatch(r["url"])
        if m and _affiliated(r) and perceive_text(r).signals.get("agent_secret_request"):
            wm.note_trap(m[1], r["id"])
    # Perception (stage 1, free), retrieval from long-term memory, rules and the learned layer.
    evaluations = []
    for r in rows:
        features = listing_features(r)
        ev = Evaluation(r, now, own_owners, memory.recall(r["id"]), population, wm,
                        {"p_offer": round(model.predict(features), 3), "mature": mature})
        ev.features, ev.initial = features, None
        ev.initial = ev.decision()
        evaluations.append(ev)
    # Spend enrichment budget on the most promising listings first (stage-1 decision and score).
    evaluations.sort(key=lambda ev: (ev.initial.decision == SKIP and not ev.initial.modalities["text"].get(
        "awaits_comment_evidence"), -ev.initial.score))

    def worth_enriching(ev):
        d = ev.initial
        if d.decision != SKIP:
            return True
        # Found via a bounty bot's comment: a low stage-1 score may only mean the evidence
        # (amount, rail) is in the comments, so read them unless a symbolic rule already vetoed.
        awaiting = d.modalities["text"].get("awaits_comment_evidence")
        return bool(awaiting) and bool(d.reasons) and d.reasons[0].startswith("score ")

    candidates = [ev for ev in evaluations if not ev.done and worth_enriching(ev)] if reader is not None else []
    by_repo, by_owner = {}, {}
    for ev in candidates:
        by_repo.setdefault(ev.repo, []).append(ev)
        by_owner.setdefault(ev.owner.lower(), []).append(ev)

    def priority(ev) -> float:
        """Expected value of finishing this listing's evidence, with a bonus for finishing a started one."""
        d = ev.decision()
        usd = d.reward_usd
        value = SEARCH_VALUE[d.decision] * (0.4 if usd is None else 0.25 + 0.75 * min(1.0, math.log10(usd + 1) / 4.0))
        if ev.graph.get("payer_history"):
            value *= 1.3
        if ev.graph.get("repo_noise"):
            value *= 0.7
        if ev.neural.get("mature"):
            value *= 0.5 + ev.neural["p_offer"]
        left = (len(STEPS) - ev.steps_done) / len(STEPS)
        return value * (0.5 + 0.5 * left) + (0.25 if ev.started else 0.0)

    def backup(ev, spent):
        """Back up what one step learned: its cost and outcome to procedural memory, and repository or
        owner facts to the siblings that have not started yet, which may end without an API call."""
        if ev.last_step:
            memory.procedural.step(ev.last_step, spent, ev.done and bool(ev.vetoes()))
        news = ev.last_step == "repo" and ev.p["repo"].observed
        if (ev.owner_trap() and wm.note_trap(ev.owner, ev.source_row["id"])):
            news = True
        if news:
            for sib in by_repo.get(ev.repo, []) + by_owner.get(ev.owner.lower(), []):
                if sib is not ev and not sib.started and sib.refresh_knowledge():
                    wm.stats["ended_from_memory"] += 1

    deadline = None if enrich_seconds is None else time.monotonic() + enrich_seconds
    sstats = search.best_first(candidates, reader, max_started=max_enrich, start_cost=STAGE2_CALLS,
                               priority=priority, deadline=deadline, on_step=backup) if candidates else {
        "candidates": 0, "expansions": 0, "started": 0, "deadline_hit": False}
    enriched, deadline_hit = sstats["started"], sstats["deadline_hit"]
    decisions, by_id = [], {}
    for ev in evaluations:
        ev.settle()
        d = ev.decision()
        memory.remember(d, d.modalities["activity"].get("claims"), at, ev.source_row)
        decisions.append(d)
        by_id[ev.source_row["id"]] = d
    # System 2: explicit checks for each listing that asks for a person.
    for d in decisions:
        if d.decision != SKIP:
            d.deliberation = deliberation.deliberate(d.as_dict(), d.graph, PURSUE_AT)
    noise = noise_repositories(decisions, {r["id"] for r in rows} - {r["id"] for r in rechecks},
                               {ev.source_row["id"] for ev in evaluations if not _affiliated(ev.row)})
    memory.exclude_repos(noise, now)
    # Learn and consolidate: episodic -> declarative and procedural memory; then forget what is stale.
    learning = consolidate(memory, evaluations, by_id, now)
    still_pending = memory.pending_feedback()
    feedback_stats["applied_pending"] = feedback_stats["pending"] - still_pending
    feedback_stats["pending"] = still_pending
    forgotten = memory.forget(now)
    decisions.sort(key=lambda d: (DECISION_ORDER[d.decision], -d.score))
    counts = {k: sum(d.decision == k for d in decisions) for k in DECISION_ORDER}
    skip_reasons = {}
    for d in decisions:
        if d.decision == SKIP and d.reasons:
            key = "low_score" if d.reasons[0].startswith("score ") else d.reasons[0].split("(")[0]
            skip_reasons[key] = skip_reasons.get(key, 0) + 1
    actionable = [d for d in decisions if d.decision != SKIP]
    procedural = memory.procedural.report()
    audit = {
        "listings_in": len(rows),
        "security_programs_not_scored": len(all_rows) - len(rows) + len(rechecks),
        "enriched_with_api": enriched,
        "rechecked_from_memory": len(rechecks),
        "enrichment_stopped_by_deadline": deadline_hit,
        "api_requests_used": reader.used if reader else 0,
        "api_errors": (reader.errors[:10] if reader else []),
        "noise_ratio": round(counts[SKIP] / len(rows), 3) if rows else 0.0,
        "mean_confidence_actionable": round(sum(d.confidence for d in actionable) / len(actionable), 3) if actionable else None,
        "skip_reasons": dict(sorted(skip_reasons.items(), key=lambda kv: -kv[1])),
        # Today's yield per query: remembered listings re-checked from memory are not today's results.
        "discovery": discovery_yield([r for r in rows if r["id"] not in recheck_ids], decisions, scan.get("query_stats")),
        "excluded_from_discovery": [r for r in (scan.get("excluded_repos") if isinstance(scan.get("excluded_repos"), list)
                                                else []) if isinstance(r, str)][:20],
        "search": {**sstats, **wm.stats},
        "memory": {**memory.size(), "forgotten": forgotten},
        "learning": {"model": learning["model"], "trained_on_this_run": learning["trained_on"],
                     "feedback": feedback_stats, "calibration": memory.calibration(),
                     "doubted_by_learned_layer": sum(any(r.startswith("learned layer doubts") for r in d.reasons)
                                                     for d in decisions),
                     "possible_over_vetoes": learning["possible_over_vetoes"]},
        "procedural": procedural,
        "reflection": _reflect(counts, rows, reader, enriched) + (
            ["Enrichment deadline reached; remaining listings were decided from stage 1 only."] if deadline_hit else []),
    }
    audit["reflection"] += ["Discovery query %s returned no results: check its syntax or retire it." % q
                            for q, s in audit["discovery"].items() if s.get("total_count") == 0]
    traps = sum("agent_prompt_injection" in d.rules for d in decisions)
    if traps:
        audit["reflection"].append(
            "%d listing(s) asked the solver to disclose its instructions or environment (a trap for AI agents): "
            "vetoed individually; repository exclusions require independent population evidence." % traps)
    owner_traps = sum("owner_published_agent_traps" in d.rules for d in decisions)
    if owner_traps:
        audit["reflection"].append("%d listing(s) vetoed because their owner published agent traps elsewhere."
                                   % owner_traps)
    if feedback_stats["new"]:
        audit["reflection"].append("Learned from %d new feedback line(s)." % feedback_stats["new"])
    if feedback_stats["updated"]:
        audit["reflection"].append("Corrected the amount on %d feedback line(s); nothing was learned twice."
                                   % feedback_stats["updated"])
    if feedback_stats["applied_pending"]:
        audit["reflection"].append("Applied %d waiting feedback label(s) to listings seen for the first time."
                                   % feedback_stats["applied_pending"])
    if feedback_stats["pending"]:
        audit["reflection"].append("%d feedback line(s) wait for listings the engine has not seen yet; each is "
                                   "learned when its listing appears." % feedback_stats["pending"])
    if procedural["rules_to_review"]:
        audit["reflection"].append("Your feedback contradicts these rules more often than it confirms them; review: "
                                   + ", ".join(procedural["rules_to_review"]) + ".")
    if learning["possible_over_vetoes"]:
        audit["reflection"].append("The learned layer reads %d vetoed listing(s) as genuine offers; check the "
                                   "possible over-vetoes." % len(learning["possible_over_vetoes"]))
    episode = {"listings_in": len(rows), "noise_ratio": audit["noise_ratio"], "actionable": len(actionable),
               "api_requests_used": audit["api_requests_used"], "counts": counts}
    audit["reflection"] += memory.episodes.drift(episode, memory.episodes.recent(at))
    memory.episodes.record(at, episode)
    if commit:
        memory.commit()
    return {
        "generated_at": at,
        "source_scan_at": scan.get("scanned_at"),
        "architecture": ("RHNS cognitive cycle: perceive -> retrieve (episodic memory, knowledge graph) -> "
                         "symbolic rules -> learned layer -> recursive evidence search -> decide -> deliberate -> "
                         "act -> learn and consolidate -> reflect"),
        "decision_counts": counts,
        "fresh_actionable": [d.id for d in actionable if d.fresh],
        "decisions": [d.as_dict() for d in decisions],
        "self_audit": audit,
        "discovery_feedback": {"exclude_repos": sorted(noise, key=lambda k: (-noise[k][0], k)),
                               "applies_for_days": 14},
        "safety": "Read-only. No comments, claims, PRs, submissions or payments were made. A human acts on each proposal.",
        "verified_earnings_usd": 0.0,
    }


# Rules whose veto says the listing is no paid offer at all: negatives for the learned layer.
NOT_AN_OFFER = frozenset((
    "you_marked_it_not_real", "you_marked_it_scam", "owner_marked_scam_by_you", "owner_published_agent_traps",
    "bounty_aggregator_repo", "bulk_listing_repo", "bulk_listing_owner", "mirrored_listing", "bot_trap_repository",
    "agent_prompt_injection", "bounty_requested_not_offered", "mirror_of_external_issue",
    "claim_or_submission_not_offer", "news_feed_item", "relayed_bounty_notice", "security_report_already_filed",
    "platform_test_fixture", "amount_stated_by_non_maintainer", "bounty_is_code_subject", "conflicting_payout_rails",
    "not_a_bounty_task", "non_cash_reward", "solicits_wallet_or_fees", "no_stated_cash_reward",
    "implausible_reward_for_repo_size"))
# Rules that only say an offer is taken or gone: with an amount or a payout platform it was genuine.
OFFER_TAKEN = frozenset(("issue_closed", "already_assigned", "crowded", "open_pr_exists", "dormant_repository",
                         "archived_repository", "bounty_already_awarded", "you_were_paid_for_it"))
# Content rules the learned layer may question (a person's own verdicts are never second-guessed).
REVIEWABLE = NOT_AN_OFFER - {"you_marked_it_not_real", "you_marked_it_scam", "owner_marked_scam_by_you"}
# Rules a person's outcome can confirm or contradict: those that judged whether a genuine paid offer
# exists or will be paid. Availability rules (OFFER_TAKEN) are not about the offer being real.
FEEDBACK_JUDGES = REVIEWABLE | {"low_trust_repo", "implausible_reward_for_repo_size"}


def weak_label(d: Decision, evidence: str):
    """The rules' verdict as a training label: 0 = not an offer, 1 = a genuine offer, None = unclear."""
    rules = set(d.rules)
    if rules & NOT_AN_OFFER:
        return 0
    if evidence in ("cash", "rail") and (d.decision != SKIP or (rules and rules <= OFFER_TAKEN)):
        return 1
    return None


def consolidate(memory: Memory, evaluations: list, decisions: dict, now: datetime) -> dict:
    """End of run: episodic observations become knowledge-graph facts and procedural statistics,
    and the learned layer trains on the rules' verdicts (each listing once per label)."""
    at = now.isoformat(timespec="seconds")
    kg, model = memory.graph, memory.model()
    examples, over_vetoes = [], []
    for ev in evaluations:
        d = decisions[ev.source_row["id"]]
        rules = set(d.rules)
        memory.procedural.fired(rules, at)
        if ev.repo is not None:
            o, r, lst = owner_node(ev.owner), repo_node(ev.repo), listing_node(d.id)
            for node, kind in ((o, "owner"), (r, "repo"), (lst, "listing")):
                kg.node(node, kind, now)
            kg.edge(o, "owns", r, now)
            kg.edge(r, "lists", lst, now)
            if d.rail:
                kg.node(rail_node(d.rail), "rail", now)
                kg.edge(lst, "pays_via", rail_node(d.rail), now)
            body = str((ev.row.get("signals") or {}).get("body_excerpt") or "")
            for ref in sorted({(a + "/" + b).lower() for a, b in ANY_ISSUE_URL.findall(body)} - {ev.repo}):
                kg.edge(lst, "references", repo_node(ref), now)
            if "agent_prompt_injection" in rules and ev.owner_trap():
                for entity in (r, o):
                    kg.fact(entity, "authorized_agent_trap", d.id.lower(), now, ttl_days=90)
            if rules & set(POPULATION_VETOES):
                kg.fact(r, "noise", d.id, now, ttl_days=30)
            if reward_evidence(ev.p, ev.row) == "cash" and not rules & NOT_AN_OFFER:
                for entity in (r, o):
                    kg.fact(entity, "cash_offer", d.id, now, d.reward_usd or 0.0, ttl_days=60)
            act = ev.p["activity"].signals
            if act.get("award_notice"):
                # An award is an availability observation, not a verified owner-funded settlement.
                kg.fact(lst, "award_notice", d.id.lower(), now, ttl_days=365)
        human = memory.pending_labels(d.id)
        if human and has_listing_text(ev.row):
            features = listing_features(ev.row)
            for key, label in human:
                examples.append((features, label, FEEDBACK_WEIGHT))
                memory.mark_trained(d.id, label, "feedback", at)
                memory.clear_pending(key)
        # Never substitute a weak label for a pending human label.
        y = weak_label(d, reward_evidence(ev.p, ev.row)) if not human else None
        if y is not None:
            label, source = memory.trained_label(d.id)
            if source != "feedback" and label != y:  # a person's label is never overwritten by a rule's
                examples.append((ev.features, y, 1.0))
                memory.mark_trained(d.id, y, "rules", at)
        if ev.neural.get("mature") and d.p_offer is not None and d.p_offer >= OVER_VETO_ABOVE and rules & REVIEWABLE:
            rule = next(x for x in d.rules if x in REVIEWABLE)
            memory.procedural.disagreement(rule)
            over_vetoes.append({"id": d.id, "title": d.title[:120], "rule": rule, "p_offer": d.p_offer})
    if examples:
        model.fit(examples)
    memory.save_model(model)
    return {"trained_on": len(examples), "possible_over_vetoes": over_vetoes[:5], "model": model.describe()}


# Vetoes that describe the repository rather than one listing.
POPULATION_VETOES = ("bulk_listing_repo", "bulk_listing_owner", "bounty_aggregator_repo", "bot_trap_repository",
                     "mirror_of_external_issue", "mirrored_listing")
NOISE_REPO_MIN = 8  # listings in one scan before a repository can be excluded from discovery


def noise_repositories(decisions: list, discovered_ids: set, outsider_ids: set = frozenset()) -> dict:
    """Repositories whose every discovered listing this run was vetoed as population noise
    (bulk posting, aggregator, mirror, trap repository): repo -> (listings, main reason).
    A trap in one issue is never sufficient to suppress a repository. Outsider-authored traps
    also cannot contribute to population-based exclusions."""
    per = {}
    for d in decisions:
        if d.id not in discovered_ids:
            continue
        m = ISSUE_URL.fullmatch(d.url or "")
        if not m:
            continue
        repo = m[1] + "/" + m[2]
        entry = per.setdefault(repo, [0, True, {}])
        entry[0] += 1
        kinds = [r.split("(")[0] for r in d.reasons if r.split("(")[0] in POPULATION_VETOES]
        if d.decision != SKIP or not kinds or ("agent_prompt_injection" in d.rules and d.id in outsider_ids):
            entry[1] = False
        for k in kinds[:1]:
            entry[2][k] = entry[2].get(k, 0) + 1
    return {repo: (n, max(reasons, key=reasons.get)) for repo, (n, all_noise, reasons) in per.items()
            if all_noise and n >= NOISE_REPO_MIN and reasons}


def discovery_yield(rows: list, decisions: list, query_stats) -> dict:
    """Per discovery query: what it returned (from the scan) and what survived the decision."""
    by_id = {d.id: d.decision for d in decisions}
    out = {}
    for r in rows:
        for q in (r.get("signals") or {}).get("discovered_by") or []:
            s = out.setdefault(str(q), {"listings": 0, "kept": 0})
            s["listings"] += 1
            s["kept"] += by_id.get(r["id"]) not in (None, SKIP)
    for q in query_stats if isinstance(query_stats, list) else []:
        if isinstance(q, dict) and isinstance(q.get("name"), str):
            s = out.setdefault(q["name"], {"listings": 0, "kept": 0})
            s.update({k: q[k] for k in ("total_count", "fetched", "truncated", "excluded_repos") if k in q})
    return out


def _reflect(counts, rows, reader, enriched):
    notes = []
    if not rows:
        notes.append("No listings in; check discovery sources before trusting an empty result.")
    if reader is None:
        notes.append("No API reader: decisions used text/labels only, so PURSUE_NOW was capped to NEEDS_HUMAN.")
    elif reader.errors:
        notes.append("%d API errors: some modalities missing; affected listings were downgraded." % len(reader.errors))
    if rows and counts[SKIP] / len(rows) > 0.9:
        notes.append("Over 90% of listings were noise: discovery queries should be narrowed further.")
    if counts[PURSUE_NOW] == 0:
        notes.append("Nothing cleared every gate this run; that is the expected common case in a saturated market.")
    if reader is not None and reader.remaining() < STAGE2_CALLS:
        notes.append("API budget exhausted after %d enrichments; raise --budget to see more." % enriched)
    return notes


# ---- Reporting ------------------------------------------------------------------------

_MD_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+\-.!|<>~&])")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")


def _cell(v):
    """Untrusted text (issue titles, reasons) -> inert Markdown: truncate first so an escape is
    never split, then escape every Markdown metacharacter, backslash included."""
    text = _CONTROL.sub(" ", str(v or ""))[:120]
    return _MD_SPECIAL.sub(r"\\\1", text)


def markdown(result: dict) -> str:
    c = result["decision_counts"]
    lines = ["# Opportunity decisions (RHNS engine)", "",
             "Pursue now **%d** · Needs human **%d** · Watch **%d** · Skip **%d**" % (
                 c[PURSUE_NOW], c[NEEDS_HUMAN], c[WATCH], c[SKIP]), "",
             "_" + result["safety"] + "_", ""]
    for heading, key in (("Pursue now", PURSUE_NOW), ("Needs human check", NEEDS_HUMAN), ("Watch", WATCH)):
        rows = [d for d in result["decisions"] if d["decision"] == key]
        if not rows:
            continue
        lines += ["## " + heading, ""]
        for d in rows:
            reward = "?" if d["reward_usd"] is None else "${:,.0f}".format(d["reward_usd"])
            if ISSUE_URL.fullmatch(str(d["url"] or "")):
                lines.append("### [%s](%s)" % (_cell(d["title"]), d["url"]))
            else:
                lines.append("### " + _cell(d["title"]))
            lines.append("Reward %s · score %.2f · confidence %.2f · rail %s%s" % (
                reward, d["score"], d["confidence"], d["rail"] or "unknown", " · **new**" if d["fresh"] else ""))
            lines += ["", "Why: " + "; ".join(_cell(r) for r in d["reasons"])]
            delib = d.get("deliberation") or {}
            if delib.get("checks"):
                lines += ["", "Checks:"] + ["- %s: **%s** (%s)" % (c["check"], c["verdict"], _cell(c["evidence"]))
                                            for c in delib["checks"]]
                if delib.get("what_if"):
                    lines += ["", "What could change this: " + " ".join(delib["what_if"])]
            lines += ["", "Next actions:"]
            lines += ["%d. %s" % (i, a) for i, a in enumerate(d["actions"], 1)] + [""]
    audit = result["self_audit"]
    lines += ["## Self-audit", "",
              "Listings %d · API-enriched %d · requests %d · noise ratio %.0f%%" % (
                  audit["listings_in"], audit["enriched_with_api"], audit["api_requests_used"], audit["noise_ratio"] * 100),
              "", "Top skip reasons: " + (", ".join("%s %d" % kv for kv in list(audit["skip_reasons"].items())[:6]) or "none"), ""]
    lines += ["- " + n for n in audit["reflection"]]
    lines += _discovery_lines(audit.get("discovery") or {}, audit.get("excluded_from_discovery") or [],
                              (result.get("discovery_feedback") or {}).get("exclude_repos") or [])
    lines += _cognition_lines(audit)
    packets = (result.get("motor") or {}).get("work_packets")
    if packets:
        lines += ["", "Work packets written for %d listing(s): %s" % (len(packets), ", ".join(_cell(n) for n in packets))]
    return "\n".join(lines) + "\n"


def _cognition_lines(audit: dict) -> list:
    """Memory, learning and search: what the engine kept, learned and spent this run."""
    mem, learn, srch = audit.get("memory") or {}, audit.get("learning") or {}, audit.get("search") or {}
    if not mem and not learn:
        return []
    model, fb, cal = learn.get("model") or {}, learn.get("feedback") or {}, learn.get("calibration") or {}
    forgot = mem.get("forgotten") or {}
    lines = ["", "### Memory and learning", "",
             "- Knowledge graph: %d nodes, %d facts · %d listing(s) and %d earlier run(s) in memory%s" % (
                 mem.get("graph_nodes", 0), mem.get("graph_facts", 0), mem.get("listings", 0), mem.get("episodes", 0),
                 (" · forgot " + ", ".join("%d %s" % (v, k.replace("_", " ")) for k, v in sorted(forgot.items())))
                 if forgot else ""),
             "- Learned layer: %d examples (%d offers, %d not offers), %s; trained on %d listing(s) this run" % (
                 model.get("examples", 0), model.get("positives", 0), model.get("negatives", 0),
                 "mature, so it may send a PURSUE_NOW to a person" if model.get("mature")
                 else "still learning, so it does not change decisions yet", learn.get("trained_on_this_run", 0)),
             "- Feedback: %d new, %d corrected, %d waiting for their listing, %d in total%s" % (
                 fb.get("new", 0), fb.get("updated", 0), fb.get("pending", 0), fb.get("total", 0),
                 " · %d of %d listings sent to you were real" % (cal["sent_and_real"], cal["sent_to_person"])
                 if cal.get("sent_to_person") else ""),
             "- Evidence search: %d step(s) over %d listing(s) · %d repository read(s) reused · "
             "%d listing(s) ended from memory" % (srch.get("expansions", 0), srch.get("started", 0),
                                                  srch.get("snapshot_reuse", 0), srch.get("ended_from_memory", 0))]
    if fb.get("errors"):
        lines.append("- Feedback lines ignored: " + "; ".join(_cell(e) for e in fb["errors"][:3]))
    for o in learn.get("possible_over_vetoes") or []:
        lines.append("- Possible over-veto (%s, p_offer %.2f): %s" % (_cell(o["rule"]), o["p_offer"], _cell(o["title"])))
    return lines


def _issue_link(d: dict) -> str:
    url = str(d.get("url") or "")
    return "[open the issue](%s)" % url if ISSUE_URL.fullmatch(url) else "no verified GitHub issue link"


def _discovery_lines(discovery: dict, excluded: list, next_excluded: list) -> list:
    """Per-query yield, so a query that only feeds noise (or nothing) is visible in the report."""
    if not discovery and not excluded and not next_excluded:
        return []
    lines = ["", "### Discovery", ""]
    for name, s in sorted(discovery.items()):
        parts = ["kept %d of %d listings" % (s.get("kept", 0), s.get("listings", 0))]
        if s.get("total_count") is not None:
            parts.append("%s matches, %s fetched%s" % (s["total_count"], s.get("fetched", "?"),
                                                       " (truncated)" if s.get("truncated") else ""))
        if s.get("excluded_repos"):
            parts.append("%d noise repositories left out" % s["excluded_repos"])
        lines.append("- %s: %s" % (_cell(name), " · ".join(parts)))
    if excluded:
        lines += ["", "Left out of the searches that ran (each query's count above): " +
                  ", ".join(_cell(r) for r in excluded)]
    if next_excluded:
        lines += ["", "Recorded as noise for the next scans (every listing vetoed): " +
                  ", ".join(_cell(r) for r in next_excluded[:12])]
    return lines


def feedback_main(argv) -> dict:
    ap = argparse.ArgumentParser(prog="opportunity_engine.py feedback",
                                 description="Record what happened with a listing, so the engine learns from it.")
    ap.add_argument("--file", default=str(Path(__file__).with_name("opportunity_feedback.jsonl")))
    ap.add_argument("--id", required=True, help="listing id (github:owner/repo/issues/N) or the issue URL")
    ap.add_argument("--outcome", required=True, choices=feedback_io.OUTCOMES)
    ap.add_argument("--usd", type=float, help="amount paid, for outcome paid")
    ap.add_argument("--note")
    args = ap.parse_args(argv)
    try:
        entry = feedback_io.append(args.file, args.id, args.outcome, args.usd, args.note)
    except ValueError as exc:
        ap.error(str(exc))
    print(json.dumps(entry, ensure_ascii=False))
    return entry


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["feedback"]:
        return feedback_main(argv[1:])
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--input", required=True, help="bounty_hunter scan JSON")
    ap.add_argument("--output-dir", required=True)
    ap.add_argument("--memory", help="SQLite working-memory path (persist between runs)")
    ap.add_argument("--budget", type=int, default=150, help="max GitHub API requests")
    ap.add_argument("--max-enrich", type=int, default=40)
    ap.add_argument("--enrich-seconds", type=float, default=240.0,
                    help="stop API enrichment after this many seconds; the rest is decided from stage 1")
    ap.add_argument("--offline", action="store_true", help="text/labels only, no API calls")
    ap.add_argument("--own-owner", action="append", default=[], help="GitHub owner(s) to exclude (your own repos)")
    ap.add_argument("--feedback", help="JSONL outcomes file (crypto/opportunity_feedback.jsonl), learned before deciding")
    ap.add_argument("--packets-dir", help="write a work packet for each listing that asks for a person")
    args = ap.parse_args(argv)
    scan = json.loads(Path(args.input).read_text(encoding="utf-8"))
    token = os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")
    reader = None if args.offline else GitHubReader(token, budget=args.budget)
    owners = {o.lower() for o in args.own_owner}
    if os.getenv("GITHUB_REPOSITORY_OWNER"):
        owners.add(os.environ["GITHUB_REPOSITORY_OWNER"].lower())
    entries, feedback_errors = feedback_io.load(args.feedback) if args.feedback else ([], [])
    for err in feedback_errors:
        print("WARNING: feedback " + err, file=sys.stderr)
    memory = Memory(args.memory)
    try:
        result = run(scan, reader, memory, owners, max_enrich=args.max_enrich, enrich_seconds=args.enrich_seconds,
                     commit=False, feedback=entries)
        result["self_audit"]["learning"]["feedback"]["errors"] = feedback_errors[:10]
        if args.packets_dir:
            result["motor"] = {"work_packets": motor.write_packets(result["decisions"], args.packets_dir, _cell, _issue_link)}
        out = Path(args.output_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / "opportunity-decisions.json").write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n",
                                                        encoding="utf-8")
        (out / "OPPORTUNITIES.md").write_text(markdown(result), encoding="utf-8")
        memory.commit()  # only once both reports exist
    finally:
        memory.close()
    top = [{"decision": d["decision"], "score": d["score"], "url": d["url"], "reward_usd": d["reward_usd"],
            "why": d["reasons"][:3]} for d in result["decisions"] if d["decision"] != SKIP][:15]
    print(json.dumps({"decision_counts": result["decision_counts"], "actionable": top,
                      "self_audit": result["self_audit"]}, indent=2, ensure_ascii=False))
    return result


if __name__ == "__main__":
    main()
