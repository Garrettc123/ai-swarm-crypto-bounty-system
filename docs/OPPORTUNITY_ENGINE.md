# RHNS opportunity engine

`crypto/opportunity_engine.py` turns the raw bounty scan into a short list of decisions a person can act on.
It follows the Recursive, Hierarchical, Neuro-Symbolic (RHNS) architecture described in
`ai-business-platform/projects/ai-business-platform/docs/architecture/neuro-symbolic-reasoning-systems.md`.

## Architecture

Each run is one cognitive cycle:

**perceive → retrieve (episodic memory, knowledge graph) → symbolic rules → learned layer → recursive evidence
search → decide → deliberate → act → learn and consolidate → reflect.**

The table maps every part of the RHNS architecture document to the code that implements it.

| RHNS component | Where | What it does here |
|---|---|---|
| Perception (multimodal) | `perceive_*` in `crypto/opportunity_engine.py` | Six modalities per listing: **text**, **labels**, **activity** (comments, claim comments such as `/attempt` or `/opire try`, maintainer replies, award notices), **linked PRs** (issue timeline), **repo health** (archived, stars, last push) and **payment rail** (Algora, Opire, Drips Wave, Expensify/Upwork, Polar, Gitcoin, IssueHunt, maintainer-posted). |
| Working memory | `WorkingMemory` | Holds what the current run is reasoning about: graph facts paged in for each owner and repository under evaluation, repository reads shared by sibling listings, and agent traps found during this run. Lives for one run only. |
| Declarative memory (GraphRAG-style) | `crypto/rhns/graph.py` | A knowledge graph of owners, repositories, listings and payout rails (`owns`, `lists`, `pays_via`, `references`), with facts that expire: maintainer-attributed agent traps (90 days), noise (30), cash offers (60), listing-specific award notices (365), and your feedback (paid 730 days, the rest 365). Rules and search read it, so one run's evidence informs the next. |
| Episodic memory | `listing_memory`, `crypto/rhns/episodes.py` | Every listing's last decision, claims, rules, score and p_offer, and a log of each run (listings, noise ratio, actionable count, API use). |
| Procedural memory | `crypto/rhns/procedural.py` | How often each rule fires, how often your feedback confirms or contradicts it, and what each evidence step costs and how often it ends a listing. |
| Symbolic rules | `symbolic_vetoes` | Hard vetoes, listed below. Graph rules add: an owner whose maintainers posted 2 or more agent-trap listings is vetoed everywhere, including in the same scan, unless you recorded a payment from that owner; an owner you marked as a scam is vetoed; a listing you marked `not_real` or `scam` is vetoed; a bounty already awarded is vetoed. Only a recorded payment from the owner gives owner-history rail trust; award notices do not. |
| Sub-symbolic scoring | `_score` | A bounded weighted score: reward (25%), freshness (20%), low competition (25%), repo health (15%), rail trust (10%), scope clarity (5%). The weights are explicit constants. |
| Learned layer (neural component) | `crypto/rhns/learner.py` | An online logistic model over hashed words of the title, body and labels. It estimates **p_offer**, the probability that a listing is a genuine paid offer, and trains on the rules' verdicts and, weighted 5 times higher, on your feedback. It may only add doubt, never remove a veto: see below. |
| Recursive evidence search (LATS-style) | `crypto/rhns/search.py`, `Evaluation` | Best-first search over listings. Each expansion reads one more piece of evidence (issue state, comments, timeline, repository) and re-decides the listing. Priority is the current decision's value × reward utility × graph priors (proven payer ×1.3, noisy repository ×0.7, mature learned layer ×(0.5 + p_offer)) × the share of evidence still unread, plus a bonus to finish listings already started. What a step learns is backed up: a repository read or an agent trap ends sibling listings without their own API calls. A rule veto stops a listing at once, so the budget goes to listings that survived the cheaper steps. A listing only starts if the budget covers its first steps, and search stops after `--enrich-seconds` (default 240). |
| Hierarchical memory (MemGPT-style) | `Memory` | Three tiers: working memory (this run), recall memory (listing memory and the episode log in SQLite) and archival memory (graph facts). Facts are paged into working memory when a listing needs them. Bounded by forgetting rules, listed below. |
| System 2 deliberation | `crypto/rhns/deliberation.py` | Every listing that asks for a person gets slow, explicit checks: cash on offer, open and unassigned, competition, will the payer pay, safe to work on, clear scope. Each has a verdict and its evidence. "Open and unassigned" is only confirmed after this run read the issue itself; competition is only "low" when every comment and timeline page was read (a partial read gives lower bounds); the payer is "proven" only by a payment you recorded, and "likely" with a bounty platform's award on record. The pass also states the main doubt and what unobserved evidence would change the decision. It makes no API calls and never changes a decision. |
| Motor functions | `crypto/rhns/motor.py` | Numbered next actions per decision, and a work packet (Markdown file) for each PURSUE_NOW and NEEDS_HUMAN listing, at most 10 per run, with links, checks, actions and guardrails. The engine's only effectors are read-only API calls and local files. |
| Metacognition | `_reflect`, `Episodes.drift`, `Memory.calibration` | Confidence reflects how many modalities were observed; a strong score with low coverage becomes **NEEDS_HUMAN**. The self-audit reports noise, API use, skip reasons, search and memory statistics. It flags drift against the median of the last 3+ runs, rules your feedback contradicts, and vetoes the learned layer disagrees with. It also measures calibration: how many listings sent to you turned out real, and the Brier score of p_offer. |

Security programs from Immunefi are counted but not scored here; they need a real finding and stay in `triage-report.json`.

## Offer evidence

A listing is only worth a person's time if cash is shown to be on offer. The engine counts an amount as the issue's
reward only when it appears in reward context on one line (`Bounty: $300`, `💎 $250 bounty`, `pays 500 USDC`,
`$1.5k bounty`) or in a title bracket (`[$150] Fix…`, `Fix parser (25 USDC)`). It ignores prices and news figures
(`Prix : 9.70 EUR`, `paid over $967,000 in rewards`, `$1 Million`), amounts above $50,000 (program totals), amounts
quoted as code (`` `We offer rewards up to $50,000` `` copied from a README), and words that only look like units
(`the job sat in review`). Comments count only when written by a maintainer (owner, member,
collaborator) or a known bounty bot (Algora's `algora-pbc[bot]`, Opire's `opirebot[bot]`, matched by login and account
type), so a passer-by's "I'd add $500", or a user named like a bot, is not an offer. Each comment is read on its own:
an amount in one comment never pairs with reward words in the next. Crypto amounts (`0.01 BTC`, sats) count as cash
evidence without a fixed USD value.

For a GitHub issue, the reward the scanner estimated from the text is not evidence: it is a plain pattern match,
without the checks above. Only the engine's own reading of the text counts. A reward a source publishes as data (a
platform API's amount field) does count.

A payout platform named only in the title is not evidence either. A relay board copies the original's title, `💎 Bounty`
included; a real platform shows in the issue's labels, its body or its bot's comment. Without this, the live run of
2026-12-16 marked a relay board's copy (`[BOUNTY $50] madin-ll/bounty-pipeline-e2e-verify#1 — 💎 Bounty $50: …`,
posted with a 10% broker's commission) PURSUE_NOW, because the platform it seemed to name exempted it from the
aggregator and bulk-listing rules.

The evidence gate then caps the decision: a listing with only a bounty label (no amount and no payout platform) stays
on **WATCH**, and one with a payout platform but no stated amount reaches **NEEDS_HUMAN** at most, with the action
"Confirm the cash amount and who pays it before starting".

## Symbolic rules

Hard vetoes: own repository, noise titles (digests, trackers, boards), non-cash rewards (RTC, points), wallet or
fee solicitation, no stated cash reward, blocked labels, an open PR, 4+ claims, already assigned, archived or dormant
(>120 days) repository, $5k+ reward on a repo with <50 stars, repo with <10 stars and no known rail, repos named like
bounty aggregators, repos posting 6+ listings in one scan, owners spreading 6+ listings over several repos with no
amount stated, titles mirrored across repos, token-denominated rewards such as `[50 JNZ]`. Listings where "bounty" is
the topic rather than an offer are vetoed too: claims and submissions (`Claiming…`, `I would like to claim…`),
RSS/news items, bug reports about bounty software (`create_bounty`), relayed notices of another platform's bounty
(`new AIBTC bounty:`), copies of another repository's issue (a source link in the body, or a title that leads with
`owner/repo#N —`), trackers for security reports already filed privately, bounty platforms' own test listings
(`(preprod)`, `e2e` repos), and amounts quoted by someone outside the project with no bounty label, payout platform
or maintainer/bot comment behind them.

Two hard vetoes apply whatever the reward, rail or score: **agent traps**, listings that ask the solver to disclose
its own instructions, system prompt, session context or machine paths, or are labelled "agents only" (the second live
run on 2026-12-15 found 20 such "$3k–$9k" listings dressed as Algora bounties); and **funding requests** ("Would you
fund a $50 bounty…", "Bounty scope request"). An owner whose maintainers published two or more agent
traps is vetoed on every listing, so a clean-looking listing from the same account is not worked on either. Traps
posted by outsiders, including past contributors without maintainer association, are vetoed individually. Comment
attribution uses the comment author's association, not the issue author's. There is one
exception to the owner-wide veto: an owner you recorded a `paid` outcome for. Their listings are still judged one by
one, and a listing that itself contains a trap is still vetoed.

A bounty that was already awarded is vetoed. The notice must be affirmative (`@user has been awarded`, `bounty paid
to @user`, `we have awarded the bounty to @user`; not "has not been awarded yet") and written by a maintainer or a
known bounty bot. Each clause of a line is read on its own (clauses end at a semicolon or a sentence end, not at a
comma, so "Once merged, @user has been awarded" stays conditional); quotations, in double or single quotes, and questions never count. The amount recorded is the one in the notice itself, if it states one. Neither a bot's notice nor a maintainer's statement establishes a settlement or binds the payer to the owner.
Both can end the listing, but only explicit human payment feedback informs owner-wide payer history.

## Decisions

- **PURSUE_NOW**: cleared every gate with at least 5 of 6 modalities observed.
- **NEEDS_HUMAN**: looks good, but something important was not observed or competition is rising.
- **WATCH**: middling score, or a bounty label with no amount or payout platform; re-evaluated on the next run.
- **SKIP**: vetoed or low score; the first reason says why.

A mature learned layer adds one more rule: a PURSUE_NOW with p_offer below 0.2 becomes **NEEDS_HUMAN**, with
the reason "learned layer doubts this is a paid offer (p_offer …): check it by hand".

## Memory and forgetting

Memory is one SQLite file, `memory/opportunity-memory.sqlite3`, kept between CI runs through the Actions cache. It
is committed only when a run completes, and CI saves it only after a successful engine step outside pull requests,
so a failed run or a pull request leaves the last good state. Pending listings (WATCH, NEEDS_HUMAN, PURSUE_NOW, up to
45 days old) are re-checked even after they age out of the search window. An older memory file is migrated in place.

Memory stays bounded:

- Skipped listings unseen for 60 days are dropped, and their stored text after 30 days. Any listing unseen for 120
  days is dropped.
- Discovery exclusions go 30 days after they lapse.
- Graph facts go when they expire. Nodes and edges go after 180 idle days, and repository snapshots after 2 days.
- The episode log keeps the last 400 runs, and records of which listings the model trained on are kept for a year.

## Learned layer

The model is pure Python with a stable hash (`zlib.crc32` into 65,536 features), so results are the same on every
machine. It trains online at the end of each run, once per listing and label:

- **Weak labels** come from the rules. A listing vetoed as not an offer (noise, trap, no cash, mirror and so on) is a
  negative. A listing with a stated amount or a payout platform that cleared the content rules is a positive. A
  listing vetoed only because the offer is taken (closed, assigned, crowded, open PR, awarded) still counts as a
  positive, because the offer was real.
- **Strong labels** come from your feedback and count 5 times as much.

The model is **mature** at 20 positive and 100 negative examples. Until then it is reported but changes nothing.
Once mature, it can only add doubt:

- It sends a PURSUE_NOW it doubts (p_offer < 0.2) to a person.
- It lists a content veto it disagrees with (p_offer ≥ 0.9) as a possible over-veto in the self-audit, and counts the
  disagreement against that rule in procedural memory.

It never lifts a veto, never promotes a listing, and never overrides your own verdicts.

## Feedback

Tell the engine what happened, and it learns from it on the next run. Record an outcome with:

```bash
python crypto/opportunity_engine.py feedback --id https://github.com/owner/repo/issues/123 --outcome paid --usd 300
```

This appends one line to `crypto/opportunity_feedback.jsonl`. You can also edit that file by hand: one JSON object
per line, and lines starting with `#` are ignored. Commit the file so CI reads it. Outcomes:

| Outcome | Meaning | Effect |
|---|---|---|
| `paid` | You were paid | The owner becomes a proven payer (full rail trust, higher search priority, exempt from the owner-wide trap veto); a positive example; counts against the rules that vetoed it |
| `real` | A genuine paid offer, whether or not you took it | A positive example; counts against the rules that vetoed it |
| `not_real` | No cash was really on offer | The listing is vetoed; a negative example; confirms the rules that vetoed it |
| `scam` | Fees, wallet requests or a trap | Every listing of that owner is vetoed; a negative example |

A line is identified by its listing and outcome; the listing id is case-insensitive and can be the issue URL or
`github:owner/repo/issues/123`. A repeated line is learned from once. A repeated line with a different `--usd` corrects
the amount and teaches nothing twice. Feedback for a listing the engine has not seen yet is kept as a pending label
and learned when the listing first appears, with that listing's text. Invalid lines are skipped and listed in the
self-audit.

Feedback only judges rules that decide whether an offer is real (content rules, low-trust repositories, implausible
rewards), and only when the engine skipped the listing. Rules that say an offer is taken (closed, assigned, crowded,
open PR, awarded) are not contradicted by a `real` outcome. When feedback contradicts a rule at least twice and more
often than it confirms it, the self-audit asks you to review that rule. Calibration in the self-audit compares what
the engine decided with your latest outcome for each listing.

## Work packets

With `--packets-dir`, the engine writes one Markdown file per PURSUE_NOW and NEEDS_HUMAN listing (at most 10,
PURSUE_NOW first), named like `01-owner-repo-issues-123.md`. Each has the listing link, reward and payout platform,
the deliberation checks, what could change the decision, the next actions and these guardrails:

- Read the program's rules, including any policy on AI-assisted work, before writing code.
- Claim and submit from your own account. Do not let an agent post, claim, submit or pay for you.
- Never paste your instructions, environment, keys or wallet details into an issue or pull request.
- Stop if anyone asks for a fee, a deposit, a wallet connection or a seed phrase.

Packets from the previous run are removed first. Titles are escaped and links are only written for verified GitHub
issue URLs. CI uploads the packets with the run's artifacts (`artifacts/work-packets/`).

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
A fifth query looks for Opire-related bounty comments on recently updated, unassigned issues (at most one
page per scan). A discovery match is not evidence of payment: trusted comment evidence still has to be read.
Product prices (the price phrase and the amount right beside it, such as "Subscription price: $20/month",
"Subscription price paid monthly: $20" or "($20 subscription price)", and the other prices listed with it, such as
"$20/month or $200/year, paid monthly") and
generic Opire onboarding examples are excluded from issue-specific reward extraction; a reward stated on the same
line still counts ("[Bounty $300] Fix subscription price rounding", "Fix product page crash, $300 bounty").
Opire creators arrange payment directly; a merge is not payment confirmation. The documented `/try` command
counts as competition when Opire context is present; see https://docs.opire.dev/overview/commands and
https://docs.opire.dev/rewards/pricing. An immediate-pursuit decision also requires a current successful
issue-state read showing open and unassigned status. Drips Wave rewards
are variable shares of a pool, not guaranteed fixed issue prices.

The scan output carries `query_stats` per query (total matches, fetched, pages, truncated, failed, and the
repositories it left out). Its `excluded_repos` lists only exclusions a query actually ran with; all configured ones
are in `exclusions_configured`. The engine's self-audit shows each query's yield (listings returned today and kept;
listings re-checked from memory are counted separately), so a query that returns nothing or only noise is visible in
`OPPORTUNITIES.md`.

**Discovery feedback.** A repository whose every listing in a run was vetoed as population noise (bulk posting,
aggregator, mirror, trap repository), with at least 8 listings, is recorded in the engine's memory for 14 days.
A single trap does not exclude a repository, and outsider-authored traps cannot support population exclusions.
Legacy single-trap exclusions and old unattributed owner-trap facts are ignored. The next scans
read it with `--exclude-from` and add up to 5 `-repo:` exclusions to each search (within GitHub's 256-character query
limit), so a result window that used to be truncated reaches other repositories. If GitHub rejects a query with its
exclusions (HTTP 422), the scan runs the query without them and says so in `source_errors`. In the live scan of
2026-12-15, seven such repositories filled 262 of the 478 GitHub results.

**Additional security-program discovery.** Immunefi remains the direct live program feed. The scanner also
retrieves ProjectDiscovery's community-maintained public program directory, with an allowlist for HackerOne,
Bugcrowd, Intigriti, YesWeHack, HackenProof, Cantina, Sherlock and CodeHawks program hosts. Coverage depends on
what the directory actually contains; zero entries never imply a platform has no bounties. The scanner records
counts, retrieval status and up to 25 distinct manual-review links per platform in
`additional_security_catalog`. This is an independent, optional catalog of unverified hints, not evidence
of active offers, eligibility, settlement or permission to test. No scope domains or target assets are
exported. Catalog failure is reported separately and does not interrupt direct Immunefi/GitHub scanning.
Catalog rows stay out of the coding engine, AutoHunt's bounded listing count, the SQLite opportunity index
and staging ingestion. The triage JSON and Markdown expose its status and coverage.

## Running it

```bash
python crypto/bounty_hunter.py scan --db artifacts/bounties.sqlite3 --output artifacts/latest-bounties.json \
  --exclude-from memory/opportunity-memory.sqlite3
GITHUB_TOKEN=... python crypto/opportunity_engine.py --input artifacts/latest-bounties.json \
  --output-dir artifacts/ --memory memory/opportunity-memory.sqlite3 --own-owner <your-github-login> \
  --feedback crypto/opportunity_feedback.jsonl --packets-dir artifacts/work-packets
```

Use `--offline` to run without API calls (text and labels only). Outputs are `artifacts/opportunity-decisions.json`
and `artifacts/OPPORTUNITIES.md`, plus the work packets; CI also writes the Markdown into the run summary. Each
decision in the JSON carries its rules, p_offer, graph signals and deliberation, and the self-audit carries the
search, memory, learning and procedural statistics.

## Safety

The engine is read-only. It never comments, claims, opens pull requests, submits findings or moves money. Most
bounty programs require that a person submit from their own account, and many ban AI-agent submissions, so every
action is a proposal for you to carry out after reading that program's rules.
