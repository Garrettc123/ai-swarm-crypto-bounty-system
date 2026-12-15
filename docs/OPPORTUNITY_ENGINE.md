# RHNS opportunity engine

`crypto/opportunity_engine.py` turns the raw bounty scan into a short list of decisions a person can act on.
It follows the Recursive, Hierarchical, Neuro-Symbolic (RHNS) architecture described in
`ai-business-platform/projects/ai-business-platform/docs/architecture/neuro-symbolic-reasoning-systems.md`.

## Pipeline

| RHNS layer | What it does here |
|---|---|
| Perception (multimodal) | Six modalities per listing: **text**, **labels**, **activity** (comments, claim comments such as `/attempt` or `/opire try`, maintainer replies), **linked PRs** (issue timeline), **repo health** (archived, stars, last push) and **payment rail** (Algora, Opire, Drips Wave, Expensify/Upwork, Polar, Gitcoin, IssueHunt, maintainer-posted). |
| Hierarchical progression | Stage 1 uses only the free search data. Stage 2 re-reads the issue's current state (closed or newly assigned issues stop here), then comments, then the timeline, following pagination (3+ API calls; a listing only starts stage 2 if the budget covers it, and each response is used as soon as it arrives). Stage 3 reads the repository (1 call). A rule veto at any stage stops progression, so the API budget goes to listings that survived the cheaper stages. Enrichment stops after `--enrich-seconds` (default 240) so the job stays inside its timeout. |
| Symbolic rules | Hard vetoes: own repository, noise titles (digests, trackers, boards), non-cash rewards (RTC, points), wallet or fee solicitation, no stated cash reward, blocked labels, an open PR, 4+ claims, already assigned, archived or dormant (>120 days) repository, $5k+ reward on a repo with <50 stars, repo with <10 stars and no known rail, repos named like bounty aggregators, repos posting 6+ listings in one scan, owners spreading 6+ listings over several repos with no amount stated, titles mirrored across repos, token-denominated rewards such as `[50 JNZ]`. Listings where "bounty" is the topic rather than an offer are vetoed too: claims and submissions (`Claiming…`, `I would like to claim…`), RSS/news items, bug reports about bounty software (`create_bounty`), relayed notices of another platform's bounty (`new AIBTC bounty:`), trackers for security reports already filed privately, bounty platforms' own test listings (`(preprod)`, `e2e` repos), and amounts quoted by someone outside the project with no bounty label, payout platform or maintainer/bot comment behind them. Two hard vetoes apply whatever the reward, rail or score: **agent traps**, listings that ask the solver to disclose its own instructions, system prompt, session context or machine paths, or are labelled "agents only" (the second live run on 2026-12-15 found 20 such "$3k–$9k" listings dressed as Algora bounties); and **funding requests** ("Would you fund a $50 bounty…", "Bounty scope request"). |
| Sub-symbolic scoring | A bounded weighted score: reward (25%), freshness (20%), low competition (25%), repo health (15%), rail trust (10%), scope clarity (5%). The weights are explicit constants; there is no trained model. |
| Working memory | `memory/opportunity-memory.sqlite3`, persisted between CI runs through the Actions cache. It flags listings seen for the first time and competition rising since the last run. Pending listings (WATCH, NEEDS_HUMAN, PURSUE_NOW, up to 45 days old) are re-checked even after they age out of the search window. Memory is committed only when a run completes, and CI saves it only after a successful engine step. |
| Procedural execution | Every non-skip decision carries numbered next actions: read the rules, the rail-specific claim step, then build or verify. |
| Metacognition | Confidence reflects how many modalities were observed. A strong score with low coverage becomes **NEEDS_HUMAN** instead of **PURSUE_NOW**. A run-level self-audit reports noise ratio, API use, top skip reasons and reflections. |

Security programs from Immunefi are counted but not scored here; they need a real finding and stay in `triage-report.json`.

## Offer evidence

A listing is only worth a person's time if cash is shown to be on offer. The engine counts an amount as the issue's
reward only when it appears in reward context on one line (`Bounty: $300`, `💎 $250 bounty`, `pays 500 USDC`,
`$1.5k bounty`) or in a title bracket (`[$150] Fix…`, `Fix parser (25 USDC)`). It ignores prices and news figures
(`Prix : 9.70 EUR`, `paid over $967,000 in rewards`, `$1 Million`), amounts above $50,000 (program totals), amounts
quoted as code (`` `We offer rewards up to $50,000` `` copied from a README), and words that only look like units
(`the job sat in review`). Comments count only when written by a maintainer (owner, member,
collaborator) or a bounty bot such as Algora's, so a passer-by's "I'd add $500" is not an offer. Crypto amounts
(`0.01 BTC`, sats) count as cash evidence without a fixed USD value.

The evidence gate then caps the decision: a listing with only a bounty label (no amount and no payout platform) stays
on **WATCH**, and one with a payout platform but no stated amount reaches **NEEDS_HUMAN** at most, with the action
"Confirm the cash amount and who pays it before starting".

## Decisions

- **PURSUE_NOW**: cleared every gate with at least 5 of 6 modalities observed.
- **NEEDS_HUMAN**: looks good, but something important was not observed or competition is rising.
- **WATCH**: middling score, or a bounty label with no amount or payout platform; re-evaluated on the next run.
- **SKIP**: vetoed or low score; the first reason says why.

## Discovery

`crypto/bounty_hunter.py` runs four date-bounded GitHub searches: Algora bounties (matching the words of the Algora
bot's comment, `"steps to solve" attempt bounty in:comments`, on issues updated in the last 30 days, because Algora
attaches bounties to issues of any age; searching for `algora.io`, which only appears in link targets, returned
nothing, and the `💎 Bounty` label counts matches but returns no items), `label:bounty`, `"bounty"` in the title (all
unassigned, under 6 comments, created in the last 21 days) and the original crypto query limited to the last 7 days. Queries are
spaced 7 seconds apart to stay under the search API's secondary rate limit. A rate-limited request waits for
`Retry-After`, or, once the limit is spent (`X-RateLimit-Remaining: 0`), until `X-RateLimit-Reset`, at most 120
seconds. Each query logs its match and item counts, results are de-duplicated, and the search signals (labels,
comment count, assignees, author association, created date and a body excerpt) are kept for the engine.

The scan output carries `query_stats` per query (total matches, fetched, pages, truncated, failed, repositories left
out), and the engine's self-audit shows each query's yield (listings returned and kept), so a query that returns
nothing or only noise is visible in `OPPORTUNITIES.md`.

**Discovery feedback.** A repository whose every listing in a run was vetoed as population noise (bulk posting,
aggregator, mirror, trap), with at least 8 listings, is recorded in the engine's memory for 14 days; a repository
with a single agent-trap listing is recorded at once. The next scans
read it with `--exclude-from` and add up to 5 `-repo:` exclusions to each search (within GitHub's 256-character query
limit), so a result window that used to be truncated reaches other repositories. If GitHub rejects a query with its
exclusions (HTTP 422), the scan runs the query without them and says so in `source_errors`. In the live scan of
2026-12-15, seven such repositories filled 262 of the 478 GitHub results.

## Running it

```bash
python crypto/bounty_hunter.py scan --db artifacts/bounties.sqlite3 --output artifacts/latest-bounties.json \
  --exclude-from memory/opportunity-memory.sqlite3
GITHUB_TOKEN=... python crypto/opportunity_engine.py --input artifacts/latest-bounties.json \
  --output-dir artifacts/ --memory memory/opportunity-memory.sqlite3 --own-owner <your-github-login>
```

Use `--offline` to run without API calls (text and labels only). Outputs are `artifacts/opportunity-decisions.json`
and `artifacts/OPPORTUNITIES.md`; CI also writes the Markdown into the run summary.

## Safety

The engine is read-only. It never comments, claims, opens pull requests, submits findings or moves money. Most
bounty programs require that a person submit from their own account, and many ban AI-agent submissions, so every
action is a proposal for you to carry out after reading that program's rules.
