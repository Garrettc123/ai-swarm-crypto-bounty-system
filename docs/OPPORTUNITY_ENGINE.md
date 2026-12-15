# RHNS opportunity engine

`crypto/opportunity_engine.py` turns the raw bounty scan into a short list of decisions a person can act on.
It follows the Recursive, Hierarchical, Neuro-Symbolic (RHNS) architecture described in
`ai-business-platform/projects/ai-business-platform/docs/architecture/neuro-symbolic-reasoning-systems.md`.

## Pipeline

| RHNS layer | What it does here |
|---|---|
| Perception (multimodal) | Six modalities per listing: **text**, **labels**, **activity** (comments, claim comments such as `/attempt` or `/opire try`, maintainer replies), **linked PRs** (issue timeline), **repo health** (archived, stars, last push) and **payment rail** (Algora, Opire, Drips Wave, Expensify/Upwork, Polar, Gitcoin, IssueHunt, maintainer-posted). |
| Hierarchical progression | Stage 1 uses only the free search data. Stage 2 re-reads the issue's current state (closed or newly assigned issues stop here), then comments, then the timeline, following pagination (3+ API calls; a listing only starts stage 2 if the budget covers it, and each response is used as soon as it arrives). Stage 3 reads the repository (1 call). A rule veto at any stage stops progression, so the API budget goes to listings that survived the cheaper stages. Enrichment stops after `--enrich-seconds` (default 240) so the job stays inside its timeout. |
| Symbolic rules | Hard vetoes: own repository, noise titles (digests, trackers, boards), non-cash rewards (RTC, points), wallet or fee solicitation, no stated cash reward, blocked labels, an open PR, 4+ claims, already assigned, archived or dormant (>120 days) repository, $5k+ reward on a repo with <50 stars, repo with <10 stars and no known rail, repos named like bounty aggregators, repos posting 6+ listings in one scan, titles mirrored across repos, token-denominated rewards such as `[50 JNZ]`. |
| Sub-symbolic scoring | A bounded weighted score: reward (25%), freshness (20%), low competition (25%), repo health (15%), rail trust (10%), scope clarity (5%). The weights are explicit constants; there is no trained model. |
| Working memory | `memory/opportunity-memory.sqlite3`, persisted between CI runs through the Actions cache. It flags listings seen for the first time and competition rising since the last run. Pending listings (WATCH, NEEDS_HUMAN, PURSUE_NOW, up to 45 days old) are re-checked even after they age out of the search window. Memory is committed only when a run completes, and CI saves it only after a successful engine step. |
| Procedural execution | Every non-skip decision carries numbered next actions: read the rules, the rail-specific claim step, then build or verify. |
| Metacognition | Confidence reflects how many modalities were observed. A strong score with low coverage becomes **NEEDS_HUMAN** instead of **PURSUE_NOW**. A run-level self-audit reports noise ratio, API use, top skip reasons and reflections. |

Security programs from Immunefi are counted but not scored here; they need a real finding and stay in `triage-report.json`.

## Decisions

- **PURSUE_NOW**: cleared every gate with at least 5 of 6 modalities observed.
- **NEEDS_HUMAN**: looks good, but something important was not observed or competition is rising.
- **WATCH**: middling score; re-evaluated on the next run.
- **SKIP**: vetoed or low score; the first reason says why.

## Discovery

`crypto/bounty_hunter.py` now runs four date-bounded GitHub searches: Algora bounties (via the `algora.io` bot comment, because the `💎 Bounty` label matches in search but returns no items), `label:bounty`,
`"bounty"` in the title (all unassigned, under 6 comments, created in the last 21 days) and the original crypto
query limited to the last 7 days. Queries are spaced 7 seconds apart to stay under the search API's secondary rate limit, each logs its match and item counts, results are de-duplicated, and the search signals (labels, comment count, assignees,
author association, created date and a body excerpt) are kept for the engine.

## Running it

```bash
python crypto/bounty_hunter.py scan --db artifacts/bounties.sqlite3 --output artifacts/latest-bounties.json
GITHUB_TOKEN=... python crypto/opportunity_engine.py --input artifacts/latest-bounties.json \
  --output-dir artifacts/ --memory memory/opportunity-memory.sqlite3 --own-owner <your-github-login>
```

Use `--offline` to run without API calls (text and labels only). Outputs are `artifacts/opportunity-decisions.json`
and `artifacts/OPPORTUNITIES.md`; CI also writes the Markdown into the run summary.

## Safety

The engine is read-only. It never comments, claims, opens pull requests, submits findings or moves money. Most
bounty programs require that a person submit from their own account, and many ban AI-agent submissions, so every
action is a proposal for you to carry out after reading that program's rules.
