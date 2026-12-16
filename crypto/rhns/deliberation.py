"""System 2 deliberation: explicit, ordered checks for each listing a person is asked to look at.

Fast scoring is enough to sort hundreds of listings. The few that reach a person get a slow pass
that asks each question in turn, gives the verdict and the evidence behind it, and says what
evidence the engine could not observe would change the decision. It only reads what perception
and memory already hold: no API calls, and it never changes a decision.
"""
from __future__ import annotations

DOUBTFUL = ("no", "unknown", "unclear", "unproven", "vague", "caution", "some")


def deliberate(decision: dict, graph: dict, threshold: float) -> dict:
    mods = decision.get("modalities") or {}
    t, lab, act, prs, repo, rail = (mods.get(k) or {} for k in ("text", "labels", "activity", "linked_prs", "repo", "rail"))
    graph = graph or {}
    checks = []

    def check(question, verdict, evidence):
        checks.append({"check": question, "verdict": verdict, "evidence": evidence})

    offers = t.get("offers") or []
    if offers:
        check("Cash on offer", "yes", "%s stated in the %s" % (offers[0].get("amount"), offers[0].get("source")))
    elif decision.get("reward_usd") is not None:
        check("Cash on offer", "yes", "$%s in the listing's reward field" % format(decision["reward_usd"], ",.0f"))
    elif rail.get("rail"):
        check("Cash on offer", "unclear", "payout platform %s, but no amount stated" % rail["rail"])
    else:
        check("Cash on offer", "no", "only a bounty label" if lab.get("bounty_label") else "no amount or platform")

    checked_now = (decision.get("stage_reached") or 1) >= 2  # stage 2 re-reads the issue itself
    if act.get("state") == "closed":
        check("Open and unassigned", "no", "the issue is closed")
    elif act.get("assigned"):
        check("Open and unassigned", "no", "someone is assigned")
    elif checked_now:
        check("Open and unassigned", "yes", "open, nobody assigned (read during this run)")
    else:
        check("Open and unassigned", "unknown", "only the search snapshot was read")

    claims, open_prs = act.get("claims"), prs.get("open_prs")
    if claims is None and not prs.get("observed"):
        comments = act.get("comment_count")
        check("Competition", "unknown", "%s comments, claims not read" % ("?" if comments is None else comments))
    else:
        busy = (claims or 0) > 1 or (open_prs or 0) > 0
        check("Competition", "some" if busy else "low", "%d claim(s), %s open PR(s)" % (
            claims or 0, open_prs if open_prs is not None else "unknown"))

    payer = []
    if rail.get("rail"):
        payer.append("pays through %s" % rail["rail"])
    if rail.get("posted_by_maintainer"):
        payer.append("posted by a maintainer")
    if repo.get("observed"):
        payer.append("%d stars, last push %s days ago" % (repo.get("stars", 0), repo.get("days_since_push")))
    if graph.get("payer_history"):
        payer.append("%d earlier award(s) or payment(s) on record for this owner" % graph["payer_history"])
    pushed = repo.get("days_since_push")
    healthy = bool(repo.get("observed")) and pushed is not None and pushed <= 60
    verdict = "proven" if graph.get("payer_history") else (
        "likely" if (rail.get("rail") or rail.get("posted_by_maintainer")) and healthy else "unproven")
    check("Will the payer pay", verdict, "; ".join(payer) or "no payout history or platform")

    if graph.get("owner_traps"):
        check("Safe to work on", "caution", "this owner published %d listing(s) that asked agents for their "
              "instructions" % graph["owner_traps"])
    else:
        check("Safe to work on", "clear", "no trap, wallet or fee request; owner has no flagged listings")

    if t.get("has_acceptance_criteria"):
        check("Clear scope", "clear", "acceptance criteria or a checklist in the issue")
    else:
        check("Clear scope", "vague", "no acceptance criteria (%d characters of description)" % (t.get("body_chars") or 0))

    what_if = []
    if not act.get("observed"):
        what_if.append("If the issue is closed, assigned or crowded with claims, this becomes SKIP.")
    if not prs.get("observed"):
        what_if.append("If a pull request is already open for it, this becomes SKIP.")
    if not repo.get("observed"):
        what_if.append("If the repository is archived or has had no push in 120 days, this becomes SKIP.")
    score = decision.get("score")
    if isinstance(score, (int, float)) and 0 <= score - threshold < 0.05:
        what_if.append("The score is only %.2f above the %.2f bar: one weaker factor drops it to WATCH." % (
            score - threshold, threshold))
    doubt = next((c for c in checks if c["verdict"] in DOUBTFUL), None)
    return {"checks": checks, "what_if": what_if, "main_doubt": doubt["check"] if doubt else None}
